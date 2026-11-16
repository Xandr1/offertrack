from __future__ import annotations

import base64
import contextlib
import copy
import io
import os
import sys
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import Mock, patch
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import cloud
import lifecycle as lc
from test_staging_contracts import read, resource_block

NOW = datetime(2026, 11, 16, 12, tzinfo=UTC)
OWNER = {"run_id": "123", "attempt": "1"}
SENTINEL = "protected-test-credential-do-not-log"
DOMAIN = "example.test"


class Clock:
    seconds = 0

    def monotonic(self):
        return self.seconds

    def pause(self, seconds):
        self.seconds += seconds

    def now(self):
        return NOW + timedelta(seconds=self.seconds)


def state(active=False):
    return {"version": 1, "project": lc.PROJECT, "region": lc.REGION,
            "state": "on" if active else "off", "phase": "ready", "lock": None,
            "activated_at": lc.stamp(NOW) if active else None,
            "expires_at": lc.stamp(NOW + timedelta(hours=8)) if active else None,
            "updated_at": lc.stamp(NOW)}


def service(name, active):
    env = {"APP_CORE_URL": f"https://api.staging.{DOMAIN}", "APP_WEB_URL": f"https://staging.{DOMAIN}",
           "CORS_ALLOWED_ORIGINS": f"https://staging.{DOMAIN}",
           "GOOGLE_REDIRECT_URI": f"https://api.staging.{DOMAIN}/login/oauth2/code/google",
           "AUTH_COOKIE_SAME_SITE": "Lax", "AUTH_COOKIE_DOMAIN": "", "AUTH_COOKIE_SECURE": "true",
           "JWT_ACCESS_TOKEN_TTL": "15m", "AUTH_SESSION_INACTIVITY_TTL": "7d", "AUTH_SESSION_ABSOLUTE_TTL": "30d",
           "AUTH_SESSION_MAX_ACTIVE": "10", "AI_SERVICE_AUTH_MODE": "google-id-token", "SPRING_FLYWAY_ENABLED": "false",
           "RATE_LIMIT_FAIL_OPEN": "false", "SPRING_PROFILES_ACTIVE": "staging"}
    entries = [{"name": key, "value": value} for key, value in env.items()]
    entries.append({"name": "DEPENDENCY_HEALTH_KEY", "valueSource": {"secretKeyRef": {
        "secret": "offertrack-stg-dependency-health-key", "version": "7"}}})
    component = {"ai": "ai-service", "core": "core-api", "web": "web"}[name]
    full_name = f"{lc.PARENT}/services/offertrack-stg-{name}"
    return {"name": full_name, "etag": "etag", "generation": "1", "observedGeneration": "1",
            "terminalCondition": {"state": "CONDITION_SUCCEEDED"},
            "template": {"serviceAccount": f"offertrack-stg-{name}@{lc.PROJECT}.iam.gserviceaccount.com",
                         "timeout": "30s" if name == "web" else "60s",
                         "scaling": {"maxInstanceCount": 2}, "vpcAccess": {"egress": "ALL_TRAFFIC" if name == "ai" else "PRIVATE_RANGES_ONLY"},
                         "containers": [{"image": f"{lc.REGION}-docker.pkg.dev/{lc.PROJECT}/offertrack/{component}@sha256:" + "a" * 64,
                                         "env": entries}]},
            "ingress": "INGRESS_TRAFFIC_ALL" if name == "ai" else "INGRESS_TRAFFIC_INTERNAL_LOAD_BALANCER",
            "defaultUriDisabled": name != "ai", "invokerIamDisabled": name != "ai",
            "scaling": {"scalingMode": "AUTOMATIC" if active else "MANUAL", "manualInstanceCount": 0,
                        "minInstanceCount": 0, "maxInstanceCount": 2},
            "traffic": [{"type": "TRAFFIC_TARGET_ALLOCATION_TYPE_LATEST", "percent": 100}],
            "trafficStatuses": [{"revision": full_name + f"/revisions/offertrack-stg-{name}-ready-1", "percent": 100}]}


class FakeHttp(cloud.Http):
    """GCP/GitHub HTTP boundary, with generation fencing and field-mask semantics."""
    def __init__(self, active=False):
        self.state, self.generation = state(active), 1
        self.services = {name: service(name, active) for name in lc.SERVICES}
        self.sql = {"name": lc.SQL, "project": lc.PROJECT, "region": lc.REGION, "databaseVersion": "POSTGRES_16",
                    "state": "RUNNABLE", "settings": {"activationPolicy": "ALWAYS" if active else "NEVER", "settingsVersion": "1"}}
        self.calls, self.executions = [], []
        self.failure = None
        self.operation_error = False
        self.pending_operations = 0
        self.active_owner = False
        self.conflict = False
        self.maintenance = True
        self.busy = 0
        self.stale_tags = False

    def request(self, method, url, *, token=None, body=None, headers=None, json_response=True):
        self.calls.append((method, url, copy.deepcopy(body)))
        if self.failure and method == self.failure[0] and self.failure[1] in url:
            raise cloud.ApiFailure(503)
        parts = urlsplit(url)
        query = parse_qs(parts.query)
        if parts.netloc == "storage.googleapis.com":
            if method == "GET":
                if self.state is None:
                    raise cloud.ApiFailure(404)
                if query.get("alt") == ["media"]:
                    assert query["generation"] == [str(self.generation)]
                    return copy.deepcopy(self.state)
                return {"generation": str(self.generation)}
            assert method == "POST"
            expected = 0 if self.state is None else self.generation
            if self.conflict or query["ifGenerationMatch"] != [str(expected)]:
                raise cloud.ApiFailure(412)
            self.state = copy.deepcopy(body)
            self.generation += 1
            return {"generation": str(self.generation)}
        if parts.netloc == "api.github.com":
            return {"id": int(self.state["lock"]["run_id"]), "run_attempt": int(self.state["lock"]["attempt"]),
                    "repository": {"full_name": lc.REPO}, "status": "in_progress" if self.active_owner else "completed"}
        if parts.netloc == "cloudresourcemanager.googleapis.com":
            return {"projectId": lc.PROJECT, "projectNumber": lc.NUMBER, "lifecycleState": "ACTIVE"}
        if parts.netloc == "sqladmin.googleapis.com":
            if "/operations/" in parts.path:
                return {"status": "DONE", **({"error": {"errors": [{"message": SENTINEL}]}} if self.operation_error else {})}
            if parts.path.endswith("/operations"):
                pending = self.pending_operations > 0
                self.pending_operations -= 1
                return {"items": [{"status": "RUNNING" if pending else "DONE"}]}
            if method == "PATCH":
                assert set(body) == {"settings"}
                assert set(body["settings"]) == {"activationPolicy", "settingsVersion"}
                if not self.operation_error:
                    self.sql["settings"].update(body["settings"])
                return {"name": "sql-operation-1"}
            return copy.deepcopy(self.sql)
        if parts.netloc == "run.googleapis.com":
            if parts.path.endswith("/executions"):
                return {"executions": copy.deepcopy(self.executions)}
            if "/jobs/" in parts.path:
                return {"name": f"{lc.PARENT}/jobs/{lc.JOB}"}
            name = parts.path.split("/services/offertrack-stg-")[1].split("/")[0]
            value = self.services[name]
            if "/revisions/" in parts.path:
                return {"containers": copy.deepcopy(value["template"]["containers"]), "timeout": value["template"]["timeout"]}
            if method == "PATCH":
                assert body["etag"] == value["etag"]
                assert set(body) <= {"name", "etag", "scaling", "traffic"}
                assert query["updateMask"][0].split(",")[:2] == ["scaling.scalingMode", "scaling.manualInstanceCount"]
                value["scaling"].update(body["scaling"])
                if "traffic" in body:
                    value["traffic"] = copy.deepcopy(body["traffic"])
                    if not self.stale_tags:
                        value["trafficStatuses"] = [item for item in value["trafficStatuses"] if not item.get("tag")]
                return {"name": f"{lc.PARENT}/operations/run-operation-1"}
            if self.busy > 0:
                self.busy -= 1
                return dict(copy.deepcopy(value), reconciling=True)
            return copy.deepcopy(value)
        if parts.netloc == "secretmanager.googleapis.com":
            return {"payload": {"data": base64.b64encode(SENTINEL.encode()).decode()}}
        if parts.netloc == "compute.googleapis.com":
            return {"name": "offertrack-stg-browser", "pathMatchers": [
                {"name": name, "routeRules": [{"priority": 1000, "routeAction": {"faultInjectionPolicy": {
                    "abort": {"httpStatus": 503, "percentage": 100}}}}] if self.maintenance else []}
                for name in ("core", "web")]}
        if parts.path == "/actuator/health/dependencies":
            assert headers == {"X-Dependency-Health-Key": SENTINEL}
        return {"status": "ok" if parts.path == "/health" else "UP"}

    def resource_writes(self):
        return [(m, u, b) for m, u, b in self.calls if m == "PATCH"]


class LifecycleTest(unittest.TestCase):
    def setUp(self):
        self.env = patch.dict(os.environ, {"GITHUB_TOKEN": SENTINEL, "AI_ID_TOKEN": SENTINEL})
        self.env.start()
        self.addCleanup(self.env.stop)
        self.output = io.StringIO()
        self.capture = contextlib.redirect_stdout(self.output)
        self.capture.__enter__()
        self.addCleanup(self.capture.__exit__, None, None, None)
        self.clock = Clock()

    def controller(self, http, owner=OWNER):
        return lc.Lifecycle(http, SENTINEL, DOMAIN, owner, now=self.clock.now,
                            monotonic=self.clock.monotonic, pause=self.clock.pause)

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

    def test_missing_malformed_inconsistent_and_overlong_leases_fail_closed(self):
        for invalid in (None, {}, dict(state(True), expires_at="nonsense"),
                        dict(state(True), expires_at=None), dict(state(True), expires_at=lc.stamp(NOW + timedelta(hours=21))),
                        dict(state(False), expires_at=lc.stamp(NOW))):
            with self.subTest(invalid=invalid):
                http = FakeHttp()
                http.state = invalid
                with self.assertRaises(lc.Failure):
                    self.controller(http).execute("expire")
                self.assertEqual([], http.resource_writes())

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

    def test_active_lock_and_conflicting_generation_prevent_cloud_writes(self):
        for conflict in (False, True):
            http = FakeHttp(True)
            if conflict:
                http.conflict = True
            else:
                http.state["lock"] = {"run_id": "99", "attempt": "2", "operation": "deploy"}
                http.active_owner = True
            with self.assertRaises(lc.Failure):
                self.controller(http).execute("off")
            self.assertEqual([], http.resource_writes())

    def test_interrupted_attempt_recovers_only_after_terminal_owner_confirmation(self):
        http = FakeHttp(True)
        http.state.update(state="stopping", phase="disable-core", lock={"run_id": "99", "attempt": "2", "operation": "off"})
        http.services["web"]["scaling"]["scalingMode"] = "MANUAL"
        self.controller(http).execute("expire")
        self.assertEqual("off", http.state["state"])
        self.assertIsNone(http.state["lock"])
        self.assertTrue(any("/runs/99/attempts/2" in url for _, url, _ in http.calls))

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
        self.controller(http).execute("on", hours=8)
        self.assertEqual(lc.stamp(NOW + timedelta(hours=8)), http.state["expires_at"])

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
            value["trafficStatuses"].extend([{"tag": "candidate", "revision": f"offertrack-stg-{name}-candidate"},
                                             {"tag": "unexpected", "revision": f"offertrack-stg-{name}-unexpected"}])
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

    def test_future_activation_or_update_metadata_is_inconsistent(self):
        for key in ("activated_at", "updated_at"):
            http = FakeHttp(True)
            http.state[key] = lc.stamp(NOW + timedelta(hours=1))
            with self.assertRaisesRegex(lc.Failure, "future"):
                self.controller(http).execute("expire")
            self.assertEqual([], http.resource_writes())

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
                self.controller(http).execute("off")
            self.assertEqual([], http.resource_writes())


class TransportTest(unittest.TestCase):
    def test_error_output_excludes_raw_api_body_and_cli_diagnostics(self):
        http = cloud.Http()
        http.opener = Mock()
        http.opener.open.side_effect = HTTPError("https://example.test", 403, SENTINEL, {}, io.BytesIO(SENTINEL.encode()))
        with self.assertRaises(cloud.Failure) as error:
            http.request("GET", "https://example.test", token=SENTINEL)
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
                                     "GITHUB_RUN_ID": "123", "GITHUB_RUN_ATTEMPT": "1"}), \
                patch("sys.argv", ["lifecycle.py", "on"]), patch("lifecycle.Http", return_value=http), \
                patch("lifecycle.access_token", return_value=SENTINEL), contextlib.redirect_stderr(output), contextlib.redirect_stdout(output):
            self.assertEqual(1, lc.main())
        self.assertIn("failed phase=sql-start", output.getvalue())
        self.assertNotIn("Traceback", output.getvalue())
        self.assertNotIn(SENTINEL, output.getvalue())


class LifecycleContractTest(unittest.TestCase):
    def test_terraform_ignores_only_temporary_activation_beside_existing_image_and_traffic(self):
        sql = read("infra/terraform/staging/cloud-sql.tf")
        self.assertIn('activation_policy           = "NEVER"', sql)
        self.assertIn("ignore_changes = [settings[0].disk_size, settings[0].activation_policy]", sql)
        run = read("infra/terraform/staging/cloud-run.tf")
        for name in lc.SERVICES:
            block = resource_block(run, "google_cloud_run_v2_service", name)
            self.assertIn('scaling_mode          = "MANUAL"', block)
            self.assertIn("manual_instance_count = 0", block)
            self.assertIn("ignore_changes = [scaling[0].scaling_mode, scaling[0].manual_instance_count, template[0].containers[0].image, traffic]", block)
            self.assertNotIn("ignore_changes = all", block)
            self.assertIn("deletion_protection", block)

    def test_minimal_iam_and_dedicated_private_state_bucket(self):
        terraform = read("infra/terraform/staging/lifecycle.tf")
        bucket = resource_block(terraform, "google_storage_bucket", "lifecycle")
        self.assertIn('"offertrack-staging-lifecycle-${var.project_number}"', bucket)
        self.assertIn('public_access_prevention    = "enforced"', bucket)
        self.assertIn("uniform_bucket_level_access = true", bucket)
        self.assertIn("prevent_destroy = true", bucket)
        self.assertIn("force_destroy               = false", bucket)
        for forbidden in ('"roles/run.admin"', '"roles/cloudsql.admin"', '"roles/editor"', '"roles/owner"', '"run.jobs.run"', '"run.services.delete"'):
            self.assertNotIn(forbidden, terraform)
        for required in ("cloudsql.instances.get", "cloudsql.instances.update", "run.services.get", "run.services.update",
                         "run.executions.list", "storage.objects.get", "ifGenerationMatch"):
            self.assertIn(required, terraform + read("scripts/staging/lifecycle.py"))
        self.assertIn("/objects/lifecycle.json'", terraform)
        self.assertIn('assertion.workflow_ref == "Xandr1/offertrack/.github/workflows/staging-lifecycle.yml@refs/heads/main"', terraform)
        self.assertIn('assertion.sub == "repo:Xandr1/offertrack:environment:staging"', terraform)

    def test_workflow_coordination_and_release_gate_precedes_cloud_authentication(self):
        deploy = read(".github/workflows/deploy-staging.yml")
        workflow = read(".github/workflows/staging-lifecycle.yml")
        for text in (workflow, deploy):
            self.assertIn("group: staging-operations\n  cancel-in-progress: false", text)
            self.assertIn("environment: staging", text)
            self.assertIn("id-token: write", text)
            self.assertNotIn("credentials_json:", text)
        self.assertLess(deploy.index("verify_workflow_run.py"), deploy.index("Authenticate to Google Cloud"))
        self.assertLess(deploy.index("lifecycle.py deploy-acquire"), deploy.index("Prepare immutable deployment images"))
        self.assertLess(deploy.index("lifecycle.py deploy-check"), deploy.index('gcloud run jobs update "$MIGRATION_JOB"'))
        self.assertIn("always() && steps.lifecycle_lock.outcome == 'success'", deploy)
        self.assertIn("lifecycle.py deploy-release", deploy)
        self.assertIn('cron: "13,43 * * * *"', workflow)
        osv = read(".github/workflows/osv-scan.yml")
        trigger = osv[osv.index("on:"):osv.index("permissions:")]
        self.assertIn("push:\n    branches:\n      - main", trigger)
        self.assertNotIn("paths:", trigger[trigger.index("push:"):trigger.index("workflow_dispatch:")])


if __name__ == "__main__":
    unittest.main(verbosity=2)
