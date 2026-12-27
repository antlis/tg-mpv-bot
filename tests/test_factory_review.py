#!/usr/bin/env python3
"""Tests for scripts/factory_review.py's verdict and head-SHA binding logic."""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import factory_review as review

HEAD = "a" * 40
RUN = [{
    "id": 123,
    "head_sha": HEAD,
    "path": ".github/workflows/opencode-review.yml",
    "status": "completed",
    "conclusion": "success",
    "created_at": "2026-12-27T02:15:00Z",
}]


def comment(body: str, login: str = "github-actions[bot]", cid: str = "1") -> dict:
    return {"id": cid, "author": {"login": login}, "body": body}


def pr(is_draft: bool = False, state: str = "OPEN") -> dict:
    return {"state": state, "isDraft": is_draft, "headRefOid": HEAD}


class VerdictTests(unittest.TestCase):
    def test_parses_clean_and_findings(self):
        self.assertEqual(review.parse_verdict("<!-- opencode-review -->\n\nNo findings."), "clean")
        self.assertEqual(review.parse_verdict("## High\n- bug"), "findings")
        self.assertEqual(review.parse_verdict("## Medium\n- bug"), "findings")
        self.assertEqual(review.parse_verdict("## Low\n- nit"), "findings")
        self.assertEqual(review.parse_verdict("looks fine"), "unknown")

    def test_headings_with_no_findings_are_clean(self):
        body = (
            "<!-- opencode-review -->\n\n## High\n\nNo findings.\n\n"
            "## Medium\n\nNo findings.\n\n## Low\n\nNo findings.\n"
        )
        self.assertEqual(review.parse_verdict(body), "clean")
        mixed = body.replace("## Medium\n\nNo findings.", "## Medium\n\n- bug")
        self.assertEqual(review.parse_verdict(mixed), "findings")

    def test_empty_or_preamble_review_is_not_clean(self):
        self.assertEqual(review.parse_verdict("## High\n\n## Medium\n\nNo findings."), "findings")
        self.assertEqual(review.parse_verdict("intro finding\n\n## High\n\nNo findings."), "findings")
        self.assertEqual(review.parse_verdict("## High\n"), "findings")

    def test_extracts_run_id(self):
        self.assertEqual(review.extract_run_id("Updated · [run](https://github.com/o/r/actions/runs/42)"), 42)
        self.assertIsNone(review.extract_run_id("no run link"))

    def test_ignores_stale_comment_from_another_run(self):
        stale = comment("<!-- opencode-review -->\n\n[run](https://github.com/o/r/actions/runs/7)\n\nNo findings.")
        result = review.evaluate_review(pr(), RUN, [stale])
        self.assertEqual(result["verdict"], "unavailable")

    def test_matches_comment_from_current_head_run(self):
        body = "<!-- opencode-review -->\n\n[run](https://github.com/o/r/actions/runs/123)\n\nNo findings."
        result = review.evaluate_review(pr(), RUN, [comment(body)])
        self.assertEqual(result["verdict"], "clean")
        self.assertEqual(result["run"], 123)

    def test_findings_are_returned(self):
        body = "<!-- opencode-review -->\n\n[run](https://github.com/o/r/actions/runs/123)\n\n## High\n- bug"
        result = review.evaluate_review(pr(), RUN, [comment(body)])
        self.assertEqual(result["verdict"], "findings")
        self.assertIn("## High", result["body"])

    def test_findings_from_failed_review_gate_are_returned(self):
        body = "<!-- opencode-review -->\n\n[run](https://github.com/o/r/actions/runs/123)\n\n## High\n- bug"
        failed = [dict(RUN[0], conclusion="failure")]
        result = review.evaluate_review(pr(), failed, [comment(body)])
        self.assertEqual(result["verdict"], "findings")
        self.assertIn("## High", result["body"])

    def test_clean_comment_with_failed_gate_is_error(self):
        body = "<!-- opencode-review -->\n\n[run](https://github.com/o/r/actions/runs/123)\n\nNo findings."
        failed = [dict(RUN[0], conclusion="failure")]
        result = review.evaluate_review(pr(), failed, [comment(body)])
        self.assertEqual(result["verdict"], "error")

    def test_pending_without_run_for_head(self):
        self.assertEqual(review.evaluate_review(pr(), [], [])["verdict"], "pending")
        old_run = [dict(RUN[0], head_sha="b" * 40)]
        self.assertEqual(review.evaluate_review(pr(), old_run, [])["verdict"], "pending")
        running = [dict(RUN[0], status="in_progress", conclusion="")]
        self.assertEqual(review.evaluate_review(pr(), running, [])["verdict"], "pending")

    def test_draft_and_failed_workflow(self):
        self.assertEqual(review.evaluate_review(pr(is_draft=True), RUN, [])["verdict"], "draft")
        failed = [dict(RUN[0], conclusion="failure")]
        self.assertEqual(review.evaluate_review(pr(), failed, [])["verdict"], "error")

    def test_latest_sticky_ignores_other_bots_and_older(self):
        older = comment("<!-- opencode-review -->\nNo findings.", cid="1")
        newer = comment("<!-- opencode-review -->\n## High", cid="2")
        other = comment("not a review", cid="3")
        picked = review.latest_sticky([older, other, newer])
        self.assertEqual(picked["id"], "2")


if __name__ == "__main__":
    unittest.main()
