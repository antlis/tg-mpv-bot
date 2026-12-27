#!/usr/bin/env python3
"""Tests for scripts/factory_qa.py's parsing and QA gate decisions."""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import factory_qa as qa  # noqa: E402

HEAD = "a" * 40

ISSUE = {
    "number": 5,
    "title": "Add movie posters and descriptions from TMDB",
    "url": "https://github.com/o/r/issues/5",
    "body": "## Acceptance criteria\n\n- [ ] Poster cached\n- [x] Text fallback kept\n\n### Notes\n- [ ] Not a criterion\n",
}


def pr(is_draft=False, mergeable="MERGEABLE", merge_state="CLEAN"):
    return {
        "number": 6,
        "title": "Show movie posters and descriptions",
        "body": "Closes #5",
        "state": "OPEN",
        "isDraft": is_draft,
        "headRefOid": HEAD,
        "mergeable": mergeable,
        "mergeStateStatus": merge_state,
        "url": "https://github.com/o/r/pull/6",
        "comments": [],
    }


CHECKS = [
    {"name": "test (3.11)", "state": "SUCCESS", "bucket": "pass", "link": "https://example/run/1", "workflow": "CI"},
    {"name": "test (3.12)", "state": "SUCCESS", "bucket": "pass", "link": "https://example/run/2", "workflow": "CI"},
    {"name": "test (3.13)", "state": "SUCCESS", "bucket": "pass", "link": "https://example/run/3", "workflow": "CI"},
    {"name": "nix", "state": "SUCCESS", "bucket": "pass", "link": "https://example/run/4", "workflow": "CI"},
    {"name": "review-gate", "state": "SUCCESS", "bucket": "pass", "link": "https://example/run/5", "workflow": "OpenCode review"},
]
REQUIRED = ["test (3.11)", "test (3.12)", "test (3.13)", "nix", "review-gate"]
REVIEW = {"verdict": "clean", "head": HEAD, "run": 42, "body": "No findings."}


class ParsingTests(unittest.TestCase):
    def test_issue_ref(self):
        self.assertEqual(qa.parse_issue_ref("Summary\n\nCloses #199"), 199)
        self.assertEqual(qa.parse_issue_ref("Fixes: #7"), 7)
        self.assertIsNone(qa.parse_issue_ref("No issue link"))

    def test_acceptance_criteria(self):
        items = qa.parse_acceptance_criteria(ISSUE["body"])
        self.assertEqual(items, [
            {"checked": False, "text": "Poster cached"},
            {"checked": True, "text": "Text fallback kept"},
        ])


class EvaluateTests(unittest.TestCase):
    def test_passed_when_review_clean_checks_green_and_mergeable(self):
        report = qa.evaluate_qa(pr(), REVIEW, CHECKS, REQUIRED, ISSUE, "o/r")
        self.assertEqual(report["verdict"], "passed")
        self.assertEqual(report["blockers"], [])
        self.assertEqual(len(report["acceptance_criteria"]), 2)
        self.assertIn("https://github.com/o/r/actions/runs/42", report["gates"][1]["link"])

    def test_review_findings_fail(self):
        review = dict(REVIEW, verdict="findings")
        report = qa.evaluate_qa(pr(), review, CHECKS, REQUIRED, ISSUE, "o/r")
        self.assertEqual(report["verdict"], "failed")
        self.assertTrue(any("OpenCode review" in b for b in report["blockers"]))

    def test_pending_checks_pending(self):
        checks = [dict(CHECKS[0], bucket="pending", state="IN_PROGRESS"), *CHECKS[1:]]
        report = qa.evaluate_qa(pr(), REVIEW, checks, REQUIRED, ISSUE, "o/r")
        self.assertEqual(report["verdict"], "pending")

    def test_missing_required_check_is_pending(self):
        report = qa.evaluate_qa(pr(), REVIEW, CHECKS[1:], REQUIRED, ISSUE, "o/r")
        self.assertEqual(report["verdict"], "pending")

    def test_failed_check_fails(self):
        checks = [dict(CHECKS[0], bucket="fail", state="FAILURE"), *CHECKS[1:]]
        report = qa.evaluate_qa(pr(), REVIEW, checks, REQUIRED, ISSUE, "o/r")
        self.assertEqual(report["verdict"], "failed")

    def test_conflicting_merge_fails(self):
        report = qa.evaluate_qa(pr(mergeable="CONFLICTING", merge_state="DIRTY"), REVIEW, CHECKS,
                                REQUIRED, ISSUE, "o/r")
        self.assertEqual(report["verdict"], "failed")

    def test_unknown_or_missing_mergeability_is_pending(self):
        for mergeable, merge_state in ((None, None), ("UNKNOWN", "UNKNOWN")):
            report = qa.evaluate_qa(
                pr(mergeable=mergeable, merge_state=merge_state), REVIEW, CHECKS,
                REQUIRED, ISSUE, "o/r",
            )
            self.assertEqual(report["verdict"], "pending")

    def test_behind_and_unstable_merge_states_fail(self):
        for merge_state in ("BEHIND", "UNSTABLE", "BLOCKED"):
            report = qa.evaluate_qa(
                pr(merge_state=merge_state), REVIEW, CHECKS, REQUIRED, ISSUE, "o/r",
            )
            self.assertEqual(report["verdict"], "failed")

    def test_required_checks_uses_github_api_endpoint(self):
        seen = []

        def fake_gh_json(*args):
            seen.append(args)
            return {"contexts": ["test (3.11)"]}

        original = qa.gh_json
        qa.gh_json = fake_gh_json
        try:
            checks, source = qa.required_checks("o/r", "master")
        finally:
            qa.gh_json = original
        self.assertEqual(checks, ["test (3.11)"])
        self.assertEqual(source, "branch protection")
        self.assertEqual(seen, [("api", "repos/o/r/branches/master/protection/required_status_checks")])

    def test_required_check_lookup_failure_is_pending(self):
        report = qa.evaluate_qa(
            pr(), REVIEW, CHECKS, REQUIRED, ISSUE, "o/r",
            required_source="branch protection lookup failed: HTTP 403",
        )
        self.assertEqual(report["verdict"], "pending")
        self.assertTrue(any("Required checks" in b for b in report["blockers"]))

    def test_default_required_checks_fallback_is_surfaced(self):
        report = qa.evaluate_qa(
            pr(), REVIEW, CHECKS, REQUIRED, ISSUE, "o/r",
            required_source="default fallback (no branch protection contexts)",
        )
        self.assertEqual(report["verdict"], "passed")
        gate = next(g for g in report["gates"] if g["name"] == "Required checks")
        self.assertIn("default fallback", gate["detail"])

    def test_draft_pending(self):
        report = qa.evaluate_qa(pr(is_draft=True), REVIEW, CHECKS, REQUIRED, ISSUE, "o/r")
        self.assertEqual(report["verdict"], "pending")

    def test_render_comment_links_criteria(self):
        report = qa.evaluate_qa(pr(), REVIEW, CHECKS, REQUIRED, ISSUE, "o/r")
        body = qa.render_comment(report, "o/r", 6, report["pr_url"])
        self.assertTrue(body.startswith(qa.MARKER))
        self.assertIn("Factory QA", body)
        self.assertIn("test (3.11)", body)
        self.assertIn("Poster cached", body)
        self.assertIn("Human merge decision remains", body)


if __name__ == "__main__":
    unittest.main()
