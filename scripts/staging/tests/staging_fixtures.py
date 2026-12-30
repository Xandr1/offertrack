from __future__ import annotations

import base64
import contextlib
import copy
import io
import os
import sys
import tempfile
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import cloud
import lifecycle as lc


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


class LifecycleCase(unittest.TestCase):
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
