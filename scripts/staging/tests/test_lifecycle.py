from __future__ import annotations

import contextlib
import copy
import io
import os
import unittest
from datetime import timedelta
from unittest.mock import Mock, patch
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlsplit

from staging_fixtures import Clock, DOMAIN, FakeHttp, LifecycleCase, NOW, OWNER, SENTINEL, state
import cloud
import lifecycle as lc
from maintenance import DEPLOYMENT_GATE


class LifecycleTest(LifecycleCase):
    def test_expired_activation_stuck_core_still_pauses_mail_and_stops_web_and_ai(self):
        http = FakeHttp(True)
        http.state.update(state="activating", phase="enable-core")
        http.schedule["state"] = "ENABLED"
        core = http.services["core"]
        core.update(reconciling=True, terminalCondition={"state": "CONDITION_FAILED"})
        self.clock.pause(8 * 3600)
        with self.assertRaises(lc.Failure):
            self.controller(http).execute("expire")
        self.assertEqual("stopping", http.state["state"])
        self.assertEqual("disable-core", http.state["phase"])
        self.assertEqual("PAUSED", http.schedule["state"])
        self.assertEqual(["web", "ai"], [body["name"].rsplit("-", 1)[1] for _, _, body in http.resource_writes()])
        self.assertEqual("ALWAYS", http.sql["settings"]["activationPolicy"])
        self.assertLess(self.clock.seconds - 8 * 3600, 300)
        core["reconciling"] = False
        http.state.update(expires_at=None, activated_at=None)
        self.assertEqual("off", self.controller(http).execute("expire"))

    def test_cold_sql_activation_and_pending_work(self):
        for field in ("sql_polls", "pending_operations"):
            for delay in (705, 1205):
                with self.subTest(field=field, delay=delay):
                    self.clock = Clock()
                    http = FakeHttp()
                    setattr(http, field, delay // 5)
                    if delay <= 1200:
                        self.assertEqual("on", self.controller(http).execute("on"))
                        self.assertEqual(delay, self.clock.seconds)
                    else:
                        with self.assertRaisesRegex(lc.Failure, "Timed out"):
                            self.controller(http).execute("on")
                        self.assertEqual(1200, self.clock.seconds)
                        self.assertFalse(any("/services/" in url for _, url, _ in http.resource_writes()))

    def test_failed_current_operation_cannot_hide_behind_visible_fields(self):
        http = FakeHttp(True)
        http.run_patch_failed = True
        with self.assertRaisesRegex(lc.Failure, "run-operation-2.*code=9") as failure:
            self.controller(http).execute("off")
        self.assertNotIn(SENTINEL, str(failure.exception))
        self.assertTrue(all(lc.Lifecycle.disabled(value) for value in http.services.values()))
        self.assertEqual("ALWAYS", http.sql["settings"]["activationPolicy"])
        self.assertEqual("stopping", http.state["state"])
        http.run_patch_failed = False
        self.assertEqual("off", self.controller(http).execute("expire"))
        self.assertEqual(6, len(http.operations), "each failed write needs fresh confirmation")

    def test_interrupted_patch_is_polled_before_retry_even_when_scaling_is_visible(self):
        for interruption in ("timeout", "interrupt", "delayed"):
            with self.subTest(interruption=interruption):
                self.clock = Clock()
                http = FakeHttp(True)
                request = http.request
                polls = 0

                def poll(method, url, **kwargs):
                    nonlocal polls
                    result = request(method, url, **kwargs)
                    if url.endswith("/operations/run-operation-1"):
                        polls += 1
                        if interruption == "interrupt":
                            raise KeyboardInterrupt
                        if interruption == "timeout" or polls < 4:
                            return {"name": result["name"]}
                    return result

                http.request = poll
                if interruption != "delayed":
                    with self.assertRaises(KeyboardInterrupt if interruption == "interrupt" else lc.Failure):
                        self.controller(http).execute("off")
                    self.assertTrue(lc.Lifecycle.disabled(http.services["web"]))
                    self.assertIn("web", http.state["run_writes"])
                    self.assertEqual("ALWAYS", http.sql["settings"]["activationPolicy"])
                    http.request = request
                    http.calls.clear()
                    self.assertEqual("off", self.controller(http).execute("expire"))
                    self.assertTrue(any(url.endswith("/operations/run-operation-1") for _, url, _ in http.calls))
                else:
                    self.assertEqual("off", self.controller(http).execute("off"))
                    self.assertEqual(4, polls)
                self.assertEqual(3, len(http.operations))
                self.assertFalse(http.state["run_writes"])

    def test_missing_foreign_or_terminal_acknowledgement_and_no_blind_retry(self):
        for response in ({}, {"name": lc.PARENT.replace(lc.PROJECT, "foreign") + "/operations/secret"},
                         {"name": lc.PARENT.replace(lc.REGION, "other") + "/operations/secret"},
                         {"name": lc.PARENT + "/operations/run-operation-1", "done": True,
                          "error": {"code": 7, "message": SENTINEL}}, None):
            with self.subTest(response=response):
                http = FakeHttp(True)
                request = http.request

                def lost(method, url, **kwargs):
                    result = request(method, url, **kwargs)
                    if method == "PATCH" and "offertrack-stg-web?" in url:
                        if response is None:
                            raise cloud.ApiFailure(503)
                        return response
                    return result

                http.request = lost
                with self.assertRaises(lc.Failure) as failure:
                    self.controller(http).execute("off")
                self.assertNotIn(SENTINEL, str(failure.exception))
                self.assertEqual("ALWAYS", http.sql["settings"]["activationPolicy"])
                self.assertFalse(any("/operations/secret" in url for _, url, _ in http.calls))
                http.request = request
                http.services["web"]["reconciling"] = True
                with self.assertRaises(lc.Failure):
                    self.controller(http).execute("expire")
                self.assertEqual(3, len(http.operations))
                http.services["web"]["reconciling"] = False
                self.assertEqual("off", self.controller(http).execute("expire"))

    def test_current_failure_or_observed_route_change_keeps_sql_available(self):
        for fault in ("revision", "observedGeneration", "terminal"):
            with self.subTest(fault=fault):
                http = FakeHttp(True)
                original = http.request

                def changed(method, url, **kwargs):
                    result = original(method, url, **kwargs)
                    if method == "PATCH" and "offertrack-stg-core?" in url:
                        core = http.services["core"]
                        if fault == "revision":
                            core["trafficStatuses"][0]["revision"] = "offertrack-stg-core-wrong"
                        elif fault == "terminal":
                            core["terminalCondition"]["state"] = "CONDITION_FAILED"
                        else:
                            core["observedGeneration"] = "1"
                    return result

                http.request = changed
                with self.assertRaises(lc.Failure):
                    self.controller(http).execute("off")
                self.assertEqual("ALWAYS", http.sql["settings"]["activationPolicy"])

    def test_cumulative_budget_and_due_expiry_during_failed_validation(self):
        http = FakeHttp()
        http.pending_operations = http.sql_polls = 230
        controller = self.controller(http)
        with self.assertRaises(lc.Failure):
            controller.execute("on")
        self.assertLessEqual(self.clock.seconds, 37 * 60)
        self.assertIsNone(http.state["lock"])
        self.clock = Clock()
        http = FakeHttp(True)
        http.state["expires_at"] = lc.stamp(NOW + timedelta(seconds=4))
        http.services["core"]["reconciling"] = True
        with self.assertRaisesRegex(lc.Failure, "disable-core"):
            self.controller(http).execute("expire")
        self.assertEqual("stopping", http.state["state"])
        self.assertEqual(4, self.clock.seconds)

    def test_migration_job_uncertainty_excludes_all_shutdown_writes(self):
        for drift in ({"reconciling": True}, {"observedGeneration": "2"}, {"executionCount": 1, "latestCreatedExecution": {}},
                      {"latestCreatedExecution": {"completionStatus": "EXECUTION_PENDING"}}):
            http = FakeHttp(True)
            http.schedule["state"] = "ENABLED"
            http.migration_job.update(drift)
            with self.subTest(drift=drift), self.assertRaisesRegex(lc.Failure, "migration"):
                self.controller(http).execute("off")
            self.assertEqual("ENABLED", http.schedule["state"])
            self.assertEqual([], http.resource_writes())

    def test_dropped_candidate_timeout_survives_partial_shutdown(self):
        http = FakeHttp(True)
        http.services["web"]["traffic"].append({"tag": "candidate", "revision": "offertrack-stg-web-slow"})
        request = http.request

        def revision(method, url, **kwargs):
            result = request(method, url, **kwargs)
            if url.endswith("/revisions/offertrack-stg-web-slow"):
                result["timeout"] = "350s"
            return result

        http.request = revision
        http.services["core"]["reconciling"] = True
        with self.assertRaises(lc.Failure):
            self.controller(http).execute("off")
        self.assertTrue(lc.Lifecycle.disabled(http.services["web"]))
        http.services["core"]["reconciling"] = False
        self.assertEqual("off", self.controller(http).execute("expire"))
        self.assertGreaterEqual(self.clock.seconds, 360)

    def test_on_from_off_and_repeated_on_preserves_expiration_and_images(self):
        http = FakeHttp()
        before = copy.deepcopy(http.services)
        self.controller(http).execute("on")
        expiry = http.state["expires_at"]
        self.assertEqual("on", http.state["state"])
        self.assertEqual(lc.stamp(NOW + timedelta(hours=8)), expiry)
        self.clock.pause(60)
        http.calls.clear()
        self.controller(http).execute("on", hours=20)
        self.assertEqual(expiry, http.state["expires_at"])
        self.assertEqual([], http.resource_writes())
        for name in lc.SERVICES:
            self.assertEqual(before[name]["template"], http.services[name]["template"])
            self.assertEqual(before[name]["traffic"], http.services[name]["traffic"])
            self.assertEqual(2, http.services[name]["scaling"]["maxInstanceCount"])
        self.assertIn("operator action required", self.output.getvalue())
        self.assertNotIn(SENTINEL, self.output.getvalue())

    def test_on_preserves_deployment_maintenance_and_points_to_redeploy(self):
        http = FakeHttp()
        for matcher in http.edge["pathMatchers"]:
            matcher["routeRules"][-1]["priority"] = DEPLOYMENT_GATE
        before = copy.deepcopy(http.edge)
        code, summary, _ = self.run_controller("on", self.controller(http))
        self.assertEqual(0, code)
        self.assertEqual(before, http.edge)
        self.assertIn("Observed maintenance: enabled (deployment)", summary)
        self.assertIn("Deploy staging", self.output.getvalue())
        self.assertNotIn("Terraform", self.output.getvalue())

    def test_legacy_adoption_under_maintenance_does_not_infer_mail_readiness(self):
        http = FakeHttp()
        http.state = None
        self.controller(http).execute("off", initialize=True)
        self.controller(http).execute("on")
        self.assertIsNone(http.state.get("mail_release"))
        self.assertEqual("PAUSED", http.schedule["state"])
        self.assertEqual("on", http.state["state"])
        self.assertEqual("ALWAYS", http.sql["settings"]["activationPolicy"])
        http.maintenance = False
        with self.assertRaisesRegex(lc.Failure, "deployment required"):
            self.controller(http).execute("on")
        self.assertEqual("PAUSED", http.schedule["state"])

    def test_on_checks_maintenance_and_mail_release_before_starting_infrastructure(self):
        for scenario in ("missing release", "stale release", "maintenance unavailable", "mail job unavailable"):
            with self.subTest(scenario=scenario):
                self.clock = Clock()
                http = FakeHttp()
                http.maintenance = False
                if scenario != "missing release":
                    http.state["mail_release"] = http.release_marker()
                if scenario == "stale release":
                    http.mail_job.update(generation="2", observedGeneration="2")
                    http.schedule["state"] = "ENABLED"
                elif scenario == "maintenance unavailable":
                    http.failure = ("GET", "compute.googleapis.com", 503)
                elif scenario == "mail job unavailable":
                    http.failure = ("GET", lc.MAIL_URL, 503)
                expected = "HTTP 503" if "unavailable" in scenario else "deployment required"
                with self.assertRaisesRegex(lc.Failure, expected):
                    self.controller(http).execute("on")
                self.assertEqual("off", http.state["state"])
                self.assertIsNone(http.state["activated_at"])
                self.assertIsNone(http.state["expires_at"])
                self.assertIsNone(http.state["lock"])
                self.assertEqual([], http.resource_writes())
                self.assertEqual("NEVER", http.sql["settings"]["activationPolicy"])
                self.assertTrue(all(lc.Lifecycle.disabled(value) for value in http.services.values()))
                self.assertEqual("PAUSED", http.schedule["state"])

    def test_mail_release_is_preserved_across_off_on_renew_and_expiry(self):
        http = FakeHttp(True)
        marker = http.release_marker()
        # Older v1 release metadata also recorded AI/Web revisions.
        http.state["mail_release"] = {**marker, "ai": "offertrack-stg-ai-old", "web": "offertrack-stg-web-old"}
        http.schedule["state"] = "ENABLED"
        self.controller(http).execute("off")
        self.assertEqual(marker, http.state["mail_release"])
        self.assertEqual("PAUSED", http.schedule["state"])
        for component in ("ai", "web"):
            service = http.services[component]
            revision = service["name"] + f"/revisions/offertrack-stg-{component}-new"
            service.update(latestCreatedRevision=revision, latestReadyRevision=revision)
            service["trafficStatuses"] = [{"revision": revision, "percent": 100}]
        http.calls.clear()
        self.controller(http).execute("on")
        self.assertEqual("ENABLED", http.schedule["state"])
        self.assertFalse(any(lc.MAIL_JOB + "/executions" in url for _, url, _ in http.calls))
        http.calls.clear()
        self.controller(http).execute("on", hours=2, renew=True)
        self.controller(http).execute("expire")
        self.assertFalse(any(method == "POST" and "cloudscheduler" in url for method, url, _ in http.calls))
        self.assertFalse(any(lc.MAIL_JOB + "/executions" in url for _, url, _ in http.calls))
        self.assertEqual(marker, http.state["mail_release"])
        self.clock.pause(2 * 3600)
        self.controller(http).execute("expire")
        self.assertEqual("PAUSED", http.schedule["state"])
        self.assertEqual("NEVER", http.sql["settings"]["activationPolicy"])
        http.calls.clear()
        self.controller(http).execute("expire")
        self.assertTrue(all(method == "GET" for method, _, _ in http.calls))

    def test_mail_shutdown_drains_a_late_dispatch_and_an_older_cancelling_execution(self):
        http = FakeHttp(True)
        http.schedule["state"] = "ENABLED"
        # A newer completed execution cannot prove an older one is idle,
        # including one beyond the first history page.
        older = {"name": lc.SCHEDULE_NAME + "/executions/older", "reconciling": True,
                 "completionTime": lc.stamp(NOW)}
        http.mail_executions = [{"name": f"{lc.SCHEDULE_NAME}/executions/completed-{index}",
                                 "completionTime": lc.stamp(NOW)} for index in range(100)] + [older]
        late = {"name": lc.SCHEDULE_NAME + "/executions/late", "runningCount": 1}
        original_pause = self.clock.pause
        controller = self.controller(http)

        def pause(seconds):
            original_pause(seconds)
            if self.clock.seconds >= 30 and late not in http.mail_executions:
                http.mail_executions.insert(0, late)
                http.mail_job.update(executionCount=len(http.mail_executions),
                                     latestCreatedExecution={"name": late["name"], "completionStatus": "EXECUTION_RUNNING"})
            if self.clock.seconds >= 90:
                late.update(completionTime=lc.stamp(self.clock.now()), runningCount=0)
                http.mail_job["latestCreatedExecution"].update(completionTime=late["completionTime"],
                                                               completionStatus="EXECUTION_SUCCEEDED")
            if self.clock.seconds >= lc.MAIL_DISPATCH_GRACE_SECONDS + 15:
                older["reconciling"] = False

        controller.pause = pause
        controller.execute("off")
        self.assertFalse(older["reconciling"])
        self.assertEqual(0, late["runningCount"])
        self.assertEqual("NEVER", http.sql["settings"]["activationPolicy"])
        pause_index = next(i for i, (_, url, _) in enumerate(http.calls) if url.endswith(":pause"))
        sql_index = next(i for i, (method, url, _) in enumerate(http.calls)
                         if method == "PATCH" and "/instances/" in url)
        self.assertLess(pause_index, sql_index)

    def test_unfinished_dispatch_keeps_sql_available_even_before_list_visibility(self):
        for appears_during_scan in (False, True):
            with self.subTest(appears_during_scan=appears_during_scan):
                self.clock = Clock()
                http = FakeHttp(True)
                pending = {"executionCount": 1, "latestCreatedExecution": {
                    "name": lc.SCHEDULE_NAME + "/executions/late", "completionStatus": "EXECUTION_PENDING"}}
                if appears_during_scan:
                    original = http.request

                    def request(method, url, **kwargs):
                        result = original(method, url, **kwargs)
                        if lc.MAIL_JOB + "/executions" in url:
                            http.mail_job.update(pending)
                        return result

                    http.request = request
                else:
                    http.mail_job.update(pending)
                with self.assertRaisesRegex(lc.Failure, "Timed out during mail execution drain"):
                    self.controller(http).execute("off")
                self.assertEqual("ALWAYS", http.sql["settings"]["activationPolicy"])
                self.assertEqual("stopping", http.state["state"])
                # The pending job blocks shutdown without rescanning old history.
                self.assertEqual(int(appears_during_scan), sum(lc.MAIL_JOB + "/executions" in url for _, url, _ in http.calls))

    def test_mail_shutdown_failures_keep_sql_available(self):
        for scenario in ("missing schedule", "missing job permission", "missing execution permission", "retry drift", "interrupted"):
            with self.subTest(scenario=scenario):
                self.clock = Clock()
                http = FakeHttp(True)
                http.schedule["state"] = "ENABLED"
                controller = self.controller(http)
                if scenario == "missing schedule":
                    http.failure = ("GET", "cloudscheduler.googleapis.com", 404)
                elif scenario == "missing job permission":
                    http.failure = ("GET", lc.MAIL_URL, 403)
                elif scenario == "missing execution permission":
                    http.failure = ("GET", lc.MAIL_JOB + "/executions", 403)
                elif scenario == "retry drift":
                    http.schedule["retryConfig"]["retryCount"] = 1
                else:
                    controller.pause = Mock(side_effect=KeyboardInterrupt)
                with self.assertRaises((lc.Failure, KeyboardInterrupt)):
                    controller.execute("off")
                self.assertEqual("ALWAYS", http.sql["settings"]["activationPolicy"])
                self.assertIsNone(http.state["lock"])

    def test_unexpired_mail_check_retries_transient_reads_without_pausing(self):
        for target, failure in (
            (lc.SCHEDULE_URL, cloud.ApiFailure(503)),
            (lc.MAIL_URL, cloud.ApiFailure(503)),
            (lc.MAIL_URL, cloud.Failure("API connection failed or timed out")),
        ):
            with self.subTest(target=target, failure=type(failure).__name__):
                self.clock = Clock()
                http = FakeHttp(True)
                http.state["mail_release"] = http.release_marker()
                http.schedule["state"] = "ENABLED"
                original = http.request
                attempts = 0

                def request(method, url, **kwargs):
                    nonlocal attempts
                    if method == "GET" and url == target:
                        attempts += 1
                        if attempts == 1:
                            raise failure
                    return original(method, url, **kwargs)

                with patch.object(http, "request", side_effect=request):
                    self.assertEqual("unexpired", self.controller(http).execute("expire"))
                self.assertEqual(2, attempts)
                self.assertEqual("ENABLED", http.schedule["state"])
                self.assertFalse(any(method == "POST" and "cloudscheduler" in url for method, url, _ in http.calls))
                self.assertEqual([], http.resource_writes())

    def test_expiration_reconciles_off_if_lease_ends_during_mail_read_retry(self):
        http = FakeHttp(True)
        http.state["mail_release"] = http.release_marker()
        http.state["expires_at"] = lc.stamp(NOW + timedelta(seconds=3))
        http.schedule["state"] = "ENABLED"
        original = http.request

        def request(method, url, **kwargs):
            if method == "GET" and url == lc.MAIL_URL and self.clock.seconds == 0:
                raise cloud.ApiFailure(503)
            return original(method, url, **kwargs)

        with patch.object(http, "request", side_effect=request):
            self.assertEqual("off", self.controller(http).execute("expire"))
        self.assertEqual("off", http.state["state"])
        self.assertEqual("PAUSED", http.schedule["state"])
        self.assertEqual("NEVER", http.sql["settings"]["activationPolicy"])

    def test_unexpired_mail_check_reports_unavailability_without_pausing(self):
        for target in (lc.SCHEDULE_URL, lc.MAIL_URL):
            for status, attempts in ((503, 3), (403, 1)):
                with self.subTest(target=target, status=status):
                    self.clock = Clock()
                    http = FakeHttp(True)
                    http.state["mail_release"] = http.release_marker()
                    http.schedule["state"] = "ENABLED"
                    expiry = http.state["expires_at"]
                    http.failure = ("GET", target, status)
                    code, summary, error = self.run_controller("expire", self.controller(http))
                    self.assertEqual(1, code)
                    self.assertIn(f"HTTP {status}", error)
                    self.assertNotIn("Unexpired lease verified", summary)
                    self.assertIn("status unavailable (schedule unchanged)", summary)
                    self.assertEqual(attempts, sum(method == "GET" and url == target for method, url, _ in http.calls))
                    self.assertEqual("ENABLED", http.schedule["state"])
                    self.assertFalse(any(method == "POST" and "cloudscheduler" in url for method, url, _ in http.calls))
                    self.assertEqual([], http.resource_writes())
                    self.assertEqual("on", http.state["state"])
                    self.assertEqual(expiry, http.state["expires_at"])
                    self.assertIsNone(http.state["lock"])

    def test_enabled_schedule_drift_is_paused_during_on_and_expiration(self):
        for operation in ("on", "expire"):
            with self.subTest(operation=operation):
                http = FakeHttp(True)
                http.state["mail_release"] = http.release_marker()
                http.schedule["state"] = "ENABLED"
                http.schedule["retryConfig"]["retryCount"] = 1
                if operation == "expire":
                    http.failure = ("GET", lc.MAIL_URL, 503)
                with self.assertRaisesRegex(lc.Failure, "schedule differs"):
                    self.controller(http).execute(operation, renew=operation == "on")
                self.assertEqual("PAUSED", http.schedule["state"])
                self.assertEqual("ALWAYS", http.sql["settings"]["activationPolicy"])

    def test_only_a_rollout_that_prepares_migration_fences_the_previous_release(self):
        for failure in ("preparation", "drain", "migration"):
            with self.subTest(failure=failure):
                self.clock = Clock()
                http = FakeHttp(True)
                previous = http.release_marker()
                http.state["mail_release"] = previous
                http.schedule["state"] = "ENABLED"
                code, _, error = self.run_controller("deploy-acquire", self.controller(http))
                self.assertEqual(0, code, error)
                if failure != "preparation":
                    self.assertEqual(0, self.run_controller("deploy-maintenance", self.controller(http))[0])
                    if failure == "drain":
                        http.failure = ("GET", lc.MAIL_JOB + "/executions", 403)
                    code, _, error = self.run_controller("deploy-check", self.controller(http))
                    self.assertEqual(1 if failure == "drain" else 0, code, error)
                    self.assertEqual("PAUSED", http.schedule["state"])
                    http.failure = None
                code, _, error = self.run_controller("deploy-release", self.controller(http))
                self.assertEqual(0, code, error)
                self.controller(http).execute("on")
                self.assertEqual("PAUSED" if failure == "migration" else "ENABLED", http.schedule["state"])
                self.assertEqual(None if failure == "migration" else previous, http.state["mail_release"])

    def test_release_requires_fence_migration_verified_core_and_sender(self):
        for scenario in ("missing fence", "migration failed", "stale sender digest", "stale Core revision",
                         "bad secret pin", "wrong mode", "disabled TLS", "success"):
            with self.subTest(scenario=scenario):
                self.clock = Clock()
                http = FakeHttp(True)
                deployment = self.controller(http)
                deployment.acquire("deploy")
                if scenario != "missing fence":
                    deployment.phase_start("deploy")
                    deployment.deploy_maintenance()
                    deployment.deploy_check()
                if scenario == "migration failed":
                    http.migration_job["latestCreatedExecution"]["completionStatus"] = "EXECUTION_FAILED"
                if scenario == "stale sender digest":
                    http.mail_job["template"]["template"]["containers"][0]["image"] += "stale"
                expected = http.release_expected()
                if scenario == "stale Core revision":
                    expected["CORE_REVISION"] += "-stale"
                env = {entry["name"]: entry for entry in http.mail_job["template"]["template"]["containers"][0]["env"]}
                if scenario == "bad secret pin":
                    env["RATE_LIMIT_KEY_SECRET"]["valueSource"]["secretKeyRef"]["version"] = "latest"
                if scenario == "wrong mode":
                    env["OFFERTRACK_RUN_MODE"]["value"] = "server"
                if scenario == "disabled TLS":
                    env["MAIL_SMTP_STARTTLS_REQUIRED"]["value"] = "false"
                if scenario == "success":
                    deployment.deploy_complete(expected)
                    self.assertEqual(http.release_marker(), http.state["mail_release"])
                    self.assertEqual("ENABLED", http.schedule["state"])
                else:
                    with self.assertRaises(lc.Failure):
                        deployment.deploy_complete(expected)
                    self.assertIsNone(http.state.get("mail_release"))
                    self.assertEqual("PAUSED", http.schedule["state"])
                deployment.release()

    def test_mail_resume_recovers_only_after_durable_release_verification(self):
        for committed in (False, True):
            with self.subTest(committed=committed):
                self.clock = Clock()
                http = FakeHttp(True)
                deployment = self.controller(http)
                deployment.acquire("deploy")
                deployment.phase_start("deploy")
                deployment.deploy_maintenance()
                deployment.deploy_check()
                original = http.request

                def request(method, url, **kwargs):
                    if method == "POST" and url.endswith(":resume"):
                        self.assertEqual(http.release_marker(), http.state["mail_release"])
                        raise cloud.ApiFailure(503)
                    if not committed and method == "POST" and (kwargs.get("body") or {}).get("mail_release"):
                        raise KeyboardInterrupt
                    return original(method, url, **kwargs)

                with patch.object(http, "request", side_effect=request):
                    with self.assertRaises(cloud.ApiFailure if committed else KeyboardInterrupt):
                        deployment.deploy_complete(http.release_expected())
                self.assertEqual(http.release_marker() if committed else None, http.state["mail_release"])
                self.assertEqual("PAUSED", http.schedule["state"])
                deployment.release()
                self.controller(http).execute("on")
                self.assertEqual("ENABLED" if committed else "PAUSED", http.schedule["state"])

    def test_stale_release_or_unapproved_schedule_resume_cannot_restart_mail(self):
        for change in ("job update", "job replacement", "Core revision"):
            with self.subTest(change=change):
                self.clock = Clock()
                http = FakeHttp(True)
                http.state["mail_release"] = http.release_marker()
                if change == "job update":
                    http.mail_job.update(generation="2", observedGeneration="2")
                elif change == "job replacement":
                    http.mail_job["uid"] = "bbbbbbbb-bbbb-4bbb-bbbb-bbbbbbbbbbbb"
                else:
                    http.services["core"]["trafficStatuses"][0]["revision"] += "-changed"
                http.schedule["state"] = "ENABLED"
                with self.assertRaisesRegex(lc.Failure, "Mail schedule differs from the verified release"):
                    self.controller(http).execute("expire")
                self.assertEqual("PAUSED", http.schedule["state"])
                self.controller(http).execute("on")
                self.assertIsNone(http.state["mail_release"])
                self.assertEqual("PAUSED", http.schedule["state"])
                http.schedule["state"] = "ENABLED"
                with self.assertRaisesRegex(lc.Failure, "Mail schedule differs from the verified release"):
                    self.controller(http).execute("expire")
                self.assertEqual("PAUSED", http.schedule["state"])

    def test_off_from_on_and_repeated_off_with_no_resource_writes(self):
        http = FakeHttp(True)
        self.controller(http).execute("off")
        self.assertEqual("off", http.state["state"])
        self.assertIsNone(http.state["expires_at"])
        self.assertEqual("NEVER", http.sql["settings"]["activationPolicy"])
        self.assertTrue(all(lc.Lifecycle.disabled(value) for value in http.services.values()))
        writes = http.resource_writes()
        self.assertIn("web?", writes[0][1])
        self.assertIn("/instances/", writes[-1][1])
        self.assertGreaterEqual(self.clock.seconds, 70)
        http.calls.clear()
        self.controller(http).execute("off")
        self.assertEqual([], http.resource_writes())

    def test_automatic_patch_clears_manual_count_with_exact_mask_and_preserves_service(self):
        for explicit_null in (False, True):
            with self.subTest(explicit_null=explicit_null):
                http = FakeHttp()
                http.return_cleared_count = explicit_null
                before = copy.deepcopy(http.services["core"])
                controller = self.controller(http)
                controller.scale("core", True)
                writes = http.resource_writes()
                self.assertEqual(1, len(writes))
                method, url, body = writes[0]
                self.assertEqual("PATCH", method)
                self.assertEqual(controller.service_url("core"), url.split("?")[0])
                self.assertEqual({"updateMask": ["scaling.scalingMode,scaling.manualInstanceCount"]}, parse_qs(urlsplit(url).query))
                self.assertEqual({"name": before["name"], "etag": before["etag"],
                                  "scaling": {"scalingMode": "AUTOMATIC", "manualInstanceCount": None}}, body)
                expected = copy.deepcopy(before)
                expected.update(generation="2", observedGeneration="2")
                expected["scaling"]["scalingMode"] = "AUTOMATIC"
                if explicit_null:
                    expected["scaling"]["manualInstanceCount"] = None
                else:
                    expected["scaling"].pop("manualInstanceCount")
                self.assertEqual(expected, http.services["core"])
                controller.scale("core", True)
                self.assertEqual(1, len(http.resource_writes()), "Repeated ON must not create an update/revision")

    def test_manual_shutdown_patch_has_exact_zero_mask_and_preserves_service(self):
        http = FakeHttp(True)
        before = copy.deepcopy(http.services["core"])
        controller = self.controller(http)
        controller.scale("core", False)
        self.assertEqual([("PATCH", controller.service_url("core") + "?updateMask=scaling.scalingMode%2Cscaling.manualInstanceCount",
                           {"name": before["name"], "etag": before["etag"],
                            "scaling": {"scalingMode": "MANUAL", "manualInstanceCount": 0}})], http.resource_writes())
        expected = copy.deepcopy(before)
        expected.update(generation="2", observedGeneration="2")
        expected["scaling"].update(scalingMode="MANUAL", manualInstanceCount=0)
        self.assertEqual(expected, http.services["core"])
        controller.scale("core", False)
        self.assertEqual(1, len(http.resource_writes()), "Repeated OFF must not create an update/revision")

    def test_manual_zero_omits_automatic_limits_on_resumed_off_and_expiration(self):
        for operation in ("off", "expire"):
            with self.subTest(operation=operation):
                http = FakeHttp(True)
                http.state.update(state="stopping", phase="disable-web", activated_at=None, expires_at=None)
                http.services["web"]["scaling"] = {"scalingMode": "MANUAL", "manualInstanceCount": 0}
                http.services["core"]["scaling"] = {"maxInstanceCount": 10}
                http.services["ai"]["scaling"] = {"maxInstanceCount": 20}
                original = http.request

                def request(method, url, **kwargs):
                    result = original(method, url, **kwargs)
                    if method == "PATCH" and "/services/" in url:
                        name = kwargs["body"]["name"].rsplit("-", 1)[1]
                        http.services[name]["scaling"].pop("maxInstanceCount")
                    return result

                http.request = request
                self.assertEqual("off", self.controller(http).execute(operation))
                writes = http.resource_writes()
                self.assertEqual(3, len(writes))
                self.assertIn("core?", writes[0][1])
                self.assertIn("ai?", writes[1][1])
                self.assertIn("/instances/", writes[2][1])
                self.assertEqual("NEVER", http.sql["settings"]["activationPolicy"])
                self.assertEqual("off", http.state["state"])
                self.assertIsNone(http.state["lock"])

    def test_automatic_service_max_can_reappear_when_manual_zero_is_cleared(self):
        http = FakeHttp()
        core = http.services["core"]
        core["scaling"] = {"scalingMode": "MANUAL", "manualInstanceCount": 0}
        original = http.request

        def request(method, url, **kwargs):
            result = original(method, url, **kwargs)
            if method == "PATCH":
                core["scaling"] = {"maxInstanceCount": 10}
            return result

        http.request = request
        controller = self.controller(http)
        controller.scale("core", True)
        controller.scale("core", True)
        self.assertEqual(1, len(http.resource_writes()))
        self.assertEqual({"maxInstanceCount": 10}, core["scaling"])
        self.assertEqual({"maxInstanceCount": 2}, core["template"]["scaling"])

    def test_scaling_transition_rejects_other_service_or_revision_changes(self):
        manual = {"scalingMode": "MANUAL", "manualInstanceCount": 0}
        automatic = {"maxInstanceCount": 10}
        for enabled, before, after, change_revision in (
            (False, automatic, dict(manual, maxInstanceCount=12), False),
            (False, automatic, dict(manual, minInstanceCount=1), False),
            (False, automatic, dict(manual, extraLimit=1), False),
            (False, automatic, manual, True),
            (False, dict(manual, manualInstanceCount=1, maxInstanceCount=10), manual, False),
            (False, automatic, dict(manual, manualInstanceCount=1), False),
            (False, {"maxInstanceCount": 1}, manual, False),
            (True, manual, dict(automatic, minInstanceCount=1), False),
            (True, dict(manual, maxInstanceCount=10), {"maxInstanceCount": 15}, False),
            (True, manual, {"maxInstanceCount": True}, False),
            (True, manual, {"maxInstanceCount": 0}, False),
            (True, manual, {"maxInstanceCount": 1}, False),
        ):
            with self.subTest(enabled=enabled, after=after, change_revision=change_revision):
                http = FakeHttp(not enabled)
                core = http.services["core"]
                core["scaling"] = before.copy()
                original = http.request

                def request(method, url, **kwargs):
                    result = original(method, url, **kwargs)
                    if method == "PATCH":
                        core["scaling"] = after.copy()
                        if change_revision:
                            core["template"]["scaling"]["maxInstanceCount"] = 20
                    return result

                http.request = request
                with self.assertRaisesRegex(lc.Failure, "scaling limits|template/image"):
                    self.controller(http).scale("core", enabled)

    def test_mock_rejects_old_automatic_zero_payload_and_invalid_masks_or_etags(self):
        for scenario in ("old-zero", "missing-clear", "mask", "etag", "template", "manual-null"):
            http = FakeHttp()
            before = copy.deepcopy(http.services["core"])
            body = {"name": before["name"], "etag": before["etag"], "scaling": {"scalingMode": "AUTOMATIC", "manualInstanceCount": None}}
            mask = "scaling.scalingMode%2Cscaling.manualInstanceCount"
            if scenario == "old-zero":
                body["scaling"]["manualInstanceCount"] = 0
            elif scenario == "missing-clear":
                body["scaling"].pop("manualInstanceCount")
            elif scenario == "mask":
                mask = "scaling"
            elif scenario == "etag":
                body["etag"] = "stale"
            elif scenario == "template":
                body["template"] = before["template"]
            else:
                body["scaling"]["scalingMode"] = "MANUAL"
            with self.subTest(scenario=scenario), self.assertRaises(cloud.ApiFailure):
                http.request("PATCH", self.controller(http).service_url("core") + "?updateMask=" + mask, body=body)
            self.assertEqual(before, http.services["core"])

    def test_scaling_rejection_failure_and_pending_reconciliation_fail_boundedly(self):
        for scenario in ("rejected", "failed", "pending", "uncleared"):
            for enabled in (False, True):
                http = FakeHttp(active=not enabled)
                if scenario == "rejected":
                    http.failure = ("PATCH", "services/offertrack-stg-core")
                elif scenario == "failed":
                    http.run_patch_failed = True
                elif scenario == "pending":
                    http.run_patch_pending = True
                else:
                    if not enabled:
                        continue
                    original = http.request

                    def uncleared(method, url, original=original, http=http, **kwargs):
                        result = original(method, url, **kwargs)
                        if method == "PATCH":
                            http.services["core"]["scaling"]["manualInstanceCount"] = 0
                        return result

                    http.request = uncleared
                start = self.clock.seconds
                with self.subTest(scenario=scenario, enabled=enabled), self.assertRaises(lc.Failure):
                    self.controller(http).scale("core", enabled)
                if scenario == "rejected":
                    self.assertEqual("PATCH", http.calls[-1][0])
                self.assertLessEqual(self.clock.seconds - start, 300)

    def test_explicit_renewal_replaces_expiration_and_expiry_check_rereads_it(self):
        http = FakeHttp(True)
        self.clock.pause(3600)
        self.controller(http).execute("on", hours=20, renew=True)
        self.assertEqual(lc.stamp(NOW + timedelta(hours=21)), http.state["expires_at"])
        self.clock.pause(8 * 3600)
        http.calls.clear()
        self.controller(http).execute("expire")
        self.assertEqual("on", http.state["state"])
        self.assertEqual([], http.resource_writes())

    def test_expiration_turns_off_and_off_expiration_check_performs_only_reads(self):
        http = FakeHttp(True)
        self.clock.pause(8 * 3600)
        self.controller(http).execute("expire")
        http.calls.clear()
        self.controller(http).execute("expire")
        self.assertTrue(all(method == "GET" for method, _, _ in http.calls))

    def test_expired_on_requires_explicit_renewal(self):
        http = FakeHttp(True)
        self.clock.pause(8 * 3600)
        with self.assertRaisesRegex(lc.Failure, "expired"):
            self.controller(http).execute("on")
        self.assertEqual([], http.resource_writes())
        self.controller(http).execute("on", hours=2, renew=True)
        self.assertEqual("on", http.state["state"])

    def test_duration_bounds_and_off_only_bootstrap(self):
        for hours in (0, -1, 21, 1.5):
            with self.assertRaises(lc.Failure):
                self.controller(FakeHttp()).execute("on", hours=hours)
        http = FakeHttp(True)
        http.state = None
        self.controller(http).execute("off", initialize=True)
        self.assertEqual("off", http.state["state"])
        with self.assertRaises(lc.Failure):
            self.controller(FakeHttp()).execute("on", initialize=True)

    def test_partial_sql_startup_failure_keeps_lease_and_services_disabled_then_recovers(self):
        http = FakeHttp()
        http.operation_error = True
        with self.assertRaisesRegex(lc.Failure, "Cloud SQL activation operation failed"):
            self.controller(http).execute("on")
        self.assertEqual("activating", http.state["state"])
        self.assertEqual("sql-start", http.state["phase"])
        self.assertIsNotNone(http.state["expires_at"])
        self.assertTrue(all(lc.Lifecycle.disabled(value) for value in http.services.values()))
        http.operation_error = False
        self.controller(http).execute("on")
        self.assertEqual("on", http.state["state"])
        self.assertNotIn(SENTINEL, self.output.getvalue())

    def test_partial_run_shutdown_leaves_sql_running_and_resumes_from_recorded_phase(self):
        http = FakeHttp(True)
        http.failure = ("PATCH", "services/offertrack-stg-core")
        with self.assertRaises(lc.Failure):
            self.controller(http).execute("off")
        self.assertEqual("stopping", http.state["state"])
        self.assertEqual("disable-core", http.state["phase"])
        self.assertEqual("ALWAYS", http.sql["settings"]["activationPolicy"])
        self.assertTrue(lc.Lifecycle.disabled(http.services["web"]))
        http.failure = None
        self.controller(http).execute("off")
        self.assertEqual("off", http.state["state"])

    def test_on_after_interrupted_off_without_prior_lease_establishes_requested_duration(self):
        http = FakeHttp()
        http.services["core"]["scaling"]["scalingMode"] = "AUTOMATIC"
        http.failure = ("PATCH", "services/offertrack-stg-core")
        with self.assertRaises(lc.Failure):
            self.controller(http).execute("off")
        self.assertEqual("stopping", http.state["state"])
        self.assertIsNone(http.state["expires_at"])
        http.failure = None
        activation = self.clock.now()
        self.controller(http).execute("on", hours=8)
        self.assertEqual(lc.stamp(activation + timedelta(hours=8)), http.state["expires_at"])

    def test_active_pending_or_cancelling_migration_prevents_shutdown(self):
        for fields in ({}, {"runningCount": 1}, {"completionTime": "done", "reconciling": True}):
            http = FakeHttp(True)
            http.executions = [{"name": f"{lc.PARENT}/jobs/{lc.JOB}/executions/active", **fields}]
            with self.assertRaisesRegex(lc.Failure, "migration"):
                self.controller(http).execute("off")
            self.assertEqual([], http.resource_writes())

    def test_unexpected_tags_are_removed_without_changing_positive_traffic_distribution(self):
        http = FakeHttp(True)
        for name, value in http.services.items():
            value["traffic"] = [{"type": "TRAFFIC_TARGET_ALLOCATION_TYPE_REVISION", "revision": "old", "percent": 60, "tag": "stable"},
                                {"type": "TRAFFIC_TARGET_ALLOCATION_TYPE_REVISION", "revision": "new", "percent": 40},
                                {"type": "TRAFFIC_TARGET_ALLOCATION_TYPE_REVISION", "revision": "candidate", "tag": "candidate"},
                                {"type": "TRAFFIC_TARGET_ALLOCATION_TYPE_REVISION", "revision": "other", "tag": "unexpected"}]
            for item in value["traffic"]:
                item["revision"] = f"offertrack-stg-{name}-" + item["revision"]
            value["trafficStatuses"] = copy.deepcopy(value["traffic"])
        distribution = lc.Lifecycle.distribution(http.services["core"])
        self.controller(http).execute("off")
        self.assertEqual(distribution, http.services["core"]["traffic"])
        self.assertTrue(all(lc.Lifecycle.disabled(value) for value in http.services.values()))

    def test_tag_propagation_timeout_does_not_stop_sql(self):
        http = FakeHttp(True)
        http.services["web"]["trafficStatuses"].append({"tag": "candidate", "revision": "offertrack-stg-web-candidate"})
        http.stale_tags = True
        with self.assertRaisesRegex(lc.Failure, "Timed out"):
            self.controller(http).execute("off")
        self.assertEqual("ALWAYS", http.sql["settings"]["activationPolicy"])

    def test_on_does_not_reactivate_abandoned_candidate(self):
        http = FakeHttp()
        http.services["ai"]["trafficStatuses"].append({"tag": "candidate"})
        with self.assertRaisesRegex(lc.Failure, "Traffic tags remain"):
            self.controller(http).execute("on")

    def test_pending_gcp_operations_poll_and_timeout_without_blind_mutation(self):
        http = FakeHttp()
        http.pending_operations, http.busy = 3, 2
        self.controller(http).execute("on")
        self.assertGreaterEqual(self.clock.seconds, 25)
        http = FakeHttp()
        http.pending_operations = 1000
        with self.assertRaisesRegex(lc.Failure, "Timed out"):
            self.controller(http).execute("on")
        self.assertEqual([], http.resource_writes())

    def test_deployment_refuses_off_short_lease_and_disabled_or_stopped_runtime(self):
        for scenario in ("off", "short", "sql", "run"):
            http = FakeHttp(scenario != "off")
            if scenario == "short":
                http.state["expires_at"] = lc.stamp(NOW + timedelta(minutes=69))
            if scenario == "sql":
                http.sql["settings"]["activationPolicy"] = "NEVER"
            if scenario == "run":
                http.services["core"]["scaling"]["scalingMode"] = "MANUAL"
            controller = self.controller(http)
            controller.acquire("deploy")
            with self.assertRaises(lc.Failure):
                controller.active(minutes=70)
            self.assertEqual([], http.resource_writes())
        http = FakeHttp(True)
        controller = self.controller(http)
        controller.acquire("deploy")
        controller.active(minutes=70)
        controller.release()

    def test_inconsistent_off_expiration_check_fails_without_mutating(self):
        http = FakeHttp()
        http.services["ai"]["scaling"]["scalingMode"] = "AUTOMATIC"
        with self.assertRaisesRegex(lc.Failure, "inconsistent"):
            self.controller(http).execute("expire")
        self.assertTrue(all(method == "GET" for method, _, _ in http.calls))

    def test_drain_waits_without_polling_and_rechecks_before_sql_stop(self):
        for fault in ("generation", "enabled", "none"):
            with self.subTest(fault=fault):
                self.clock = Clock()
                http = FakeHttp(True)
                http.schedule["state"] = "ENABLED"
                controller = self.controller(http)
                def pause(seconds):
                    self.clock.pause(seconds)
                    if fault == "generation":
                        http.services["core"].update(generation="3", observedGeneration="3")
                    elif fault == "enabled":
                        http.services["web"]["scaling"] = {"scalingMode": "AUTOMATIC"}
                controller.pause = pause
                read = controller.service
                def check_wait(service):
                    self.assertFalse(0 < self.clock.seconds < lc.MAIL_DISPATCH_GRACE_SECONDS)
                    return read(service)
                controller.service = check_wait
                if fault == "none":
                    self.assertEqual("off", controller.execute("off"))
                else:
                    with self.assertRaises(lc.Failure):
                        controller.execute("off")
                    self.assertEqual("ALWAYS", http.sql["settings"]["activationPolicy"])
                    self.assertEqual("stopping", http.state["state"])
                self.assertGreaterEqual(self.clock.seconds, lc.MAIL_DISPATCH_GRACE_SECONDS)

    def test_interrupted_drain_reuses_deadline_and_respects_budget(self):
        http = FakeHttp(True)
        controller = self.controller(http)
        http.services["core"]["template"]["timeout"] = "3600s"
        with self.assertRaisesRegex(lc.Failure, "budget"):
            controller.execute("off")
        self.assertEqual("ALWAYS", http.sql["settings"]["activationPolicy"])
        deadline = lc.instant(http.state["drain_until"])
        self.clock.pause((deadline - self.clock.now()).total_seconds() - 150)
        http.services["core"]["template"]["timeout"] = "60s"
        self.assertEqual("off", self.controller(http).execute("expire"))
        self.assertGreaterEqual(self.clock.now(), deadline)

    def test_off_drains_older_revision_timeout_and_handles_failed_candidate_condition(self):
        http = FakeHttp(True)
        http.services["core"]["terminalCondition"]["state"] = "CONDITION_FAILED"
        original_request = http.request

        def request(method, url, **kwargs):
            result = original_request(method, url, **kwargs)
            if "/revisions/" in url:
                result["timeout"] = "300s"
            return result

        http.request = request
        self.controller(http).execute("off")
        self.assertGreaterEqual(self.clock.seconds, 310)
        self.assertEqual("off", http.state["state"])

    def test_migration_that_appears_during_drain_keeps_sql_running(self):
        http = FakeHttp(True)
        original_pause = self.clock.pause

        def pause(seconds):
            original_pause(seconds)
            http.executions = [{"name": f"{lc.PARENT}/jobs/{lc.JOB}/executions/new-migration"}]

        controller = self.controller(http)
        controller.pause = pause
        with self.assertRaisesRegex(lc.Failure, "migration"):
            controller.execute("off")
        self.assertEqual("ALWAYS", http.sql["settings"]["activationPolicy"])
        self.assertEqual("stopping", http.state["state"])

    def test_wrong_project_resource_and_runtime_contract_fail_before_changes(self):
        for scenario in ("project", "sql", "service", "image", "limit", "security"):
            http = FakeHttp(True)
            if scenario == "project":
                original = http.request

                def request(method, url, original=original, **kwargs):
                    value = original(method, url, **kwargs)
                    if "cloudresourcemanager" in url:
                        value["projectNumber"] = "999"
                    return value

                http.request = request
            elif scenario == "sql":
                http.sql["name"] = "foreign-sql"
            elif scenario == "service":
                http.services["core"]["name"] = "foreign-service"
            elif scenario == "image":
                http.services["core"]["template"]["containers"][0]["image"] = "image:latest"
            elif scenario == "limit":
                http.services["core"]["template"]["scaling"]["maxInstanceCount"] = 20
            else:
                http.services["core"]["invokerIamDisabled"] = False
            with self.subTest(scenario=scenario), self.assertRaises(lc.Failure):
                self.controller(http).execute("off" if scenario in ("project", "sql", "service") else "on")
            self.assertEqual([], http.resource_writes())
            if scenario in ("image", "limit", "security"):
                self.assertEqual("off", self.controller(http).execute("off"))


    def test_on_summary_requires_successful_health_and_reports_observed_maintenance(self):
        for maintenance in (True, False):
            with self.subTest(maintenance=maintenance):
                http = FakeHttp()
                http.maintenance = maintenance
                if not maintenance:
                    http.state["mail_release"] = http.release_marker()
                code, summary, _ = self.run_controller("on", self.controller(http))
                self.assertEqual(0, code)
                self.assertIn("Operation: on", summary)
                self.assertIn("ON verified after health checks", summary)
                self.assertIn("Lease expiry (UTC): " + lc.stamp(self.clock.now() + timedelta(hours=8)), summary)
                self.assertIn(f"Observed maintenance: {'enabled' if maintenance else 'disabled'}", summary)

    def test_scheduled_summary_distinguishes_unexpired_verified_off_and_automatic_off(self):
        http = FakeHttp(True)
        code, summary, _ = self.run_controller("expire", self.controller(http))
        self.assertEqual(0, code)
        self.assertIn("Unexpired lease verified; runtime unchanged", summary)
        self.assertIn("Lease expiry (UTC)", summary)
        self.assertNotIn("Observed maintenance", summary)
        self.clock.pause(8 * 3600)
        for operation in ("expire", "expire", "off"):
            with self.subTest(operation=operation):
                code, summary, _ = self.run_controller(operation, self.controller(http))
                self.assertEqual(0, code)
                self.assertIn(f"Operation: {operation}", summary)
                self.assertIn("OFF verified", summary)
                self.assertNotIn("Lease expiry", summary)
                self.assertNotIn("Observed maintenance", summary)

    def test_active_result_requires_time_remaining_after_ready_write_and_unlock(self):
        for operation, delay_at in (("expire", "unlock"), ("on", "ready write"), ("on", "unlock")):
            for delay in (4, 10, 3):
                with self.subTest(operation=operation, delay_at=delay_at, delay=delay):
                    self.clock = Clock()
                    self.output.seek(0)
                    self.output.truncate()
                    http = FakeHttp(True)
                    expiry = lc.stamp(NOW + timedelta(seconds=4))
                    http.state["expires_at"] = expiry
                    controller = self.controller(http)
                    request = http.request

                    def delayed_write(method, url, *, body=None, **kwargs):
                        if method == "POST" and urlsplit(url).netloc == "storage.googleapis.com":
                            if delay_at == "unlock" and body["lock"] is None:
                                self.clock.pause(delay)
                            elif delay_at == "ready write" and http.state["state"] == "activating" and body["state"] == "on":
                                self.clock.pause(delay)
                        return request(method, url, body=body, **kwargs)

                    with patch.object(http, "request", side_effect=delayed_write), \
                            patch.object(controller, "release", wraps=controller.release) as release:
                        code, summary, stderr = self.run_controller(operation, controller)
                    release.assert_called_once_with()
                    self.assertEqual(delay, self.clock.seconds)
                    self.assertEqual([], http.resource_writes())
                    self.assertEqual(1, http.lock_writes().count(None))
                    method, url, payload = http.calls[-1]
                    self.assertEqual(("POST", "storage.googleapis.com", None),
                                     (method, urlsplit(url).netloc, payload["lock"]))
                    self.assertIsNone(http.state["lock"])
                    self.assertEqual("on", http.state["state"])
                    self.assertEqual("ready", http.state["phase"])
                    self.assertEqual(expiry, http.state["expires_at"])
                    self.assertNotIn(SENTINEL, stderr + self.output.getvalue())
                    self.assertNotIn("OFF verified", summary)
                    if delay < 4:
                        self.assertEqual(0, code, stderr)
                        self.assertIn("Unexpired lease verified" if operation == "expire" else "ON verified", summary)
                    else:
                        self.assertEqual(1, code, f"{stderr}\n{summary}")
                        self.assertIn("failed phase=publish-result", stderr)
                        self.assertIn("Observed lease deadline passed", stderr)
                        self.assertIn("Failure phase: publish-result", summary)
                        self.assertIn(f"Last confirmed lease expiry (UTC): {expiry}", summary)
                        self.assertNotIn("Unexpired lease verified", summary)
                        self.assertNotIn("ON verified", summary)
                        self.assertNotIn("lease unexpired", self.output.getvalue())
                        self.assertNotIn("state=on", self.output.getvalue())

    def test_expiry_during_reconciliation_uses_off_under_the_same_lock(self):
        for scenario in ("preflight", "runtime verification", "exact deadline", "still valid"):
            with self.subTest(scenario=scenario):
                self.clock = Clock()
                http = FakeHttp(True)
                remaining = {"preflight": 4, "runtime verification": 4, "exact deadline": 10, "still valid": 11}[scenario]
                expiry = lc.stamp(NOW + timedelta(seconds=remaining))
                http.state["expires_at"] = expiry
                if scenario == "preflight":
                    http.busy = 2  # Two Cloud Run reconciliation polls at five seconds each.
                else:
                    http.pending_operations = 2
                controller = self.controller(http)
                with patch.object(controller, "release", wraps=controller.release) as release:
                    code, summary, stderr = self.run_controller("expire", controller)
                self.assertEqual(0, code, stderr)
                release.assert_called_once_with()
                self.assertEqual(1, sum(lock is None for lock in http.lock_writes()))
                self.assertTrue(all(lock == dict(OWNER, operation="expire") for lock in http.lock_writes()[:-1]))
                if scenario == "still valid":
                    self.assertIn("Unexpired lease verified", summary)
                    self.assertIn(expiry, summary)
                    self.assertEqual("on", http.state["state"])
                    self.assertEqual([], http.resource_writes())
                else:
                    self.assertIn("OFF verified", summary)
                    self.assertNotIn("Unexpired lease", summary)
                    self.assertEqual("off", http.state["state"])
                    self.assertEqual(["web", "core", "ai", lc.SQL],
                                     [urlsplit(url).path.rsplit("-", 1)[-1] if "run.googleapis.com" in url
                                      else urlsplit(url).path.rsplit("/", 1)[-1]
                                      for _, url, _ in http.resource_writes()])
                self.assertIsNone(http.state["lock"])

    def test_late_expiry_retains_migration_and_shutdown_failure_guards(self):
        for scenario in ("active migration", "partial shutdown", "failed verification"):
            with self.subTest(scenario=scenario):
                self.clock = Clock()
                http = FakeHttp(True)
                http.state["expires_at"] = lc.stamp(NOW + timedelta(seconds=4))
                http.pending_operations = 2
                if scenario == "active migration":
                    http.executions = [{"name": f"{lc.PARENT}/jobs/{lc.JOB}/executions/active", "runningCount": 1}]
                elif scenario == "partial shutdown":
                    http.failure = ("PATCH", "offertrack-stg-core")
                else:
                    http.state["expires_at"] = lc.stamp(NOW + timedelta(minutes=5))
                    http.services["web"]["terminalCondition"]["state"] = "CONDITION_FAILED"
                controller = self.controller(http)
                with patch.object(controller, "release", wraps=controller.release) as release:
                    code, summary, stderr = self.run_controller("expire", controller)
                self.assertEqual(1, code)
                release.assert_called_once_with()
                self.assertIsNone(http.state["lock"])
                self.assertNotIn("OFF verified", summary)
                self.assertNotIn("Unexpired lease", summary)
                self.assertEqual("ALWAYS", http.sql["settings"]["activationPolicy"])
                if scenario == "partial shutdown":
                    self.assertIn("Failure phase: disable-core", summary)
                    self.assertEqual("stopping", http.state["state"])
                    self.assertTrue(lc.Lifecycle.disabled(http.services["web"]))
                else:
                    self.assertEqual([], http.resource_writes())
                    self.assertEqual("on", http.state["state"])
                    self.assertIn("migration" if scenario == "active migration" else "failed", stderr)

    def test_scheduled_expiry_uses_renewal_observed_when_acquiring_lock(self):
        http = FakeHttp(True)
        http.state["expires_at"] = lc.stamp(NOW + timedelta(seconds=4))
        controller = self.controller(http)
        read_state = controller.store.read
        expiry = lc.stamp(NOW + timedelta(hours=8))

        def renewed_after_peek():
            saved = read_state()
            if http.generation == 1:
                http.state["expires_at"] = expiry
                http.generation += 1
                self.clock.pause(10)
            return saved

        with patch.object(controller.store, "read", side_effect=renewed_after_peek) as read, \
                patch.object(controller, "release", wraps=controller.release) as release:
            code, summary, stderr = self.run_controller("expire", controller)
        self.assertEqual(0, code, stderr)
        self.assertEqual(2, read.call_count)
        release.assert_called_once_with()
        self.assertEqual([dict(OWNER, operation="expire"), None], http.lock_writes())
        self.assertEqual([], http.resource_writes())
        self.assertEqual("on", http.state["state"])
        self.assertEqual(expiry, http.state["expires_at"])
        self.assertIn("Unexpired lease verified", summary)
        self.assertIn(expiry, summary)

    def test_unwritable_summary_preserves_primary_error_and_release_warning(self):
        controller = self.controller(FakeHttp())
        with patch.object(controller, "health", side_effect=KeyboardInterrupt(SENTINEL)), \
                patch.object(controller, "release", side_effect=RuntimeError(SENTINEL)) as release:
            code, summary, stderr = self.run_controller("on", controller, broken_summary=True)
        self.assertEqual(130, code)
        release.assert_called_once_with()
        self.assertEqual("", summary)
        self.assertIn("interrupted phase=health", stderr)
        self.assertIn(lc.LOCK_RELEASE_WARNING, stderr)
        self.assertIn("could not write job summary", stderr)
        self.assertNotIn(SENTINEL, stderr)

    def test_interrupted_health_reports_incomplete_operation_and_retained_lease(self):
        http = FakeHttp()
        controller = self.controller(http)
        with patch.object(controller, "health", side_effect=KeyboardInterrupt(SENTINEL)):
            code, summary, stderr = self.run_controller("on", controller)
        self.assertEqual(130, code)
        self.assertIn("Failure phase: health", summary)
        self.assertIn(f"Last confirmed lease expiry (UTC): {lc.stamp(NOW + timedelta(hours=8))}", summary)
        self.assertNotIn("ON verified", summary)
        self.assertIn("Observed maintenance: enabled", summary)
        self.assertNotIn(SENTINEL, stderr)
        self.assertEqual("activating", http.state["state"])

    def test_off_verification_failure_never_reports_off_and_summary_io_preserves_failure(self):
        http = FakeHttp(True)
        http.state = state()
        code, summary, _ = self.run_controller("expire", self.controller(http))
        self.assertEqual(1, code)
        self.assertIn("Failure phase:", summary)
        self.assertNotIn("OFF verified", summary)
        code, summary, stderr = self.run_controller("expire", self.controller(http), broken_summary=True)
        self.assertEqual(1, code)
        self.assertEqual("", summary)
        self.assertIn("could not write job summary", stderr)


class TransportTest(unittest.TestCase):
    def test_error_output_excludes_raw_api_body_and_cli_diagnostics(self):
        http = cloud.Http()
        http.opener = Mock()
        response = HTTPError("https://example.test", 403, SENTINEL, {}, io.BytesIO(SENTINEL.encode()))
        http.opener.open.side_effect = response
        with self.assertRaises(cloud.Failure) as error:
            http.request("GET", "https://example.test", token=SENTINEL)
        self.assertTrue(response.closed, "an unclosed HTTPError can log its reason during garbage collection")
        self.assertNotIn(SENTINEL, str(error.exception))
        with patch("cloud.subprocess.run", side_effect=cloud.subprocess.CalledProcessError(1, [SENTINEL], stderr=SENTINEL)), self.assertRaises(cloud.Failure) as error:
            cloud.access_token()
        self.assertNotIn(SENTINEL, str(error.exception))

    def test_cli_reports_exact_failed_phase_without_traceback_or_secret(self):
        http = FakeHttp()
        http.state["updated_at"] = lc.stamp(lc.utcnow())
        http.operation_error = True
        output = io.StringIO()
        with patch.dict(os.environ, {"GITHUB_REPOSITORY": lc.REPO, "GITHUB_REF": "refs/heads/main", "STAGING_BASE_DOMAIN": DOMAIN,
                                     "GITHUB_RUN_ID": "123", "GITHUB_RUN_ATTEMPT": "1", "GITHUB_STEP_SUMMARY": ""}), \
                patch("sys.argv", ["lifecycle.py", "on"]), patch("lifecycle.Http", return_value=http), \
                patch("lifecycle.access_token", return_value=SENTINEL), contextlib.redirect_stderr(output), contextlib.redirect_stdout(output):
            self.assertEqual(1, lc.main())
        self.assertIn("failed phase=sql-start", output.getvalue())
        self.assertNotIn("Traceback", output.getvalue())
        self.assertNotIn(SENTINEL, output.getvalue())
