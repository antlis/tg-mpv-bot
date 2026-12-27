#!/usr/bin/env python3
"""Build and post the factory QA report for a pull request.

The report is a sticky PR comment (marker `<!-- factory-qa -->`) bound to the current PR head:
OpenCode review verdict, required CI checks, mergeability and the linked issue's acceptance
criteria. Re-running recomputes everything from current GitHub state and updates the same
comment in place, so a stale failed/pending report is replaced once the cause is fixed or the
head changes.

Exit codes: 0 passed, 1 failed, 2 pending, 3 error/usage.
"""

from __future__ import annotations

import argparse
import datetime
import json
import re
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import factory_review  # noqa: E402

MARKER = "<!-- factory-qa -->"
DEFAULT_REQUIRED = ("test (3.11)", "test (3.12)", "test (3.13)", "nix", "review-gate")
EXIT = {"passed": 0, "failed": 1, "pending": 2}


def gh(*args: str) -> str:
    return factory_review.gh(*args)


def gh_json(*args: str):
    return json.loads(gh(*args))


def gh_checks(pr: int, repo: str) -> list[dict]:
    # `gh pr checks` exits non-zero when checks are pending or failing, but still prints JSON.
    res = subprocess.run(
        ["gh", "pr", "checks", str(pr), "--repo", repo, "--json", "name,state,bucket,link,workflow"],
        capture_output=True, text=True,
    )
    text = res.stdout.strip()
    if not text:
        if res.returncode == 0:
            return []
        raise RuntimeError((res.stderr or text).strip() or "gh pr checks failed")
    try:
        return json.loads(text)
    except ValueError:
        if res.returncode != 0:
            raise RuntimeError((res.stderr or text).strip()) from None
        raise


def parse_issue_ref(pr_body: str) -> int | None:
    match = re.search(r"(?i)\b(?:close[sd]?|fix(?:e[sd])?|resolve[sd]?)\s*:?\s*#(\d+)", pr_body or "")
    return int(match.group(1)) if match else None


def parse_acceptance_criteria(body: str) -> list[dict]:
    criteria = []
    in_section = False
    for line in (body or "").splitlines():
        if re.match(r"(?i)^#{2,3}\s+acceptance criteria\s*$", line.strip()):
            in_section = True
            continue
        if in_section and re.match(r"^#{2,3}\s+", line):
            break
        if in_section:
            item = re.match(r"^\s*[-*]\s*\[([ xX])\]\s*(.+?)\s*$", line)
            if item:
                criteria.append({"checked": item.group(1).lower() == "x", "text": item.group(2)})
    return criteria


def required_checks(repo: str, base: str) -> tuple[list[str], str]:
    try:
        res = gh_json("api", f"repos/{repo}/branches/{base}/protection/required_status_checks")
        contexts = res.get("contexts") or []
        if contexts:
            return contexts, "branch protection"
    except Exception as exc:
        return list(DEFAULT_REQUIRED), f"branch protection lookup failed: {exc}"
    return list(DEFAULT_REQUIRED), "default fallback (no branch protection contexts)"


def _bucket(checks: list[dict], name: str) -> str | None:
    entries = [c for c in checks if c.get("name") == name]
    if not entries:
        return None
    buckets = {str(c.get("bucket") or "").lower() for c in entries}
    if "pending" in buckets:
        return "pending"
    if "pass" in buckets and buckets <= {"pass"}:
        return "pass"
    return "fail"


def evaluate_qa(pr: dict, review: dict, checks: list[dict], required: list[str],
                issue: dict | None = None, repo: str = "",
                required_source: str | None = None) -> dict:
    gates = []
    blockers = []
    head = pr.get("headRefOid")

    def gate(name: str, status: str, detail: str, link: str | None = None):
        gates.append({"name": name, "status": status, "detail": detail, "link": link})
        if status == "fail":
            blockers.append(f"{name}: {detail}")
        elif status == "pending":
            blockers.append(f"{name}: {detail}")

    if pr.get("state") != "OPEN":
        gate("PR", "fail", f"PR is {str(pr.get('state', '')).lower()}")
    elif pr.get("isDraft"):
        gate("PR", "pending", "PR is still a draft; mark it ready for review")
    else:
        gate("PR", "pass", "open and ready")

    review_verdict = review.get("verdict")
    review_link = f"https://github.com/{repo}/actions/runs/{review['run']}" if review.get("run") and repo else None
    if review_verdict == "clean":
        gate("OpenCode review", "pass", "No findings", review_link)
    elif review_verdict == "pending":
        gate("OpenCode review", "pending", "review pending", review_link)
    else:
        gate("OpenCode review", "fail", f"review verdict: {review_verdict}", review_link)

    if required_source is not None:
        if required_source.startswith("branch protection lookup failed"):
            gate("Required checks", "pending", required_source)
        else:
            gate("Required checks", "pass", required_source)

    for name in required:
        bucket = _bucket(checks, name)
        entry = next((c for c in checks if c.get("name") == name), None)
        link = entry.get("link") if entry else None
        if bucket is None:
            gate(f"CI: {name}", "pending", "check not found for this PR")
        elif bucket == "pass":
            gate(f"CI: {name}", "pass", str(entry.get("state") or "SUCCESS").lower(), link)
        elif bucket == "pending":
            gate(f"CI: {name}", "pending", str(entry.get("state") or "pending").lower(), link)
        else:
            gate(f"CI: {name}", "fail", str(entry.get("state") or "failed").lower(), link)

    mergeable = pr.get("mergeable")
    merge_state = pr.get("mergeStateStatus")
    if mergeable == "CONFLICTING" or merge_state == "DIRTY":
        gate("Mergeability", "fail", f"{mergeable or 'UNKNOWN'} ({merge_state or 'UNKNOWN'})")
    elif mergeable in (None, "UNKNOWN") or merge_state in (None, "UNKNOWN"):
        gate("Mergeability", "pending", "GitHub is still computing mergeability")
    elif merge_state == "DRAFT":
        gate("Mergeability", "pending", "PR is still a draft")
    elif merge_state in ("BLOCKED", "BEHIND", "UNSTABLE"):
        gate("Mergeability", "fail", f"{mergeable or 'UNKNOWN'} ({merge_state})")
    elif mergeable != "MERGEABLE":
        gate("Mergeability", "fail", f"{mergeable or 'UNKNOWN'} ({merge_state or 'UNKNOWN'})")
    else:
        gate("Mergeability", "pass", f"{mergeable or 'UNKNOWN'} ({merge_state or 'UNKNOWN'})")

    statuses = [g["status"] for g in gates]
    verdict = "failed" if "fail" in statuses else ("pending" if "pending" in statuses else "passed")

    criteria = parse_acceptance_criteria((issue or {}).get("body", "")) if issue else []
    return {
        "verdict": verdict,
        "head": head,
        "pr_url": pr.get("url"),
        "mergeable": mergeable,
        "mergeStateStatus": merge_state,
        "gates": gates,
        "blockers": blockers,
        "review": review,
        "issue": issue,
        "acceptance_criteria": criteria,
    }


def render_comment(report: dict, repo: str, pr: int, pr_url: str | None = None) -> str:
    icon = {"passed": "✅", "failed": "❌", "pending": "⏳"}
    verdict = report["verdict"]
    lines = [MARKER, "", f"## Factory QA — {icon.get(verdict, '')} {verdict.upper()}", ""]
    parts = [f"Head: `{report.get('head') or 'unknown'}`"]
    if pr_url:
        parts.append(f"PR: [#{pr}]({pr_url})")
    issue = report.get("issue")
    if issue:
        parts.append(f"Issue: [#{issue.get('number')}]({issue.get('url')})")
    if report.get("mergeable") or report.get("mergeStateStatus"):
        parts.append(f"Merge: `{report.get('mergeable') or '?'} / {report.get('mergeStateStatus') or '?'}`")
    parts.append(f"Updated: {datetime.datetime.now(datetime.UTC).strftime('%Y-%m-%d %H:%M UTC')}")
    lines += [" · ".join(parts), "", "### Gates", "", "| Gate | Result | Evidence |", "| --- | --- | --- |"]
    for gate in report["gates"]:
        mark = {"pass": "✅ pass", "fail": "❌ fail", "pending": "⏳ pending"}.get(gate["status"], gate["status"])
        detail = str(gate["detail"]).replace("|", "\\|")
        evidence = f"[run]({gate['link']})" if gate.get("link") else ""
        lines.append(f"| {gate['name']} | {mark} | {detail} {evidence} |")

    lines += ["", "### Acceptance criteria", ""]
    if issue and report.get("acceptance_criteria"):
        lines.append(f"From [#{issue.get('number')}]({issue.get('url')}):")
        lines.append("")
        for item in report["acceptance_criteria"]:
            lines.append(f"- [{'x' if item['checked'] else ' '}] {item['text']}")
    elif issue:
        lines.append(f"No acceptance-criteria checkboxes found in [#{issue.get('number')}]({issue.get('url')}).")
    else:
        lines.append("No linked issue found (`Closes #N` missing from PR body); pass `--issue N`.")

    if report["blockers"]:
        lines += ["", "### Blockers / pending", ""]
        lines += [f"- {b}" for b in report["blockers"]]

    lines += [
        "",
        "---",
        "Human merge decision remains: ask the human for explicit merge approval, showing the "
        "acceptance criteria above, the CI/review evidence and any manual Telegram or runtime "
        "checks for double-checking. On approval, verify and tick every criterion on the issue "
        "and in this PR report comment, merge with a merge commit, move the issue to Done, and "
        "suggest the next tickets. Do not release or tag unless separately commanded. "
        "Re-running `scripts/factory_qa.py` replaces this report for the current head.",
    ]
    return "\n".join(lines) + "\n"


def collect(repo: str, pr: int, issue_override: int | None = None) -> dict:
    pr_obj = gh_json(
        "pr", "view", str(pr), "--repo", repo, "--json",
        "number,title,body,state,isDraft,headRefOid,mergeable,mergeStateStatus,baseRefName,url,comments",
    )
    review = factory_review.current_pr_state(repo, pr)
    checks = gh_checks(pr, repo)
    issue_num = issue_override or parse_issue_ref(pr_obj.get("body") or "")
    issue = None
    if issue_num:
        issue = gh_json("issue", "view", str(issue_num), "--repo", repo, "--json", "number,title,body,url,state")
    required, required_source = required_checks(repo, pr_obj.get("baseRefName") or "master")
    report = evaluate_qa(pr_obj, review, checks, required, issue, repo, required_source)
    report["required_checks"] = required
    report["required_source"] = required_source
    return report


def post_or_update(repo: str, pr: int, body: str) -> str:
    login = gh("api", "user", "-q", ".login").strip()
    comments = gh_json("pr", "view", str(pr), "--repo", repo, "--json", "comments")["comments"]
    existing = None
    for c in comments:
        if MARKER in (c.get("body") or "") and (c.get("author") or {}).get("login") == login:
            existing = c
    payload = json.dumps({"body": body})
    if existing:
        res = subprocess.run(
            ["gh", "api", "--method", "PATCH", f"repos/{repo}/issues/comments/{existing['id']}", "--input", "-"],
            input=payload, capture_output=True, text=True,
        )
    else:
        res = subprocess.run(
            ["gh", "api", "--method", "POST", f"repos/{repo}/issues/{pr}/comments", "--input", "-"],
            input=payload, capture_output=True, text=True,
        )
    if res.returncode != 0:
        raise RuntimeError((res.stderr or res.stdout).strip() or "failed to post QA comment")
    return json.loads(res.stdout).get("html_url", "")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("pr", type=int, help="pull request number")
    parser.add_argument("--repo", default=None, help="owner/repo (default: current gh repository)")
    parser.add_argument("--issue", type=int, default=None, help="issue number (default: parse Closes/Fixes #N from PR body)")
    parser.add_argument("--no-post", action="store_true", help="print the report only; do not create/update the PR comment")
    parser.add_argument("--json", action="store_true", help="print JSON instead of the Markdown report")
    args = parser.parse_args()

    try:
        repo = args.repo or gh("repo", "view", "--json", "nameWithOwner", "-q", ".nameWithOwner").strip()
        report = collect(repo, args.pr, args.issue)
        body = render_comment(report, repo, args.pr, report.get("pr_url"))
        url = None
        if not args.no_post:
            url = post_or_update(repo, args.pr, body)
        if args.json:
            out = dict(report)
            out["comment_url"] = url
            print(json.dumps(out, indent=2))
        else:
            print(body if args.no_post else (f"{body}\nPosted: {url}"))
    except Exception as exc:
        print(str(exc), file=sys.stderr)
        return 3
    return EXIT.get(report["verdict"], 3)


if __name__ == "__main__":
    raise SystemExit(main())
