#!/usr/bin/env python3
"""Wait for the automatic OpenCode review of a PR and report its verdict.

The review workflow keeps one sticky PR comment (`<!-- opencode-review -->`) and updates it
on every push; that alone is not enough to know the comment describes the current head,
because a stale comment from an earlier commit can still be there. This helper binds the
verdict to the current PR head SHA: it only trusts the workflow run for that SHA and a
sticky comment written by that same run.

Exit codes:
  0  clean       review says "No findings." for the current head
  1  findings    the review has some finding; the review body is printed
  2  pending     review for the current head is not finished (or --wait timed out)
  3  needs human draft/closed PR, workflow failure, or no usable review output
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
import time

MARKER = "<!-- opencode-review -->"
WORKFLOW_PATH = ".github/workflows/opencode-review.yml"
BOT_LOGINS = {"github-actions", "github-actions[bot]"}
EXIT = {"clean": 0, "findings": 1, "pending": 2, "draft": 3, "closed": 3, "error": 3, "unavailable": 3, "unknown": 3}


def gh(*args: str) -> str:
    res = subprocess.run(["gh", *args], capture_output=True, text=True)
    if res.returncode != 0:
        raise RuntimeError((res.stderr or res.stdout).strip() or f"gh {' '.join(args)} failed")
    return res.stdout


def api_json(path: str):
    return json.loads(gh("api", path))


def _no_findings_section(section: str) -> bool:
    return bool(re.fullmatch(r"(?is)\s*No findings\.?\s*", section))


def parse_verdict(body: str) -> str:
    """Classify the sticky review comment body."""
    kept = []
    for line in body.splitlines():
        if re.fullmatch(r"\s*<!--.*?-->\s*", line):
            continue
        if re.fullmatch(r"\s*Updated: .*\[run\]\([^)]*\)\s*", line):
            continue
        if re.fullmatch(r"\s*\[run\]\([^)]*\)\s*", line):
            continue
        kept.append(line)
    text = "\n".join(kept).strip("\n")
    parts = re.split(r"(?mi)^#{2,3}\s+(?:High|Medium|Low)\b[^\n]*\n?", text)
    if len(parts) > 1:
        if parts[0].strip():
            return "findings"
        return "clean" if all(_no_findings_section(s) for s in parts[1:]) else "findings"
    return "clean" if _no_findings_section(text) else "unknown"


def extract_run_id(body: str) -> int | None:
    match = re.search(r"/actions/runs/(\d+)", body)
    return int(match.group(1)) if match else None


def latest_sticky(comments: list[dict]) -> dict | None:
    sticky = [
        c for c in comments
        if (c.get("author") or {}).get("login") in BOT_LOGINS and MARKER in (c.get("body") or "")
    ]
    if not sticky:
        return None
    return max(sticky, key=lambda c: int(c["id"]) if str(c.get("id", "")).isdigit() else 0)


def evaluate_review(pr: dict, runs: list[dict], comments: list[dict]) -> dict:
    """Return {verdict, head, run, body} from the PR state, head workflow runs and comments."""
    head = pr.get("headRefOid")
    if pr.get("state") != "OPEN":
        return {"verdict": "closed", "head": head, "run": None, "body": None}
    if pr.get("isDraft"):
        return {"verdict": "draft", "head": head, "run": None, "body": None}
    current = [r for r in runs if r.get("head_sha") == head and r.get("path") == WORKFLOW_PATH]
    if not current:
        return {"verdict": "pending", "head": head, "run": None, "body": None}
    latest = max(current, key=lambda r: (r.get("created_at") or "", r.get("id") or 0))
    run_id = latest.get("id")
    if latest.get("status") != "completed":
        return {"verdict": "pending", "head": head, "run": run_id, "body": None}
    conclusion = latest.get("conclusion")
    comment = latest_sticky(comments)
    if comment is not None and extract_run_id(comment.get("body", "")) == run_id:
        body = comment.get("body", "")
        verdict = parse_verdict(body)
        if verdict == "clean" and conclusion != "success":
            return {"verdict": "error", "head": head, "run": run_id, "body": None}
        return {"verdict": verdict, "head": head, "run": run_id, "body": body}
    if conclusion != "success":
        return {"verdict": "error", "head": head, "run": run_id, "body": None}
    return {"verdict": "unavailable", "head": head, "run": run_id, "body": None}


def current_pr_state(repo: str, pr: int) -> dict:
    pr_obj = json.loads(gh(
        "pr", "view", str(pr), "--repo", repo,
        "--json", "state,isDraft,headRefOid,comments",
    ))
    if pr_obj.get("state") == "OPEN" and not pr_obj.get("isDraft"):
        runs = api_json(
            f"repos/{repo}/actions/runs?head_sha={pr_obj['headRefOid']}&per_page=100"
        ).get("workflow_runs", [])
    else:
        runs = []
    return evaluate_review(pr_obj, runs, pr_obj.get("comments", []))


def describe(result: dict) -> str:
    verdict = result["verdict"]
    head = (result.get("head") or "")[:12]
    run = result.get("run")
    where = f" (run {run})" if run else ""
    if verdict == "clean":
        return f"OpenCode review clean for {head}{where}"
    if verdict == "findings":
        return f"OpenCode review findings for {head}{where}:\n\n{result.get('body') or ''}"
    if verdict == "pending":
        return f"OpenCode review pending for {head}{where}"
    if verdict == "draft":
        return f"PR is a draft; mark it ready for review (`gh pr ready`) so OpenCode can run (head {head})"
    if verdict == "closed":
        return f"PR is closed (head {head})"
    if verdict == "unavailable":
        return f"OpenCode review workflow finished for {head}{where} with no usable review comment (missing API key or review failed)"
    if verdict == "error":
        return f"OpenCode review workflow failed for {head}{where}"
    return f"OpenCode review comment for {head}{where} did not contain a recognizable verdict"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("pr", type=int, help="pull request number")
    parser.add_argument("--repo", default=None, help="owner/repo (default: current gh repository)")
    parser.add_argument("--wait", action="store_true", help="wait for the review of the current head")
    parser.add_argument("--timeout", type=float, default=900, help="seconds to wait with --wait (default 900)")
    parser.add_argument("--poll", type=float, default=10, help="seconds between polls (default 10)")
    parser.add_argument("--json", action="store_true", help="print the result as JSON")
    args = parser.parse_args()

    try:
        repo = args.repo or gh("repo", "view", "--json", "nameWithOwner", "-q", ".nameWithOwner").strip()
        deadline = time.monotonic() + args.timeout
        while True:
            result = current_pr_state(repo, args.pr)
            if result["verdict"] != "pending" or not args.wait or time.monotonic() >= deadline:
                break
            time.sleep(min(args.poll, max(0.0, deadline - time.monotonic())))
    except RuntimeError as exc:
        print(str(exc), file=sys.stderr)
        return 3

    if args.json:
        print(json.dumps(result, indent=2))
    else:
        print(describe(result))
    return EXIT.get(result["verdict"], 3)


if __name__ == "__main__":
    raise SystemExit(main())
