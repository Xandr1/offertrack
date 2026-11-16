import sys
import unittest
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from cloud import Failure
from verify_workflow_run import verify

NOW = datetime(2026, 11, 16, 12, tzinfo=UTC)
SHA = "a" * 40
REPO = "Xandr1/offertrack"


def run(**changes):
    value = {"id": 1, "workflow_id": 42, "head_sha": SHA, "head_branch": "main",
             "head_repository": {"full_name": REPO}, "path": ".github/workflows/osv-scan.yml",
             "event": "push", "status": "completed", "conclusion": "success",
             "run_started_at": "2026-11-16T10:00:00Z", "updated_at": "2026-11-16T10:05:00Z"}
    return dict(value, **changes)


class GitHub:
    def __init__(self, runs):
        self.runs = runs
        self.definition = {"id": 42, "path": ".github/workflows/osv-scan.yml", "state": "active"}

    def request(self, method, url, **kwargs):
        assert method == "GET"
        if "/runs?" not in url:
            return self.definition
        query = parse_qs(urlsplit(url).query)
        assert query["head_sha"] == [SHA] and query["branch"] == ["main"]
        start = (int(query["page"][0]) - 1) * 100
        return {"total_count": len(self.runs), "workflow_runs": self.runs[start:start + 100]}


class WorkflowGateTest(unittest.TestCase):
    def check(self, runs):
        return verify(GitHub(runs), "offline-test-token", REPO, SHA, now=NOW)

    def test_valid_fresh_exact_sha_success_for_supported_events(self):
        for event in ("push", "schedule", "workflow_dispatch"):
            self.assertEqual(1, self.check([run(event=event)]))

    def test_missing_stale_wrong_sha_branch_workflow_event_and_repository_fail(self):
        for change in ({"head_sha": "b" * 40}, {"head_branch": "feature"}, {"workflow_id": 43},
                       {"path": ".github/workflows/ci.yml"}, {"event": "pull_request"},
                       {"head_repository": {"full_name": "fork/offertrack"}},
                       {"run_started_at": "2026-11-15T11:59:59Z"}):
            with self.subTest(change=change), self.assertRaises(Failure):
                self.check([run(**change)])
        with self.assertRaises(Failure):
            self.check([])

    def test_all_non_success_and_noncompleted_statuses_fail(self):
        for conclusion in ("failure", "cancelled", "skipped", "timed_out", "neutral", "action_required", None):
            with self.subTest(conclusion=conclusion), self.assertRaises(Failure):
                self.check([run(conclusion=conclusion)])
        for status in ("queued", "in_progress", "waiting", "requested"):
            with self.assertRaises(Failure):
                self.check([run(status=status)])

    def test_newer_completed_failure_supersedes_success_including_rerun(self):
        newer = run(id=2, conclusion="failure", run_started_at="2026-11-16T11:00:00Z", updated_at="2026-11-16T11:05:00Z")
        for runs in ([run(), newer], [newer, run()], [dict(newer, id=1, run_attempt=2)]):
            with self.assertRaises(Failure):
                self.check(runs)
        self.assertEqual(1, self.check([run(), dict(newer, status="in_progress")]))

    def test_new_success_after_failure_and_original_created_at_is_irrelevant(self):
        old_failure = run(id=2, conclusion="failure", updated_at="2026-11-16T09:00:00Z", run_started_at="2026-11-16T08:00:00Z")
        self.assertEqual(1, self.check([old_failure, run(created_at="2020-01-01T00:00:00Z", run_attempt=2)]))

    def test_older_slow_success_does_not_override_newer_quick_failure(self):
        slow_success = run(updated_at="2026-11-16T11:55:00Z")
        quick_failure = run(id=2, conclusion="failure", run_started_at="2026-11-16T11:00:00Z", updated_at="2026-11-16T11:05:00Z")
        with self.assertRaises(Failure):
            self.check([slow_success, quick_failure])

    def test_exact_freshness_boundary_and_future_or_malformed_timestamps(self):
        self.assertEqual(1, self.check([run(run_started_at="2026-11-15T12:00:00Z")]))
        for change in ({"updated_at": "2026-11-17T00:00:00Z"}, {"run_started_at": "2026-11-16T11:00:00Z"},
                       {"updated_at": None}, {"run_started_at": "invalid"}):
            with self.assertRaises(Failure):
                self.check([run(**change)])

    def test_pagination_checks_newer_failures_beyond_first_page(self):
        runs = [run(id=index) for index in range(1, 101)]
        runs.append(run(id=101, conclusion="failure", updated_at="2026-11-16T11:00:00Z"))
        with self.assertRaises(Failure):
            self.check(runs)

    def test_unexpected_workflow_identity_and_scanner_metadata_fail_closed(self):
        for definition in ({}, {"id": 42, "path": ".github/workflows/evil.yml", "state": "active"},
                           {"id": 42, "path": ".github/workflows/osv-scan.yml", "state": "disabled_manually"}):
            github = GitHub([run()])
            github.definition = definition
            with self.assertRaises(Failure):
                verify(github, "token", REPO, SHA, now=NOW)
        with self.assertRaises(Failure):
            self.check([None])


if __name__ == "__main__":
    unittest.main(verbosity=2)
