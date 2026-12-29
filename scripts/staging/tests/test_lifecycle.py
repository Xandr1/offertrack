from __future__ import annotations

import ast
import base64
import contextlib
import copy
import io
import os
import re
import shutil
import subprocess
import sys
import tempfile
import textwrap
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import Mock, patch
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import cloud
import lifecycle as lc
from lifecycle_state import validate_state
from maintenance import DEPLOYMENT_GATE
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


def browser_map():
    backend = f"https://www.googleapis.com/compute/v1/projects/{lc.PROJECT}/global/backendServices/offertrack-stg-"
    matchers = []
    for name, paths in (("web", ["/login"]), ("core", ["/actuator/health" + suffix for suffix in
                                                       ("", "/liveness", "/readiness", "/dependencies")])):
        rules = []
        for priority, track in ((10, "candidate"), (20, "stable")):
            headers = [{"headerName": ":method", "exactMatch": "GET"}]
            if priority == 10:
                headers.append({"headerName": "X-OfferTrack-Route", "exactMatch": "candidate"})
            rules.append({"priority": priority, "service": backend + name + "-" + track,
                          "matchRules": [{"fullPathMatch": path, "headerMatches": headers} for path in paths]})
        matchers.append({"name": name, "defaultService": backend + name + "-stable", "routeRules": rules})
    return {"name": "offertrack-stg-browser", "fingerprint": "1", "headerAction": {"requestHeadersToRemove": ["Forwarded"]},
            "hostRules": [{"pathMatcher": "core", "hosts": [f"api.staging.{DOMAIN}"]},
                          {"pathMatcher": "web", "hosts": [f"staging.{DOMAIN}"]}], "pathMatchers": matchers}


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
    for key, value in {
        "DATABASE_URL": "jdbc:postgresql://db.test/offertrack?sslmode=require", "DB_USER": "offertrack_app",
        "MAIL_FROM": "test@example.test", "SMTP_HOST": "smtp.example.test", "SMTP_PORT": "587",
        "SMTP_USERNAME": "test", "SPRING_DATASOURCE_HIKARI_CONNECTION_TIMEOUT": "5000",
        "SPRING_DATASOURCE_HIKARI_MINIMUM_IDLE": "0",
    }.items():
        entries.append({"name": key, "value": value})
    for key, secret in {"DB_PASSWORD": "db-app-password", "RATE_LIMIT_KEY_SECRET": "rate-limit-key-secret",
                        "SMTP_PASSWORD": "smtp-password"}.items():
        entries.append({"name": key, "valueSource": {"secretKeyRef": {
            "secret": "offertrack-stg-" + secret, "version": "7"}}})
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
            "scaling": {"scalingMode": "AUTOMATIC", **({} if active else {"scalingMode": "MANUAL", "manualInstanceCount": 0}),
                        "minInstanceCount": 0, "maxInstanceCount": 2},
            "latestCreatedRevision": full_name + f"/revisions/offertrack-stg-{name}-ready-1",
            "latestReadyRevision": full_name + f"/revisions/offertrack-stg-{name}-ready-1",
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
        self.mail_executions = []
        self.schedule = {"name": lc.SCHEDULE_NAME, "state": "PAUSED", "schedule": "* * * * *",
                         "timeZone": "Etc/UTC", "attemptDeadline": "30s",
                         "retryConfig": {"retryCount": 0, "maxRetryDuration": "0s"},
                         "httpTarget": {"uri": lc.MAIL_URL + ":run", "httpMethod": "POST", "body": "e30=",
                                        "oauthToken": {"serviceAccountEmail": lc.MAIL_INVOKER,
                                                       "scope": "https://www.googleapis.com/auth/cloud-platform"}}}
        core = self.services["core"]["template"]["containers"][0]
        shared = {"APP_WEB_URL", "DATABASE_URL", "DB_USER", "MAIL_FROM", "SMTP_HOST", "SMTP_PORT",
                  "SMTP_USERNAME", "SPRING_FLYWAY_ENABLED", "SPRING_PROFILES_ACTIVE",
                  "RATE_LIMIT_FAIL_OPEN", "SPRING_DATASOURCE_HIKARI_CONNECTION_TIMEOUT",
                  "SPRING_DATASOURCE_HIKARI_MINIMUM_IDLE", "RATE_LIMIT_KEY_SECRET", "DB_PASSWORD", "SMTP_PASSWORD"}
        env = [copy.deepcopy(entry) for entry in core["env"] if entry["name"] in shared]
        env.extend({"name": key, "value": value} for key, value in {
            "OFFERTRACK_RUN_MODE": "auth-mail", "SPRING_DATASOURCE_HIKARI_MAXIMUM_POOL_SIZE": "2",
            "MAIL_SMTP_STARTTLS_ENABLE": "true", "MAIL_SMTP_STARTTLS_REQUIRED": "true",
            "MAIL_SMTP_CHECK_SERVER_IDENTITY": "true",
        }.items())
        self.mail_job = {"name": lc.SCHEDULE_NAME, "uid": "aaaaaaaa-aaaa-4aaa-aaaa-aaaaaaaaaaaa",
                         "generation": "1", "observedGeneration": "1",
                         "terminalCondition": {"state": "CONDITION_SUCCEEDED"},
                         "template": {"taskCount": 1, "parallelism": 1, "template": {
                             "serviceAccount": f"offertrack-stg-auth-mail@{lc.PROJECT}.iam.gserviceaccount.com",
                             "timeout": "110s", "vpcAccess": {"egress": "PRIVATE_RANGES_ONLY"},
                             "containers": [{"image": core["image"], "env": env}]}}}
        self.migration_job = {"name": f"{lc.PARENT}/jobs/{lc.JOB}",
                              "generation": "1", "observedGeneration": "1",
                              "terminalCondition": {"state": "CONDITION_SUCCEEDED"},
                              "template": {"template": {"containers": [{"image": core["image"]}]}},
                              "latestCreatedExecution": {"completionStatus": "EXECUTION_SUCCEEDED",
                                                         "name": f"{lc.PARENT}/jobs/{lc.JOB}/executions/latest",
                                                         "completionTime": lc.stamp(NOW)}}
        self.failure = None
        self.operation_error = False
        self.pending_operations = 0
        self.active_owner = False
        self.conflict = False
        self.edge = browser_map()
        self.maintenance = True
        self.edge_operations = {}
        self.edge_updates = {}
        self.defer_edge = False
        self.busy = 0
        self.stale_tags = False
        self.return_cleared_count = False
        self.run_patch_pending = False
        self.run_patch_failed = False
        self.operations = {}
        self.sql_polls = 0

    @property
    def maintenance(self):
        return any(r["priority"] in (1000, 1001) for r in self.edge["pathMatchers"][0]["routeRules"])

    @maintenance.setter
    def maintenance(self, enabled):
        self.edge = browser_map()
        if enabled:
            for matcher in self.edge["pathMatchers"]:
                matcher["routeRules"].append({
                    "priority": 1000, "service": self.edge["pathMatchers"][1]["defaultService"],
                    "matchRules": [{"prefixMatch": "/"}],
                    "routeAction": {"faultInjectionPolicy": {"abort": {"httpStatus": 503, "percentage": 100}}}})

    def finish_edge(self, name, *, failed=False):
        body = self.edge_updates.pop(name)
        operation = self.edge_operations[name]
        operation["status"] = "DONE"
        if failed:
            operation["error"] = {"message": SENTINEL}
        else:
            self.edge.update(pathMatchers=body["pathMatchers"], fingerprint=str(int(body["fingerprint"]) + 1))

    def request(self, method, url, *, token=None, body=None, headers=None, json_response=True):
        self.calls.append((method, url, copy.deepcopy(body)))
        if self.failure and method == self.failure[0] and self.failure[1] in url:
            raise cloud.ApiFailure(self.failure[2] if len(self.failure) == 3 else 503)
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
                if self.sql_polls:
                    self.sql_polls -= 1
                    return {"status": "RUNNING"}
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
            if "/operations/" in parts.path:
                assert method == "GET"
                return copy.deepcopy(self.operations[parts.path.removeprefix("/v2/")])
            if parts.path.endswith("/executions"):
                if lc.MAIL_JOB not in parts.path:
                    return {"executions": copy.deepcopy(self.executions)}
                start = int(query.get("pageToken", ["0"])[0])
                end = start + int(query.get("pageSize", ["100"])[0])
                return {"executions": copy.deepcopy(self.mail_executions[start:end]),
                        **({"nextPageToken": str(end)} if end < len(self.mail_executions) else {})}
            if "/jobs/" in parts.path:
                return copy.deepcopy(self.mail_job if lc.MAIL_JOB in parts.path else self.migration_job)
            name = parts.path.split("/services/offertrack-stg-")[1].split("/")[0]
            value = self.services[name]
            if "/revisions/" in parts.path:
                return {"name": parts.path.removeprefix("/v2/"),
                        "conditions": [{"type": "Ready", "state": "CONDITION_SUCCEEDED"}],
                        "containers": copy.deepcopy(value["template"]["containers"]),
                        "timeout": value["template"]["timeout"],
                        "vpcAccess": copy.deepcopy(value["template"]["vpcAccess"])}
            if method == "PATCH":
                expected_keys = {"name", "etag", "scaling"} | ({"traffic"} if "traffic" in body else set())
                expected_mask = "scaling.scalingMode,scaling.manualInstanceCount" + (",traffic" if "traffic" in body else "")
                if (set(body) != expected_keys or body.get("name") != value["name"]
                        or query != {"updateMask": [expected_mask]}):
                    raise cloud.ApiFailure(400)
                if body.get("etag") != value["etag"]:
                    raise cloud.ApiFailure(412)
                scaling = body["scaling"]
                if (set(scaling) != {"scalingMode", "manualInstanceCount"}
                        or not ((scaling["scalingMode"] == "AUTOMATIC" and scaling["manualInstanceCount"] is None)
                                or (scaling["scalingMode"] == "MANUAL" and type(scaling["manualInstanceCount"]) is int
                                    and scaling["manualInstanceCount"] == 0))):
                    raise cloud.ApiFailure(400)
                operation = f"{lc.PARENT}/operations/run-operation-{len(self.operations) + 1}"
                self.operations[operation] = {"name": operation, "done": True}
                if self.run_patch_failed:
                    self.operations[operation]["error"] = {"code": 9, "message": SENTINEL}
                value["generation"] = value["observedGeneration"] = str(int(value["generation"]) + 1)
                value["scaling"].update(body["scaling"])
                if scaling["scalingMode"] == "AUTOMATIC" and not self.return_cleared_count:
                    value["scaling"].pop("manualInstanceCount", None)
                if self.run_patch_pending:
                    value["reconciling"] = True
                if "traffic" in body:
                    value["traffic"] = copy.deepcopy(body["traffic"])
                    if not self.stale_tags:
                        value["trafficStatuses"] = [dict(revision=item["revision"], percent=item["percent"])
                                                    for item in value["trafficStatuses"] if item.get("percent", 0)]
                return {"name": operation}
            if self.busy > 0:
                self.busy -= 1
                return dict(copy.deepcopy(value), reconciling=True)
            return copy.deepcopy(value)
        if parts.netloc == "cloudscheduler.googleapis.com":
            if method == "POST":
                assert body is None and parts.path.endswith((":pause", ":resume"))
                self.schedule["state"] = "PAUSED" if parts.path.endswith(":pause") else "ENABLED"
            return copy.deepcopy(self.schedule)
        if parts.netloc == "secretmanager.googleapis.com":
            return {"payload": {"data": base64.b64encode(SENTINEL.encode()).decode()}}
        if parts.netloc == "compute.googleapis.com":
            target = f"/compute/v1/projects/{lc.PROJECT}/global/urlMaps/offertrack-stg-browser"
            if parts.path.endswith("/global/operations"):
                assert self.state["lock"]["operation"] == "terraform"
                assert query["filter"] == [f'clientOperationId = "{self.state["edge_write"]["request_id"]}"']
                return {"items": [copy.deepcopy(op) for op in self.edge_operations.values()
                                  if op["clientOperationId"] == self.state["edge_write"]["request_id"]]}
            if "/global/operations/" in parts.path:
                return copy.deepcopy(self.edge_operations[parts.path.split("/")[-1]])
            assert parts.path == target
            if method == "PATCH":
                assert set(body) == {"fingerprint", "pathMatchers"} and self.state["lock"]["operation"] in ("deploy", "terraform")
                if body["fingerprint"] != self.edge["fingerprint"]:
                    raise cloud.ApiFailure(412)
                name = f"edge-change-{len(self.edge_operations) + 1}"
                operation = {"name": name, "targetLink": "https://www.googleapis.com" + target,
                             "clientOperationId": query.get("requestId", [None])[0], "status": "RUNNING"}
                self.edge_operations[name] = operation
                self.edge_updates[name] = copy.deepcopy(body)
                if not self.defer_edge:
                    self.finish_edge(name)
                return copy.deepcopy(operation)
            return copy.deepcopy(self.edge)
        if parts.path in {"/register", "/auth/csrf"}:
            assert token is None and not json_response
            if self.maintenance:
                raise cloud.ApiFailure(503)
            return 200
        if parts.path == "/actuator/health/dependencies":
            assert headers == {"X-Dependency-Health-Key": SENTINEL}
        return {"status": "ok" if parts.path == "/health" else "UP"}

    def resource_writes(self):
        return [(m, u, b) for m, u, b in self.calls if m == "PATCH"]

    def lock_writes(self):
        return [body["lock"] for method, url, body in self.calls
                if method == "POST" and urlsplit(url).netloc == "storage.googleapis.com"]

    def release_marker(self):
        return {"core": self.services["core"]["latestReadyRevision"].rsplit("/", 1)[-1],
                "job_generation": self.mail_job["generation"], "job_uid": self.mail_job["uid"]}

    def release_expected(self):
        core = self.services["core"]
        return {"CORE_REVISION": core["latestReadyRevision"].rsplit("/", 1)[-1],
                "CORE_IMAGE": core["template"]["containers"][0]["image"]}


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

    def prepare_deploy(self, http):
        result, _, error = self.run_controller("deploy-acquire", self.controller(http))
        self.assertEqual(0, result, error)
        controller = self.controller(http)
        controller.resume("deploy")
        return controller

    def test_deploy_closes_only_for_rollout_and_reopens_only_after_verified_mail(self):
        for manual in (False, True):
            with self.subTest(manual=manual):
                http = FakeHttp(True)
                http.maintenance = manual
                before = copy.deepcopy(http.edge)
                deployment = self.prepare_deploy(http)
                self.assertEqual(before, http.edge)
                deployment.deploy_maintenance()
                self.assertTrue(http.maintenance)
                deployment.deploy_check()
                self.assertTrue(http.maintenance)
                result = deployment.deploy_complete(http.release_expected())
                self.assertEqual(manual, http.maintenance)
                self.assertIn("manual" if manual else "verified normal", result)
                self.assertEqual(before, dict(http.edge, fingerprint=before["fingerprint"]))
                self.assertNotIn("edge_write", http.state)
                self.assertEqual("ENABLED", http.schedule["state"])
                self.assertEqual(http.release_marker(), http.state["mail_release"])
                if manual:
                    self.assertFalse(http.resource_writes())
                else:
                    first, last = http.resource_writes()
                    self.assertEqual(["1", "2"], [item[2]["fingerprint"] for item in (first, last)])
                    resume = http.calls.index(("POST", lc.SCHEDULE_URL + ":resume", None))
                    self.assertLess(resume, http.calls.index(last))
                    self.assertIn(("GET", lc.SCHEDULE_URL, None), http.calls[resume + 1:http.calls.index(last)])
                deployment.release()

    def test_redeploy_recovers_interrupted_closure_but_cleanup_never_reopens(self):
        for failure in ("prepare", "interrupted poll", "migration", "resume"):
            with self.subTest(failure=failure):
                http = FakeHttp(True)
                http.maintenance = False
                deployment = self.prepare_deploy(http)
                if failure == "interrupted poll":
                    original = http.request

                    def interrupt(method, url, **kwargs):
                        response = original(method, url, **kwargs)
                        if "/operations/edge-change-" in url:
                            raise KeyboardInterrupt
                        return response

                    with patch.object(http, "request", side_effect=interrupt), self.assertRaises(KeyboardInterrupt):
                        deployment.deploy_maintenance()
                    # A killed attempt did not run cleanup. Only a terminal owner is reclaimable.
                    http.state["lock"]["attempt"] = "2"
                else:
                    if failure != "prepare":
                        deployment.deploy_maintenance()
                        deployment.deploy_check()
                    if failure == "resume":
                        http.failure = ("POST", ":resume", 403)
                        with self.assertRaises(lc.Failure):
                            deployment.deploy_complete(http.release_expected())
                        http.failure = None
                    self.assertEqual(0, self.run_controller("deploy-release", self.controller(http))[0])
                    self.assertIsNone(http.state["lock"])
                self.assertEqual(failure != "prepare", http.maintenance)
                retry = self.prepare_deploy(http)
                retry.deploy_maintenance()
                retry.deploy_check()
                retry.deploy_complete(http.release_expected())
                self.assertFalse(http.maintenance)
                self.assertEqual(2, len(http.resource_writes()))

    def pending_reopen(self, fault="timeout"):
        http = FakeHttp(True)
        http.maintenance = False
        deployment = self.prepare_deploy(http)
        deployment.deploy_maintenance()
        deployment.deploy_check()
        http.defer_edge = True
        original = http.request

        def delayed(method, url, **kwargs):
            result = original(method, url, **kwargs)
            if fault == "lost" and method == "PATCH":
                raise cloud.ApiFailure(503)
            if "/operations/edge-change-2" in url:
                if fault == "503":
                    raise cloud.ApiFailure(503)
                if fault == "cancel":
                    raise KeyboardInterrupt
            return result

        with patch.object(http, "request", side_effect=delayed), self.assertRaises(
                KeyboardInterrupt if fault == "cancel" else lc.Failure):
            deployment.deploy_complete(http.release_expected())
        self.assertTrue(http.maintenance)
        self.assertEqual(2, len(http.resource_writes()))
        self.assertEqual("RUNNING", http.edge_operations["edge-change-2"]["status"])
        self.assertEqual(http.release_marker(), http.state["mail_release"])
        self.assertEqual("ENABLED", http.schedule["state"])
        return http, deployment

    def test_delayed_reopen_must_finish_before_new_deployment_can_trust_closed_hosts(self):
        for fault in ("timeout", "503", "cancel"):
            with self.subTest(fault=fault):
                self.clock = Clock()
                http, deployment = self.pending_reopen(fault)
                deployment.cleanup_lock(operation_failed=True)
                pending = http.state.get("edge_write")
                self.assertIsNotNone(pending)
                self.assertEqual("reopen", pending["intent"])
                self.assertEqual("edge-change-2", pending["operation"])
                self.assertLessEqual(self.clock.seconds, 300)
                code, _, _ = self.run_controller("deploy-acquire", self.controller(http))
                self.assertEqual(1, code)
                self.assertEqual(pending, http.state["edge_write"])
                self.assertIsNone(http.state["lock"])
                self.assertEqual(2, len(http.resource_writes()))

                # The old gates really do disappear after both failed attempts.
                http.finish_edge("edge-change-2")
                self.assertFalse(http.maintenance)
                http.defer_edge = False
                retry = self.prepare_deploy(http)
                self.assertTrue(http.maintenance)
                self.assertIsNone(http.state.get("edge_write"))
                self.assertEqual(http.release_marker(), http.state["mail_release"])
                retry.deploy_maintenance()
                retry.deploy_check()
                retry.deploy_complete(http.release_expected())
                self.assertFalse(http.maintenance)
                self.assertEqual(4, len(http.resource_writes()))

    def test_pending_close_survives_abandoned_owner_and_fences_old_attempt(self):
        http = FakeHttp(True)
        http.maintenance = False
        http.defer_edge = True
        old = self.prepare_deploy(http)
        with self.assertRaises(lc.Failure):
            old.deploy_maintenance()
        self.assertFalse(http.maintenance)
        write = http.state.get("edge_write")
        self.assertIsNotNone(write)
        self.assertEqual("close", write["intent"])
        http.state["lock"]["attempt"] = "2"
        http.active_owner = True
        self.assertEqual(1, self.run_controller("deploy-acquire", self.controller(http))[0])
        http.active_owner = False
        self.assertEqual(1, self.run_controller("deploy-acquire", self.controller(http))[0])
        with self.assertRaises(lc.Failure):
            old.release()
        self.assertEqual(write, http.state["edge_write"])
        self.assertEqual(1, len(http.resource_writes()))
        http.finish_edge("edge-change-1")
        retry = self.prepare_deploy(http)
        retry.deploy_maintenance()
        self.assertEqual(1, len(http.resource_writes()))
        self.assertIsNone(http.state.get("edge_write"))

    def test_edge_intent_precedes_each_patch_and_bad_operation_proof_blocks_routing(self):
        for fault in ("name", "targetLink", "clientOperationId", "status"):
            with self.subTest(fault=fault):
                http, deployment = self.pending_reopen("503")
                deployment.release()
                http.finish_edge("edge-change-2")
                original = http.edge_operations["edge-change-2"]
                for index, (_, url, _) in enumerate(http.resource_writes(), 1):
                    request_id, = parse_qs(urlsplit(url).query)["requestId"]
                    self.assertRegex(request_id, r"^[0-9a-f-]{36}$")
                    patch_index = next(i for i, call in enumerate(http.calls) if call[1] == url)
                    updates = [b for m, u, b in http.calls[:patch_index]
                               if m == "POST" and "storage.googleapis.com" in u]
                    self.assertEqual({"intent": "close" if index == 1 else "reopen", "request_id": request_id,
                                      "operation": None}, updates[-1]["edge_write"])
                self.assertNotEqual(original["clientOperationId"], http.edge_operations["edge-change-1"]["clientOperationId"])
                with patch.dict(original, {fault: SENTINEL}):
                    code, _, error = self.run_controller("deploy-acquire", self.controller(http))
                self.assertEqual(1, code)
                self.assertNotIn(SENTINEL, error)
                self.assertEqual("edge-change-2", http.state["edge_write"]["operation"])
                self.assertEqual(2, len(http.resource_writes()))

    def test_uncertain_reopen_survives_off_and_expiry_and_blocks_on(self):
        for action in ("off", "expire"):
            with self.subTest(action=action):
                self.clock = Clock()
                http, deployment = self.pending_reopen("lost")
                deployment.release()
                write = http.state.get("edge_write")
                self.assertIsNotNone(write)
                self.assertIsNone(write["operation"])
                self.assertEqual(1, self.run_controller("deploy-acquire", self.controller(http))[0])
                with self.assertRaises(lc.Failure):
                    self.controller(http).execute("expire")
                if action == "expire":
                    self.clock.pause(8 * 3600)
                self.assertEqual("off", self.controller(http).execute(action))
                http.finish_edge("edge-change-2")
                self.assertEqual("NEVER", http.sql["settings"]["activationPolicy"])
                self.assertEqual("PAUSED", http.schedule["state"])
                http.calls.clear()
                with self.assertRaises(lc.Failure):
                    self.controller(http).execute("on")
                self.assertFalse(http.resource_writes())
                self.assertEqual(write, http.state["edge_write"])
                self.assertEqual(http.release_marker(), http.state["mail_release"])
                http.defer_edge = False
                infra = self.controller(http, {"identity": lc.INFRA, "id": "c" * 32})
                infra.acquire("terraform")
                infra.recover_edge()
                infra.release()
                self.assertTrue(http.maintenance)
                self.assertIsNone(http.state.get("edge_write"))
                self.assertEqual("PAUSED", http.schedule["state"])
                self.assertEqual("NEVER", http.sql["settings"]["activationPolicy"])
                self.assertEqual("on", self.controller(http).execute("on"))
                self.assertTrue(http.maintenance)
                self.assertEqual("ENABLED", http.schedule["state"])

    def test_failed_compensating_close_is_itself_reconciled_without_another_reopen(self):
        http, deployment = self.pending_reopen("503")
        http.finish_edge("edge-change-2")
        with self.assertRaises(lc.Failure):
            deployment.recover_edge()
        deployment.release()
        self.assertFalse(http.maintenance)
        write = http.state["edge_write"]
        self.assertEqual("close", write["intent"])
        self.assertEqual("edge-change-3", write["operation"])
        http.finish_edge("edge-change-3")
        for path in ("/register", "/auth/csrf"):
            http.failure = ("GET", path, 502)
            self.assertEqual(1, self.run_controller("deploy-acquire", self.controller(http))[0])
            self.assertEqual(write, http.state["edge_write"])
        http.failure = None
        self.prepare_deploy(http)
        self.assertIsNone(http.state.get("edge_write"))
        self.assertEqual(3, len(http.resource_writes()))

    def test_unsent_edge_intent_restores_previous_evidence(self):
        for fault in ("read", "lost-ack", "cancel"):
            for action in ("close", "reopen", "compensate"):
                with self.subTest(fault=fault, action=action):
                    if action == "compensate":
                        http, deployment = self.pending_reopen("503")
                        http.finish_edge("edge-change-2")
                        attempt = deployment.recover_edge
                    else:
                        http = FakeHttp(True)
                        http.maintenance = False
                        deployment = self.prepare_deploy(http)
                        attempt = deployment.deploy_maintenance
                        if action == "reopen":
                            deployment.deploy_maintenance()
                            attempt = deployment.deploy_reopen
                    patches = http.resource_writes()
                    previous = http.state.get("edge_write")
                    read, write = deployment.store.read, deployment.store.write
                    failed = False

                    def ownership():
                        nonlocal failed
                        if fault == "read" and not failed and http.state.get("edge_write") != previous:
                            failed = True
                            raise cloud.ApiFailure(503)
                        return read()

                    def persist(snapshot, generation):
                        saved = write(snapshot, generation)
                        if fault != "read" and snapshot.get("edge_write") != previous:
                            if fault == "cancel":
                                raise KeyboardInterrupt
                            raise cloud.ApiFailure(503)
                        return saved

                    with patch.object(deployment.store, "read", ownership), patch.object(
                            deployment.store, "write", persist), self.assertRaises(
                                KeyboardInterrupt if fault == "cancel" else lc.Failure):
                        attempt()
                    deployment.release()
                    self.assertIsNone(http.state["lock"])
                    self.assertEqual(previous, http.state.get("edge_write"))
                    self.assertEqual(patches, http.resource_writes())
                    http.defer_edge = False
                    self.prepare_deploy(http).deploy_maintenance()
                    self.assertTrue(http.maintenance)

    def test_lost_intent_ack_cannot_overwrite_a_conflicting_snapshot(self):
        for conflict in ("owner", "intent", "operation", "generation"):
            with self.subTest(conflict=conflict):
                http = FakeHttp(True)
                http.maintenance = False
                deployment = self.prepare_deploy(http)
                write = deployment.store.write

                def lost(snapshot, generation):
                    if not snapshot.get("edge_write"):
                        if conflict == "generation":
                            http.generation += 1
                        return write(snapshot, generation)
                    write(snapshot, generation)
                    if conflict == "owner":
                        http.state["lock"]["attempt"] = "2"
                    elif conflict == "intent":
                        http.state["edge_write"]["intent"] = "reopen"
                    elif conflict == "operation":
                        http.state["edge_write"]["operation"] = "edge-change-1"
                    raise cloud.ApiFailure(503)

                with patch.object(deployment.store, "write", lost), self.assertRaises(lc.Failure):
                    deployment.deploy_maintenance()
                deployment.cleanup_lock(operation_failed=True)
                self.assertIsNotNone(http.state.get("edge_write"))
                self.assertIsNotNone(http.state["lock"])
                self.assertFalse(http.resource_writes())

    def test_edge_write_keeps_last_acknowledged_generation_on_interruption(self):
        for failure in ("intent", "ack", "stale"):
            with self.subTest(failure=failure):
                http = FakeHttp(True)
                http.maintenance = False
                deployment = self.prepare_deploy(http)
                original = deployment.store.write

                def interrupt(snapshot, generation):
                    write = snapshot.get("edge_write")
                    if write and ((failure == "intent" and not write["operation"]) or
                                  (failure == "ack" and write["operation"])):
                        raise KeyboardInterrupt
                    saved = original(snapshot, generation)
                    if write and failure == "stale":
                        http.generation += 1
                    return saved

                with patch.object(deployment.store, "write", side_effect=interrupt), self.assertRaises(
                        lc.Failure if failure == "stale" else KeyboardInterrupt):
                    deployment.deploy_maintenance()
                deployment.cleanup_lock(operation_failed=True)
                self.assertEqual(int(failure == "ack"), len(http.resource_writes()))
                if failure == "intent":
                    self.assertIsNone(http.state.get("edge_write"))
                else:
                    self.assertIsNone(http.state["edge_write"]["operation"])
                    self.assertEqual("close", http.state["edge_write"]["intent"])

    def test_malformed_pending_edge_identity_is_rejected(self):
        write = dict(intent="close", operation="edge-1", request_id="77777777-1111-4444-8111-0123456789ab")
        for invalid in ({"operation": "../other"}, {"request_id": "00000000-0000-0000-0000-000000000000"},
                        {"operation": 123}, {"intent": "manual"}, {"request_id": None}, {"extra": SENTINEL}):
            with self.subTest(field=next(iter(invalid))), self.assertRaises(lc.Failure):
                validate_state(dict(state(), edge_write=dict(write, **invalid)))

    def test_terminal_failure_or_operator_takeover_never_replays_reopen(self):
        for manual in (False, True):
            with self.subTest(manual=manual):
                http, deployment = self.pending_reopen("503")
                deployment.release()
                http.finish_edge("edge-change-2", failed=True)
                if manual:
                    http.maintenance = True
                before = copy.deepcopy(http.edge)
                retry = self.prepare_deploy(http)
                retry.deploy_maintenance()
                self.assertEqual(before, http.edge)
                self.assertEqual(2, len(http.resource_writes()))
                self.assertIsNone(http.state.get("edge_write"))
                self.assertNotIn(SENTINEL, self.output.getvalue())

    def test_outstanding_reopen_does_not_mask_a_stale_mail_release(self):
        http, deployment = self.pending_reopen("lost")
        deployment.release()
        http.mail_job["generation"] = "2"
        with self.assertRaisesRegex(lc.Failure, "verified release"):
            self.controller(http).execute("expire")
        self.assertEqual("PAUSED", http.schedule["state"])
        self.assertEqual("reopen", http.state["edge_write"]["intent"])

    def test_terminal_reopen_cannot_use_an_old_closed_snapshot_or_partial_routes(self):
        http, deployment = self.pending_reopen("cancel")
        deployment.release()
        closed = copy.deepcopy(http.edge)
        http.finish_edge("edge-change-2")
        for stale in (True, False):
            with self.subTest(stale=stale):
                if not stale:
                    closed["pathMatchers"][0]["routeRules"].pop()
                with patch.object(http, "edge", closed):
                    self.assertEqual(1, self.run_controller("deploy-acquire", self.controller(http))[0])
                self.assertEqual("edge-change-2", http.state["edge_write"]["operation"])
                self.assertEqual(2, len(http.resource_writes()))

    def test_deploy_refuses_partial_or_ambiguous_gates_and_changed_probes(self):
        for fault in ("partial", "owners", "unknown", "abort", "post", "path", "candidate", "backend", "fingerprint"):
            with self.subTest(fault=fault):
                http = FakeHttp(True)
                matcher = http.edge["pathMatchers"][0]
                probe, stable, gate = matcher["routeRules"]
                if fault == "partial":
                    matcher["routeRules"].pop()
                elif fault == "owners":
                    gate["priority"] = DEPLOYMENT_GATE
                elif fault == "unknown":
                    gate["priority"] = 1002
                elif fault == "abort":
                    gate["routeAction"]["faultInjectionPolicy"]["abort"]["percentage"] = 99
                elif fault == "post":
                    stable["matchRules"][0]["headerMatches"][0]["exactMatch"] = "POST"
                elif fault == "path":
                    stable["matchRules"][0]["fullPathMatch"] = "/register"
                elif fault == "candidate":
                    probe["matchRules"][0]["headerMatches"].pop()
                elif fault == "backend":
                    matcher["defaultService"] = "unrelated"
                else:
                    http.edge.pop("fingerprint")
                deployment = self.prepare_deploy(http)
                with self.assertRaises(lc.Failure):
                    deployment.deploy_maintenance()
                self.assertFalse(http.resource_writes())

    def test_deploy_requires_operation_success_and_effective_routing_on_both_hosts(self):
        for fault in ("propagating", "stuck", "probe", "head", "error", "conflict"):
            with self.subTest(fault=fault):
                self.clock = Clock()
                http = FakeHttp(True)
                http.maintenance = False
                deployment = self.prepare_deploy(http)
                original = http.request

                def request(method, url, **kwargs):
                    if fault == "conflict" and method == "PATCH":
                        http.edge["fingerprint"] = "2"
                    if url.endswith("/auth/csrf") and kwargs["headers"]:
                        if fault == "stuck" or (fault == "propagating" and self.clock.seconds < 10):
                            return 200
                    if url.endswith("/login") and fault == "probe":
                        raise cloud.ApiFailure(503)
                    result = original(method, url, **kwargs)
                    if "/operations/edge-change-" in url:
                        if fault == "error":
                            result["error"] = {"message": SENTINEL}
                        elif fault == "head":
                            result["targetLink"] += "-other"
                    return result

                with patch.object(http, "request", side_effect=request):
                    if fault == "propagating":
                        deployment.deploy_maintenance()
                        self.assertEqual(10, self.clock.seconds)
                    else:
                        with self.assertRaises(lc.Failure) as failure:
                            deployment.deploy_maintenance()
                        self.assertNotIn(SENTINEL, str(failure.exception))
                        self.assertEqual("deploy", http.state["phase"])
                self.assertLessEqual(self.clock.seconds, 180)
                self.assertEqual(1, len(http.resource_writes()))

    def test_reopening_rechecks_ownership_lease_budget_and_restores_failed_routes(self):
        for fault in ("expired", "budget", "generation", "ownership", "schedule", "propagation", "cancel"):
            with self.subTest(fault=fault):
                self.clock = Clock()
                http = FakeHttp(True)
                http.maintenance = False
                deployment = self.prepare_deploy(http)
                deployment.deploy_maintenance()
                deployment.deploy_check()
                original = http.request

                def request(method, url, **kwargs):
                    response = original(method, url, **kwargs)
                    if method == "GET" and url.endswith("/auth/csrf") and not http.maintenance:
                        if fault == "propagation":
                            return 500
                        if fault == "cancel":
                            raise KeyboardInterrupt
                    if url.endswith(":resume"):
                        if fault == "expired":
                            self.clock.pause(8 * 3600)
                        elif fault == "budget":
                            deployment.deadline = self.clock.seconds + 60
                        elif fault == "generation":
                            http.generation += 1
                        elif fault == "ownership":
                            http.edge["pathMatchers"][0]["routeRules"][-1]["priority"] = 1000
                        elif fault == "schedule":
                            http.schedule["state"] = "PAUSED"
                    return response

                with patch.object(http, "request", side_effect=request), self.assertRaises(
                        KeyboardInterrupt if fault == "cancel" else lc.Failure):
                    deployment.deploy_complete(http.release_expected())
                self.assertTrue(http.maintenance)
                self.assertEqual(3 if fault in ("propagation", "cancel") else 1, len(http.resource_writes()))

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

    def test_resume_requires_exact_owner_operation_and_terraform_generation(self):
        http = FakeHttp(True)
        infra = {"identity": lc.INFRA, "id": "c" * 32}
        for owner, operation in ((OWNER, "deploy"), (infra, "terraform")):
            with self.subTest(operation=operation):
                original = self.controller(http, owner)
                original.acquire(operation)
                generation = original.generation
                wrong = dict(OWNER, attempt="2") if operation == "deploy" else dict(infra, id="a" * 32)
                for identity, action in ((wrong, operation), (OWNER, "deploy" if owner == infra else "terraform")):
                    contender = self.controller(http, identity)
                    with self.assertRaises(lc.Failure):
                        contender.resume(action, expected_generation=generation)
                    contender.release()
                if operation == "terraform":
                    with self.assertRaises(lc.Failure):
                        self.controller(http, owner).resume(operation, expected_generation="0")
                resumed = self.controller(http, owner)
                resumed.resume(operation, expected_generation=generation)
                with self.assertRaises(lc.Failure):
                    resumed.acquire(operation)
                resumed.release()
                with self.assertRaises(lc.Failure):
                    original.release()
                self.assertIsNone(http.state["lock"])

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

    def test_future_activation_or_update_metadata_is_inconsistent(self):
        for key in ("activated_at", "updated_at"):
            http = FakeHttp(True)
            http.state[key] = lc.stamp(NOW + timedelta(hours=1))
            with self.assertRaisesRegex(lc.Failure, "future"):
                self.controller(http).execute("expire")
            self.assertEqual([], http.resource_writes())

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


    def run_controller(self, operation, controller, *, arguments=(), broken_summary=False):
        output = io.StringIO()
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "summary.md"
            if broken_summary:
                path.mkdir()
            with patch.dict(os.environ, {"GITHUB_REPOSITORY": lc.REPO, "GITHUB_REF": "refs/heads/main",
                                         "GITHUB_RUN_ID": "123", "GITHUB_RUN_ATTEMPT": "1",
                                         "GITHUB_STEP_SUMMARY": str(path)}), \
                    patch("sys.argv", ["lifecycle.py", operation, *arguments]), patch("lifecycle.Lifecycle", return_value=controller), \
                    patch("lifecycle.Http"), patch("lifecycle.access_token", return_value=SENTINEL), \
                    contextlib.redirect_stderr(output):
                result = lc.main()
            summary = path.read_text(encoding="utf-8") if path.is_file() else ""
        for value in (SENTINEL, DOMAIN, lc.PROJECT, "https://", "activated_at", "run_id"):
            self.assertNotIn(value, summary)
        return result, summary, output.getvalue()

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

    def test_failed_renewal_write_cannot_be_replayed_by_unlock(self):
        for committed in (False, True):
            with self.subTest(committed=committed):
                self.clock = Clock()
                self.clock.pause(60)
                http = FakeHttp(True)
                original_expiry = http.state["expires_at"]
                attempted_expiry = lc.stamp(self.clock.now() + timedelta(hours=15))
                controller = self.controller(http)
                request = http.request
                attempted_generation = None

                def failed_renewal(method, url, *, body=None, **kwargs):
                    nonlocal attempted_generation
                    if (method == "POST" and urlsplit(url).netloc == "storage.googleapis.com"
                            and body["state"] == "activating" and attempted_generation is None):
                        attempted_generation = http.generation
                        self.clock.pause(1)
                        if committed:
                            request(method, url, body=body, **kwargs)
                        raise cloud.ApiFailure(503)
                    return request(method, url, body=body, **kwargs)

                with patch.object(http, "request", side_effect=failed_renewal), \
                        patch.object(controller, "release", wraps=controller.release) as release:
                    code, summary, stderr = self.run_controller("on", controller, arguments=("--hours", "15", "--renew"))
                release.assert_called_once_with()
                self.assertEqual(1, code)
                self.assertIn("Failure phase: lease", summary)
                self.assertIn("failed phase=lease", stderr)
                self.assertIn("HTTP 503", stderr)
                self.assertNotIn(SENTINEL, stderr)
                self.assertNotIn("ON verified", summary)
                self.assertEqual([], http.resource_writes())
                self.assertEqual(1, http.lock_writes().count(None))
                self.assertIsNotNone(attempted_generation)
                method, url, payload = http.calls[-1]
                self.assertEqual("POST", method)
                self.assertEqual([str(attempted_generation)], parse_qs(urlsplit(url).query)["ifGenerationMatch"])
                self.assertEqual(("on", "lease", None, original_expiry, lc.stamp(self.clock.now())),
                                 (payload["state"], payload["phase"], payload["lock"], payload["expires_at"], payload["updated_at"]))
                self.assertEqual("on", controller.state["state"])
                self.assertEqual(original_expiry, controller.verified_expiry)
                self.assertEqual(original_expiry, controller.state["expires_at"])
                self.assertIn(f"Last confirmed lease expiry (UTC): {original_expiry}", summary)
                self.assertNotIn(attempted_expiry, summary + stderr)
                self.assertEqual(attempted_generation + 1, http.generation)
                if committed:
                    self.assertEqual(str(attempted_generation), controller.generation)
                    self.assertEqual("activating", http.state["state"])
                    self.assertEqual(attempted_expiry, http.state["expires_at"])
                    self.assertEqual(dict(OWNER, operation="on"), http.state["lock"])
                    self.assertIn(lc.LOCK_RELEASE_WARNING, summary)
                    self.assertIn("warning: " + lc.LOCK_RELEASE_WARNING, stderr)
                else:
                    self.assertEqual(str(http.generation), controller.generation)
                    self.assertEqual("on", http.state["state"])
                    self.assertEqual(original_expiry, http.state["expires_at"])
                    self.assertEqual(lc.stamp(NOW), http.state["activated_at"])
                    self.assertIsNone(http.state["lock"])
                    self.assertNotIn(lc.LOCK_RELEASE_WARNING, summary + stderr)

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

    def test_lock_release_preserves_primary_failure_and_interruption(self):
        for scenario, operation_error, release_error, expected_code, phase in (
            ("success", None, None, 0, None),
            ("health only", cloud.ApiFailure(503), None, 1, "health"),
            ("release only", None, RuntimeError(SENTINEL), 1, "release-lock"),
            ("both", cloud.ApiFailure(503), RuntimeError(SENTINEL), 1, "health"),
            ("interrupted and release failed", KeyboardInterrupt(SENTINEL), RuntimeError(SENTINEL), 130, "health"),
        ):
            with self.subTest(scenario=scenario):
                http = FakeHttp()
                controller = self.controller(http)
                self.output.seek(0)
                self.output.truncate()
                with patch.object(controller, "health", wraps=controller.health, side_effect=operation_error), \
                        patch.object(controller, "release", wraps=controller.release, side_effect=release_error) as release:
                    code, summary, stderr = self.run_controller("on", controller)
                self.assertEqual(expected_code, code)
                release.assert_called_once_with()
                self.assertEqual(release_error is None, http.state["lock"] is None)
                if phase:
                    self.assertIn(f"Failure phase: {phase}", summary)
                    self.assertIn(f"phase={phase}", stderr)
                    self.assertNotIn("ON verified", summary)
                    self.assertNotIn("state=on", self.output.getvalue())
                else:
                    self.assertIn("ON verified", summary)
                both_failed = operation_error is not None and release_error is not None
                self.assertEqual(both_failed, "- Warning: " + lc.LOCK_RELEASE_WARNING in summary)
                self.assertEqual(both_failed, "warning: " + lc.LOCK_RELEASE_WARNING in stderr)
                if isinstance(operation_error, cloud.ApiFailure):
                    self.assertIn("HTTP 503", stderr)
                elif isinstance(operation_error, KeyboardInterrupt):
                    self.assertIn("interrupted phase=health", stderr)
                self.assertNotIn(SENTINEL, stderr)
                self.assertNotIn("Traceback", stderr)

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


class LifecycleContractTest(unittest.TestCase):
    def job(self, workflow, name):
        match = re.search(rf"(?ms)^  {name}:\n.*?(?=^  [a-zA-Z_][a-zA-Z0-9_-]*:|\Z)", workflow.split("\njobs:\n", 1)[1])
        self.assertIsNotNone(match, f"Missing workflow job: {name}")
        return match.group()

    def test_terraform_ignores_only_lifecycle_fields_and_deployment_metadata(self):
        sql = read("infra/terraform/staging/cloud-sql.tf")
        self.assertIn('activation_policy           = "NEVER"', sql)
        self.assertIn("ignore_changes = [settings[0].disk_size, settings[0].activation_policy]", sql)
        run = read("infra/terraform/staging/cloud-run.tf")
        for name in lc.SERVICES:
            block = resource_block(run, "google_cloud_run_v2_service", name)
            self.assertIn('scaling_mode          = "MANUAL"', block)
            self.assertIn("manual_instance_count = 0", block)
            # Only revision limits are configured. Explicit service limits
            # would need a separate policy for switching scaling modes.
            service_scaling = re.search(r"(?ms)^  scaling \{(.*?)^  \}", block)
            self.assertIsNotNone(service_scaling)
            self.assertNotRegex(service_scaling.group(1), r"\b(?:min|max)_instance_count\s*=")
            self.assertIn("ignore_changes = [client, client_version, scaling[0].scaling_mode, "
                          "scaling[0].manual_instance_count, template[0].containers[0].image, traffic]", block)
            self.assertIn(f'lookup(var.unchanged_service_revisions, "{name}", null)', block)
            self.assertNotIn("ignore_changes = all", block)
            self.assertIn("deletion_protection", block)
        migrate = resource_block(run, "google_cloud_run_v2_job", "migrate")
        self.assertIn("ignore_changes = [client, client_version, template[0].template[0].containers[0].image]", migrate)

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
            self.assertIn(required, terraform + read("scripts/staging/lifecycle_state.py"))
        self.assertIn("/objects/lifecycle.json'", terraform)
        self.assertIn('assertion.workflow_ref == "Xandr1/offertrack/.github/workflows/staging-lifecycle.yml@refs/heads/main"', terraform)
        self.assertIn('assertion.sub == "repo:Xandr1/offertrack:ref:refs/heads/main"', terraform)

    def test_lifecycle_act_as_is_limited_to_enabled_cloud_run_service_identities(self):
        terraform = read("infra/terraform/staging/lifecycle.tf")
        grant = resource_block(terraform, "google_service_account_iam_member", "lifecycle_runtime_user")
        targets = re.search(
            r"(?m)^  for_each\s*=\s*var\.enable_cloud_run_runtime \? toset\((\[.*\])\) : toset\(\[\]\)$",
            grant,
        )
        self.assertIsNotNone(targets)
        self.assertCountEqual(["ai", "core", "web"], ast.literal_eval(targets.group(1)))
        self.assertIn("service_account_id = google_service_account.staging[each.key].name", grant)
        self.assertIn('role               = "roles/iam.serviceAccountUser"', grant)
        self.assertIn('member             = "serviceAccount:${google_service_account.staging["lifecycle"].email}"', grant)
        self.assertEqual(1, terraform.count('"roles/iam.serviceAccountUser"'))
        self.assertNotIn('"roles/iam.serviceAccountTokenCreator"', terraform)

    def test_bucket_bootstrap_grants_are_available_before_creation_without_storage_admin(self):
        terraform = read("infra/terraform/staging/lifecycle.tf")
        creation = resource_block(terraform, "google_project_iam_custom_role", "lifecycle_bucket_create")
        management = resource_block(terraform, "google_project_iam_custom_role", "lifecycle_bucket_manage")
        self.assertEqual({"storage.buckets.create"}, set(re.findall(r'"(storage\.[^"]+)"', creation)))
        self.assertEqual({"storage.buckets.get", "storage.buckets.update", "storage.buckets.getIamPolicy", "storage.buckets.setIamPolicy"},
                         set(re.findall(r'"(storage\.[^"]+)"', management)))
        binding = resource_block(terraform, "google_project_iam_member", "infra_lifecycle_bucket_manage")
        self.assertIn('google_service_account.staging["infra"].email', binding)
        self.assertIn("google_project_iam_custom_role.lifecycle_bucket_manage.name", binding)
        self.assertIn("resource.name == 'projects/_/buckets/offertrack-staging-lifecycle-${var.project_number}'", binding)
        self.assertIn("resource.type == 'storage.googleapis.com/Bucket'", binding)
        self.assertNotIn("google_storage_bucket.lifecycle", binding, "Pre-bucket binding must not depend on the bucket")
        self.assertNotIn("startsWith", binding)
        self.assertNotIn('staging["lifecycle"]', binding)
        self.assertNotIn('staging["deployer"]', binding)
        bucket = resource_block(terraform, "google_storage_bucket", "lifecycle")
        for dependency in ("google_project_iam_member.infra_lifecycle_bucket_create", "google_project_iam_member.infra_lifecycle_bucket_manage",
                           'google_project_service.required["storage.googleapis.com"]'):
            self.assertIn(dependency, bucket)
        self.assertIn("retention_duration_seconds = 604800", bucket)
        self.assertNotIn('"roles/storage.admin"', terraform)
        self.assertNotIn('resource "google_storage_bucket_iam_member" "infra_lifecycle_bucket"', terraform)
        state_role = resource_block(terraform, "google_project_iam_custom_role", "lifecycle_state")
        self.assertEqual({"storage.objects.get", "storage.objects.create", "storage.objects.delete"},
                         set(re.findall(r'"(storage\.[^"]+)"', state_role)))
        objects = resource_block(terraform, "google_storage_bucket_iam_member", "lifecycle_state")
        self.assertIn('for_each = toset(["lifecycle", "deployer", "infra"])', objects)
        self.assertIn("/objects/lifecycle.json'", objects)
        runbook = read("docs/gcp-staging-infrastructure.md")
        for prerequisite in ("-target=google_project_iam_member.infra_lifecycle_bucket_create",
                             "-target=google_project_iam_member.infra_lifecycle_bucket_manage",
                             "IAM propagation", "bootstrap operator"):
            self.assertIn(prerequisite, runbook)

    def test_scheduled_expiration_and_approval_waits_cannot_hold_the_operation_group(self):
        workflow = read(".github/workflows/staging-lifecycle.yml")
        deploy = read(".github/workflows/deploy-staging.yml")
        for source, worker in ((workflow, "lifecycle"), (deploy, "deploy")):
            self.assertNotRegex(source.split("\njobs:\n", 1)[0], r"(?m)^concurrency:")
            gate = self.job(source, "authorize")
            self.assertIn("environment: staging", gate)
            self.assertIn("permissions: {}", gate)
            self.assertNotIn("id-token: write", gate)
            self.assertNotIn("concurrency:", gate)
            self.assertNotIn("google-github-actions/auth", gate)
            work = self.job(source, worker)
            self.assertIn("needs: authorize", work)
            self.assertNotIn("always()", work.split("    steps:", 1)[0])
            self.assertNotRegex(work, r"(?m)^    environment:")
            self.assertIn("      group: staging-operations\n      cancel-in-progress: false", work)
            self.assertIn("github.ref == 'refs/heads/main'", work)
        expiration = self.job(workflow, "expire")
        self.assertNotRegex(expiration, r"(?m)^    (?:environment|needs):")
        self.assertIn("github.event_name == 'schedule'", expiration)
        self.assertIn("github.ref == 'refs/heads/main'", expiration)
        self.assertIn("STAGING_LIFECYCLE_ENABLED == 'true'", expiration)
        self.assertIn("      group: staging-operations\n      cancel-in-progress: false", expiration)
        self.assertIn("run: python scripts/staging/lifecycle.py expire", expiration)
        self.assertNotIn("inputs.", expiration)
        self.assertNotIn("--renew", expiration)
        self.assertIn("github.event_name == 'workflow_dispatch'", self.job(workflow, "authorize"))
        self.assertIn("github.event_name == 'workflow_dispatch'", self.job(workflow, "lifecycle"))
        self.assertIn("needs: validate", self.job(workflow, "authorize"))
        self.assertIn('cron: "13,43 * * * *"', workflow)
        self.assertNotIn("STAGING_DEPLOY_ENABLED", workflow)
        for worker in ("lifecycle", "expire"):
            job = self.job(workflow, worker)
            self.assertIn("id: reconcile", job)
            self.assertIn("if: always() && steps.reconcile.outcome == 'skipped'", job)
            self.assertIn("Outcome: skipped before reconciliation", job)

    def test_manual_validation_uses_inputs_as_data_without_credentials_or_shared_concurrency(self):
        validation = self.job(read(".github/workflows/staging-lifecycle.yml"), "validate")
        self.assertIn("if: github.event_name == 'workflow_dispatch'", validation)
        self.assertIn("permissions: {}", validation)
        for forbidden in ("environment:", "concurrency:", "needs:", "uses:", "secrets.", "id-token:", "github.token"):
            self.assertNotIn(forbidden, validation)
        script = textwrap.dedent(validation.split("run: |\n", 1)[1])
        self.assertNotIn("${{", script)
        bash = shutil.which("bash")
        self.assertIsNotNone(bash, "Bash is required to exercise the manual validation step")
        valid = {"GITHUB_REF": "refs/heads/main", "LIFECYCLE_ENABLED": "true", "STAGING_BASE_DOMAIN": DOMAIN,
                 "OPERATION": "on", "HOURS": "8", "RENEW": "false", "INITIALIZE": "false",
                 "STAGING_DEPLOY_ENABLED": "false"}
        cases = (
            ({}, ""),
            ({"HOURS": "1", "RENEW": "true"}, ""),
            ({"HOURS": "20"}, ""),
            ({"OPERATION": "off", "INITIALIZE": "true"}, ""),
            ({"GITHUB_REF": f"refs/heads/{SENTINEL}"}, "from main"),
            ({"LIFECYCLE_ENABLED": "false"}, "lifecycle is disabled"),
            ({"LIFECYCLE_ENABLED": ""}, "lifecycle is disabled"),
            ({"STAGING_BASE_DOMAIN": ""}, "repository STAGING_BASE_DOMAIN"),
            ({"STAGING_BASE_DOMAIN": "  "}, "repository STAGING_BASE_DOMAIN"),
            ({"OPERATION": "expire"}, "operation on or off"),
            ({"HOURS": "1.5"}, "integer from 1 to 20"),
            ({"HOURS": "0"}, "integer from 1 to 20"),
            ({"HOURS": "21"}, "integer from 1 to 20"),
            ({"HOURS": f"$(echo {SENTINEL})"}, "integer from 1 to 20"),
            ({"OPERATION": "off", "RENEW": "true"}, "used with ON"),
            ({"INITIALIZE": "true"}, "used with OFF"),
            ({"INITIALIZE": SENTINEL}, "used with OFF"),
        )
        for override, error in cases:
            with self.subTest(override=override):
                result = subprocess.run([bash, "--noprofile", "--norc", "-c", script],
                                        env=os.environ | valid | override,
                                        capture_output=True, text=True, check=False)
                self.assertEqual(bool(error), result.returncode, result.stderr)
                self.assertEqual("", result.stdout)
                self.assertIn(error, result.stderr)
                self.assertNotIn(SENTINEL, result.stderr)

    def test_wif_allows_only_expected_environment_free_worker_subject_and_events(self):
        terraform = read("infra/terraform/staging/lifecycle.tf")
        provider = resource_block(terraform, "google_iam_workload_identity_pool_provider", "github_lifecycle")
        condition = re.search(r"attribute_condition = <<-EOT\n(.*?)\n  EOT", provider, re.DOTALL).group(1)
        expression = ast.parse(" ".join(condition.replace("&&", " and ").replace("||", " or ").split()), mode="eval").body

        def evaluate(node, claims):
            if isinstance(node, ast.BoolOp):
                values = [evaluate(value, claims) for value in node.values]
                return all(values) if isinstance(node.op, ast.And) else any(values)
            if isinstance(node, ast.Compare) and len(node.ops) == 1 and isinstance(node.ops[0], ast.Eq):
                return evaluate(node.left, claims) == evaluate(node.comparators[0], claims)
            if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name) and node.value.id == "assertion":
                return claims.get(node.attr)
            if isinstance(node, ast.Constant):
                return node.value
            raise AssertionError("Unexpected WIF CEL expression")

        claims = {"repository_id": "1252789489", "repository_owner_id": "15733165", "repository": "Xandr1/offertrack",
                  "ref": "refs/heads/main", "ref_type": "branch", "sub": "repo:Xandr1/offertrack:ref:refs/heads/main",
                  "workflow_ref": "Xandr1/offertrack/.github/workflows/staging-lifecycle.yml@refs/heads/main", "event_name": "schedule"}
        for event in ("schedule", "workflow_dispatch"):
            self.assertTrue(evaluate(expression, dict(claims, event_name=event)))
            for replacement in ({"repository_id": "other"}, {"repository_owner_id": "other"}, {"repository": "fork/offertrack"},
                                {"ref": "refs/heads/feature"}, {"ref_type": "tag"},
                                {"sub": "repo:Xandr1/offertrack:environment:staging"},
                                {"sub": "repo:Xandr1/offertrack:environment:unrelated"},
                                {"workflow_ref": "Xandr1/offertrack/.github/workflows/unrelated.yml@refs/heads/main"},
                                {"event_name": "push"}, {"event_name": "pull_request"}, {"event_name": "workflow_run"}, {"event_name": None}):
                with self.subTest(event=event, replacement=replacement):
                    self.assertFalse(evaluate(expression, dict(claims, event_name=event) | replacement))

    def test_workflow_coordination_preserves_release_gate_and_lifecycle_lock_order(self):
        deploy = read(".github/workflows/deploy-staging.yml")
        workflow = read(".github/workflows/staging-lifecycle.yml")
        for text in (workflow, deploy):
            self.assertIn("group: staging-operations\n      cancel-in-progress: false", text)
            self.assertIn("environment: staging", text)
            self.assertIn("id-token: write", text)
            self.assertNotIn("credentials_json:", text)
        self.assertLess(deploy.index("Verify successful CI push run for the selected commit"),
                        deploy.index("Authenticate to Google Cloud"))
        self.assertLess(deploy.index("lifecycle.py deploy-acquire"), deploy.index("Prepare immutable deployment images"))
        self.assertIn("always() && steps.lifecycle_lock.outcome == 'success'", deploy)
        self.assertIn("lifecycle.py deploy-release", deploy)


if __name__ == "__main__":
    unittest.main(verbosity=2)
