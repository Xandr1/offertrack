#!/usr/bin/env python3
"""Reusable release gate for a trusted workflow's exact-SHA, fresh successful run."""

from __future__ import annotations

import argparse
import os
import re
import sys
from datetime import UTC, datetime, timedelta
from urllib.parse import urlencode

from cloud import Failure, Http


def timestamp(value):
    if not isinstance(value, str) or not value.endswith("Z"):
        raise Failure("Invalid workflow timestamp")
    try:
        return datetime.fromisoformat(value)
    except ValueError:
        raise Failure("Invalid workflow timestamp") from None


def verify(http, token, repo, sha, workflow="osv-scan.yml", branch="main", max_age_hours=24, now=None):
    if (not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repo)
            or not re.fullmatch(r"[0-9a-f]{40}", sha)
            or not re.fullmatch(r"[a-zA-Z0-9_-]+\.yml", workflow)
            or branch != "main" or not 1 <= max_age_hours <= 24 or not token):
        raise Failure("Invalid release gate scope or freshness limit")
    now = now or datetime.now(UTC)
    base = f"https://api.github.com/repos/{repo}/actions/workflows/{workflow}"
    definition = http.request("GET", base, token=token)
    workflow_id = definition.get("id")
    expected_path = ".github/workflows/" + workflow
    if type(workflow_id) is not int or definition.get("path") != expected_path or definition.get("state") != "active":
        raise Failure("Expected release-gate workflow is missing, disabled, or has an unexpected identity")
    completed = []
    inventory_count = None
    for page in range(1, 11):
        response = http.request("GET", base + "/runs?" + urlencode({
            "branch": branch, "head_sha": sha, "per_page": 100, "page": page,
        }), token=token)
        runs, count = response.get("workflow_runs"), response.get("total_count")
        if not isinstance(runs, list) or type(count) is not int or count < 0 or count > 1000:
            raise Failure("Invalid or oversized workflow-run inventory")
        if inventory_count is None:
            inventory_count = count
        if count != inventory_count or len(runs) != min(100, max(0, count - (page - 1) * 100)):
            raise Failure("Incomplete or changing workflow-run inventory; retry the gate")
        for run in runs:
            if not isinstance(run, dict):
                raise Failure("Malformed workflow-run metadata")
            if (run.get("head_sha") != sha or run.get("head_branch") != branch
                    or run.get("workflow_id") != workflow_id or run.get("path") != expected_path
                    or run.get("event") not in {"push", "schedule", "workflow_dispatch"}
                    or run.get("head_repository", {}).get("full_name") != repo):
                continue
            if run.get("status") == "completed":
                start, end = timestamp(run.get("run_started_at")), timestamp(run.get("updated_at"))
                if start > end or end > now or type(run.get("id")) is not int:
                    raise Failure("Inconsistent workflow-run timestamps/identity")
                completed.append((end, run["id"], start, run.get("conclusion")))
        if page * 100 >= count:
            break
        if len(runs) != 100:
            raise Failure("Incomplete workflow-run inventory")
    if not completed:
        raise Failure("No qualifying completed scan for the exact SHA on trusted main")
    # Never select an older success over a newer failed/cancelled/skipped attempt.
    # Start time orders attempts, including reruns of an older run ID. An older
    # slow success must not supersede a newer scan that failed more quickly.
    end, run_id, start, conclusion = max(completed, key=lambda value: (value[2], value[1], value[0]))
    if conclusion != "success":
        raise Failure("The newest relevant completed scan did not succeed")
    # Use scan start, not artifact age or a rerun's old original created_at.
    if now - start > timedelta(hours=max_age_hours):
        raise Failure("The successful dependency scan is stale")
    return run_id


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--sha", required=True)
    parser.add_argument("--workflow", default="osv-scan.yml")
    parser.add_argument("--max-age-hours", type=int, default=24)
    args = parser.parse_args()
    try:
        run_id = verify(Http(), os.environ.get("GITHUB_TOKEN", ""), os.environ.get("GITHUB_REPOSITORY", ""),
                        args.sha, args.workflow, max_age_hours=args.max_age_hours)
    except (Failure, KeyError, TypeError, ValueError):
        error = sys.exception()
        detail = str(error) if isinstance(error, Failure) else "Malformed workflow-run metadata"
        print(f"release-gate: {detail}. Run {args.workflow} on main for the exact target SHA, wait for success, then retry deployment.", file=sys.stderr)
        return 1
    print(f"release-gate: fresh successful {args.workflow} run={run_id} for exact target SHA")
    return 0


if __name__ == "__main__":
    sys.exit(main())
