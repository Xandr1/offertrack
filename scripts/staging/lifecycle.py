#!/usr/bin/env python3
"""On-demand staging. Only field-masked scaling, tag cleanup, and SQL activation writes.

All cloud I/O goes through Http.request; no SDK or third-party dependencies.
GCS generations fence every state/lock update. GitHub proves abandoned lock owners
terminal before recovery; elapsed wall time alone never permits stealing a lock.
"""

from __future__ import annotations

import argparse
import base64
import os
import re
import sys
import time
from datetime import UTC, datetime, timedelta
from urllib.parse import urlencode

from cloud import ApiFailure, Failure, Http, access_token

PROJECT = "offertrack-staging"
NUMBER = "765846644391"
REGION = "europe-central2"
SQL = "offertrack-stg-postgres"
JOB = "offertrack-stg-migrate"
MAIL_JOB = "offertrack-stg-auth-mail"
BUCKET = "offertrack-staging-lifecycle-765846644391"
OBJECT = "lifecycle.json"
REPO = "Xandr1/offertrack"
PARENT = f"projects/{PROJECT}/locations/{REGION}"
RUN = "https://run.googleapis.com/v2/"
MAIL_URL = RUN + PARENT + "/jobs/" + MAIL_JOB
SCHEDULE_NAME = PARENT + "/jobs/" + MAIL_JOB
SCHEDULE_URL = "https://cloudscheduler.googleapis.com/v1/" + SCHEDULE_NAME
MAIL_INVOKER = f"offertrack-stg-mail-invoker@{PROJECT}.iam.gserviceaccount.com"
MAIL_QUIET_SECONDS = 120
SQL_API = f"https://sqladmin.googleapis.com/v1/projects/{PROJECT}"
SERVICES = ("ai", "core", "web")
REVISION_MAX_INSTANCES = 2
STATES = {"off", "on", "activating", "stopping"}
PHASES = {"validate", "lease", "sql-start", "enable-ai", "enable-core", "enable-web",
          "health", "disable-web", "disable-core", "disable-ai", "drain", "sql-stop",
          "verify-off", "ready", "deploy", "mail-pause", "mail-ready",
          "deploy-mail-paused", "deploy-mail-ready"}
LOCK_RELEASE_WARNING = "Could not release lifecycle lock. Check the owning attempt before retrying."


def utcnow():
    return datetime.now(UTC)


def stamp(value):
    return value.astimezone(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


def instant(value):
    if not isinstance(value, str) or not re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", value):
        raise Failure("Lifecycle timestamp must be UTC RFC3339 seconds")
    try:
        return datetime.fromisoformat(value)
    except ValueError:
        raise Failure("Lifecycle timestamp is invalid") from None


def require(condition, message):
    if not condition:
        raise Failure(message)


class MissingState(Failure):
    pass


def validate_state(state, now=None):
    fields = {
        "version", "project", "region", "state", "expires_at", "activated_at",
        "updated_at", "phase", "lock",
    }
    require(isinstance(state, dict) and set(state) in (fields, fields | {"mail_release"}),
            "Lifecycle state is missing or malformed; use the documented recovery procedure")
    require(type(state["version"]) is int and state["version"] == 1 and state["project"] == PROJECT and state["region"] == REGION,
            "Lifecycle state targets an unexpected environment")
    require(state["state"] in STATES and state["phase"] in PHASES, "Invalid lifecycle state or phase")
    instant(state["updated_at"])
    if now is not None:
        require(instant(state["updated_at"]) <= now + timedelta(seconds=30), "Lifecycle update timestamp is in the future")
    if state["state"] == "off" or (state["state"] == "stopping" and state["expires_at"] is None):
        require(state["expires_at"] is None and state["activated_at"] is None, "OFF/shutdown state contains an inconsistent lease")
    else:
        start, expiry = instant(state["activated_at"]), instant(state["expires_at"])
        require(timedelta(0) < expiry - start <= timedelta(hours=20), "Lifecycle lease exceeds its permitted bounds")
        if now is not None:
            require(start <= now + timedelta(seconds=30), "Lifecycle activation timestamp is in the future")
    lock = state["lock"]
    if lock is not None:
        require(isinstance(lock, dict) and set(lock) == {"run_id", "attempt", "operation"}, "Malformed lifecycle lock")
        require(all(isinstance(lock[key], str) and re.fullmatch(r"[1-9][0-9]*", lock[key])
                    for key in ("run_id", "attempt")), "Malformed lifecycle lock owner")
        require(lock["operation"] in {"on", "off", "expire", "deploy"}, "Malformed lifecycle lock operation")
    release = state.get("mail_release")
    if release is not None:
        require(isinstance(release, dict) and set(release) == {"core", "web", "ai", "job_generation", "job_uid"},
                "Malformed mail release metadata")
        for component in SERVICES:
            require(isinstance(release[component], str) and re.fullmatch(
                rf"offertrack-stg-{component}-[a-z0-9-]+", release[component]),
                "Malformed mail release revision")
        require(isinstance(release["job_generation"], str) and re.fullmatch(r"[1-9][0-9]*", release["job_generation"])
                and isinstance(release["job_uid"], str) and re.fullmatch(r"[0-9a-f-]{36}", release["job_uid"]),
                "Malformed mail release job identity")
    return state


class Store:
    def __init__(self, http, token, now=utcnow):
        self.http, self.token = http, token
        self.now = now
        self.url = f"https://storage.googleapis.com/storage/v1/b/{BUCKET}/o/{OBJECT}"

    def read(self):
        try:
            metadata = self.http.request("GET", self.url, token=self.token)
        except ApiFailure as error:
            if error.status == 404:
                raise MissingState("Lifecycle metadata is missing; apply Terraform and bootstrap explicit Staging OFF with initialize=true") from None
            raise
        generation = metadata.get("generation")
        require(isinstance(generation, str) and generation.isdigit(), "Invalid lifecycle object generation")
        # Pin the content read to the exact metadata generation, avoiding a TOCTOU read.
        state = self.http.request("GET", self.url + "?" + urlencode({"alt": "media", "generation": generation}), token=self.token)
        return validate_state(state, self.now()), generation

    def write(self, state, generation):
        validate_state(state, self.now())
        url = f"https://storage.googleapis.com/upload/storage/v1/b/{BUCKET}/o?" + urlencode({
            "uploadType": "media", "name": OBJECT, "ifGenerationMatch": generation,
        })
        try:
            result = self.http.request("POST", url, token=self.token, body=state)
        except ApiFailure as error:
            if error.status == 412:
                raise Failure("Lifecycle state changed concurrently; no overwrite was made, rerun after the owning workflow completes") from None
            raise
        new_generation = result.get("generation")
        require(isinstance(new_generation, str) and new_generation.isdigit(), "Invalid state-write acknowledgement; rerun to reconcile")
        return new_generation


class Lifecycle:
    def __init__(self, http, token, domain, owner, *, now=utcnow, monotonic=time.monotonic, pause=time.sleep):
        require(bool(re.fullmatch(r"[a-z0-9](?:[a-z0-9.-]*[a-z0-9])?\.[a-z]{2,}", domain))
                and not domain.endswith(".run.app"), "STAGING_BASE_DOMAIN must match the Terraform-owned domain")
        self.http, self.token, self.domain, self.owner = http, token, domain, owner
        self.now, self.monotonic, self.pause = now, monotonic, pause
        self.store = Store(http, token, now=now)
        self.state, self.generation = None, None
        self.locked = False
        self.phase = "validate"
        self.verified_expiry = None
        self.maintenance = None
        self.mail_status = None
        self.lock_release_failed = False

    def api(self, method, url, body=None):
        return self.http.request(method, url, token=self.token, body=body)

    def poll(self, check, seconds, description):
        deadline = self.monotonic() + seconds
        while True:
            value = check()
            if value:
                return value
            remaining = deadline - self.monotonic()
            require(remaining > 0, f"Timed out during {description}; rerun ON/OFF to reconcile")
            self.pause(min(5, remaining))

    def save(self, **changes):
        candidate = {**self.state, **changes, "updated_at": stamp(self.now())}
        # Cleanup must use the last acknowledged snapshot after an uncertain write.
        generation = self.store.write(candidate, self.generation)
        self.state, self.generation, self.verified_expiry = candidate, generation, candidate["expires_at"]

    def phase_start(self, phase):
        self.phase = phase
        self.save(phase=phase)
        print(f"staging-lifecycle: phase={phase}", flush=True)

    def acquire(self, operation):
        self.state, self.generation = self.store.read()
        self.verified_expiry = self.state["expires_at"]
        lock = self.state["lock"]
        if lock:
            # Even a rerun must prove its previous attempt stopped. Never steal a
            # live deployment's lock because the activation lease has expired.
            require(any(lock[key] != self.owner[key] for key in self.owner), "This workflow attempt already owns an operation; concurrent invocation refused")
            token = os.environ.get("GITHUB_TOKEN", "")
            require(bool(token), "GitHub token required to establish abandoned-lock owner status")
            run = self.http.request("GET", f"https://api.github.com/repos/{REPO}/actions/runs/"
                                    f"{lock['run_id']}/attempts/{lock['attempt']}", token=token)
            require(str(run.get("id")) == lock["run_id"] and str(run.get("run_attempt")) == lock["attempt"]
                    and run.get("repository", {}).get("full_name") == REPO
                    and run.get("status") == "completed", "Another workflow attempt is still active or its status cannot be proved; retry after it completes")
        self.save(lock=dict(self.owner, operation=operation))
        self.locked = True

    def release(self):
        if self.locked:
            self.save(lock=None)
            self.locked = False

    def cleanup_lock(self, *, operation_failed):
        operation_phase = self.phase
        try:
            self.release()
        except (Exception, KeyboardInterrupt) as error:
            if not operation_failed:
                self.phase = "release-lock"
                if isinstance(error, KeyboardInterrupt):
                    raise
                raise Failure(LOCK_RELEASE_WARNING) from None
            self.phase = operation_phase
            self.lock_release_failed = True
            print(f"staging-lifecycle: warning: {LOCK_RELEASE_WARNING}", file=sys.stderr)

    def service_url(self, service):
        require(service in SERVICES, "Unexpected Cloud Run service")
        return RUN + PARENT + f"/services/offertrack-stg-{service}"

    def service(self, service):
        value = self.api("GET", self.service_url(service))
        require(value.get("name") == f"{PARENT}/services/offertrack-stg-{service}" and not value.get("deleteTime"),
                "Unexpected or deleted Cloud Run resource")
        return value

    def revision(self, service, name):
        require(isinstance(name, str), "Cloud Run revision identity is missing")
        service_name = "offertrack-stg-" + service
        prefix = f"{PARENT}/services/{service_name}/revisions/"
        if re.fullmatch(service_name + r"-[a-z0-9-]+", name):
            name = prefix + name
        require(bool(re.fullmatch(re.escape(prefix + service_name) + r"-[a-z0-9-]+", name)), "Unexpected Cloud Run revision identity")
        return self.api("GET", RUN + name)

    def settled(self, service, allow_failed=False):
        value = self.service(service)
        if value.get("reconciling") or str(value.get("generation")) != str(value.get("observedGeneration")):
            return None
        require(allow_failed or value.get("terminalCondition", {}).get("state") == "CONDITION_SUCCEEDED", "Cloud Run reconciliation failed; inspect GCP and rerun to reconcile")
        return value

    def sql(self):
        value = self.api("GET", SQL_API + f"/instances/{SQL}")
        require(value.get("name") == SQL and value.get("project") == PROJECT and value.get("region") == REGION
                and value.get("databaseVersion") == "POSTGRES_16", "Unexpected Cloud SQL instance")
        require(value.get("settings", {}).get("activationPolicy") in {"ALWAYS", "NEVER"}, "Unexpected Cloud SQL activation policy")
        return value

    def pages(self, url, key):
        token = ""
        for _ in range(100):
            page = self.api("GET", url + ("&" if "?" in url else "?") + urlencode({"pageToken": token}))
            values = page.get(key, [])
            require(isinstance(values, list) and all(isinstance(value, dict) for value in values), "Malformed resource-status list")
            yield from values
            token = page.get("nextPageToken", "")
            if not token:
                return
            require(isinstance(token, str), "Malformed pagination token")
        raise Failure("Resource-status pagination exceeded the bound")

    def no_migrations(self):
        url = RUN + PARENT + f"/jobs/{JOB}"
        job = self.api("GET", url)
        require(job.get("name") == f"{PARENT}/jobs/{JOB}", "Unexpected migration job")
        for execution in self.pages(url + "/executions?pageSize=100", "executions"):
            require(isinstance(execution.get("name"), str) and execution["name"].startswith(f"{PARENT}/jobs/{JOB}/executions/"), "Unexpected migration execution")
            require(bool(execution.get("completionTime")) and not execution.get("reconciling")
                    and not execution.get("runningCount", 0), "Active or pending migration execution prevents lifecycle changes; wait for it to finish")

    def schedule(self):
        value = self.api("GET", SCHEDULE_URL)
        require(value.get("name") == SCHEDULE_NAME and value.get("state") in {"ENABLED", "PAUSED"},
                "Mail schedule is missing or has an unexpected state")
        return value

    @staticmethod
    def check_schedule(value):
        target = value.get("httpTarget", {})
        oauth = target.get("oauthToken", {})
        retry = value.get("retryConfig", {})
        require(value.get("schedule") == "* * * * *" and value.get("timeZone") == "Etc/UTC"
                and value.get("attemptDeadline") == "30s"
                and retry.get("retryCount", 0) == 0 and retry.get("maxRetryDuration", "0s") == "0s"
                and target.get("uri") == MAIL_URL + ":run" and target.get("httpMethod") == "POST"
                and target.get("body") == "e30=" and not target.get("oidcToken")
                and oauth.get("serviceAccountEmail") == MAIL_INVOKER
                and oauth.get("scope") == "https://www.googleapis.com/auth/cloud-platform",
                "Mail schedule differs from the invocation and drain contract")

    def mail_job(self):
        job = self.api("GET", MAIL_URL)
        require(job.get("name") == SCHEDULE_NAME and not job.get("deleteTime"), "Unexpected mail job")
        return job

    def mail_idle(self):
        schedule = self.schedule()
        require(schedule["state"] == "PAUSED", "Mail schedule is enabled; SQL must remain available")
        self.check_schedule(schedule)
        job = self.mail_job()
        executions = list(self.pages(MAIL_URL + "/executions?pageSize=100", "executions"))
        names = set()
        for execution in executions:
            name = execution.get("name", "")
            require(isinstance(name, str) and name.startswith(SCHEDULE_NAME + "/executions/"),
                    "Unexpected mail execution")
            names.add(name.rsplit("/", 1)[-1])
        latest = job.get("latestCreatedExecution", {})
        count = job.get("executionCount", 0)
        require(type(count) is int and count >= 0 and isinstance(latest, dict),
                "Mail execution accounting is malformed")
        # A run request may have been accepted before the list reflects it.
        latest_name = latest.get("name", "").rsplit("/", 1)[-1]
        if (count and not latest) or (latest and (not latest_name or (latest_name not in names and not latest.get("completionTime")))):
            return None
        if job.get("reconciling") or any(
                not item.get("completionTime") or item.get("reconciling") or item.get("runningCount", 0)
                for item in executions):
            return None
        return count, latest_name, frozenset(names)

    def pause_mail(self):
        schedule = self.schedule()
        if schedule["state"] != "PAUSED":
            self.api("POST", SCHEDULE_URL + ":pause")
        self.poll(lambda: self.schedule()["state"] == "PAUSED", 60, "mail schedule pause")
        self.mail_status = "paused"

        # Require a full quiet window after pause and after every newly visible
        # execution, including a dispatch that raced the pause acknowledgement.
        previous, quiet_since = None, self.monotonic()

        def drained():
            nonlocal previous, quiet_since
            observed = self.mail_idle()
            if observed is None or observed != previous:
                previous, quiet_since = observed, self.monotonic()
            return observed is not None and self.monotonic() - quiet_since >= MAIL_QUIET_SECONDS

        self.poll(drained, 480, "mail execution drain")
        self.mail_status = "paused and idle"
        return previous

    def verify_mail_idle(self, observed=None):
        current = self.mail_idle()
        require(current is not None and (observed is None or current == observed),
                "Mail execution appeared or is unfinished; SQL must remain available")

    def settled_mail_job(self):
        def settled():
            job = self.mail_job()
            if job.get("reconciling") or str(job.get("generation")) != str(job.get("observedGeneration")):
                return None
            require(job.get("terminalCondition", {}).get("state") == "CONDITION_SUCCEEDED",
                    "Mail job reconciliation failed")
            return job
        return self.poll(settled, 180, "mail job reconciliation")

    def serving_revision(self, name):
        value = self.poll(lambda: self.settled(name), 180, "serving revision reconciliation")
        traffic = value.get("trafficStatuses", [])
        require(len(traffic) == 1 and traffic[0].get("percent") == 100 and not traffic[0].get("tag"),
                "Mail release requires a single serving revision with no candidate tags")
        revision = traffic[0].get("revision", "").rsplit("/", 1)[-1]
        return revision, self.revision(name, revision)

    def mail_release_snapshot(self, expected=None):
        revisions = {name: self.serving_revision(name) for name in SERVICES}
        job = self.settled_mail_job()
        template = job.get("template", {})
        task = template.get("template", {})
        containers = task.get("containers", [])
        require(template.get("taskCount", 1) == 1 and template.get("parallelism", 1) == 1
                and task.get("maxRetries", 0) == 0 and task.get("timeout") == "110s"
                and task.get("serviceAccount") == f"offertrack-stg-auth-mail@{PROJECT}.iam.gserviceaccount.com"
                and task.get("vpcAccess", {}).get("egress") == "PRIVATE_RANGES_ONLY"
                and len(containers) == 1 and not containers[0].get("command") and not containers[0].get("args"),
                "Mail job differs from the runtime contract")
        core = revisions["core"][1]["containers"][0]
        require(task.get("vpcAccess") == revisions["core"][1].get("vpcAccess"),
                "Mail job and serving Core private networking differ")
        require(containers[0].get("image") == core.get("image"), "Mail job and serving Core digests differ")
        env = {entry["name"]: entry for entry in containers[0].get("env", [])}
        core_env = {entry["name"]: entry for entry in core.get("env", [])}
        shared = {"APP_WEB_URL", "DATABASE_URL", "DB_USER", "MAIL_FROM", "SMTP_HOST", "SMTP_PORT",
                  "SMTP_USERNAME", "SPRING_FLYWAY_ENABLED", "SPRING_PROFILES_ACTIVE",
                  "RATE_LIMIT_FAIL_OPEN", "SPRING_DATASOURCE_HIKARI_CONNECTION_TIMEOUT",
                  "SPRING_DATASOURCE_HIKARI_MINIMUM_IDLE", "RATE_LIMIT_KEY_SECRET", "DB_PASSWORD", "SMTP_PASSWORD"}
        required = {
            "OFFERTRACK_RUN_MODE": "auth-mail", "SPRING_DATASOURCE_HIKARI_MAXIMUM_POOL_SIZE": "2",
            "MAIL_SMTP_STARTTLS_ENABLE": "true", "MAIL_SMTP_STARTTLS_REQUIRED": "true",
            "MAIL_SMTP_CHECK_SERVER_IDENTITY": "true", "MAIL_SMTP_CONNECTION_TIMEOUT": "5000",
            "MAIL_SMTP_READ_TIMEOUT": "10000", "MAIL_SMTP_WRITE_TIMEOUT": "10000",
            "AUTH_MAIL_GLOBAL_ATTEMPTS": "60", "AUTH_MAIL_LINK_ATTEMPTS": "6", "AUTH_MAIL_NOTICE_ATTEMPTS": "6",
        }
        require(set(env) == shared | set(required) and all(env[key] == core_env.get(key) for key in shared)
                and all(env[key].get("value") == value for key, value in required.items()),
                "Mail runtime variables or secret pins differ from serving Core")
        for key, secret in {
            "RATE_LIMIT_KEY_SECRET": "offertrack-stg-rate-limit-key-secret",
            "DB_PASSWORD": "offertrack-stg-db-app-password",
            "SMTP_PASSWORD": "offertrack-stg-smtp-password",
        }.items():
            pin = env[key].get("valueSource", {}).get("secretKeyRef", {})
            require(pin.get("secret") in (secret, f"projects/{PROJECT}/secrets/{secret}")
                    and bool(re.fullmatch(r"[1-9][0-9]*", pin.get("version", ""))),
                    "Mail secret reference or numeric version is invalid")
        for key, value in {
            "DB_USER": "offertrack_app", "APP_WEB_URL": f"https://staging.{self.domain}",
            "SPRING_FLYWAY_ENABLED": "false", "SPRING_PROFILES_ACTIVE": "staging",
            "RATE_LIMIT_FAIL_OPEN": "false", "SPRING_DATASOURCE_HIKARI_MINIMUM_IDLE": "0",
            "SPRING_DATASOURCE_HIKARI_CONNECTION_TIMEOUT": "5000",
        }.items():
            require(env[key].get("value") == value, "Mail runtime differs from protected configuration")
        release = {name: revision for name, (revision, _) in revisions.items()}
        release.update(job_generation=str(job.get("generation")), job_uid=job.get("uid"))
        validate_state({**self.state, "mail_release": release})
        if expected is not None:
            require(all(revisions[name][0] == expected[name.upper() + "_REVISION"]
                        and revisions[name][1]["containers"][0].get("image") == expected[name.upper() + "_IMAGE"]
                        for name in SERVICES), "Mail release differs from scanned and verified serving revisions")
        return release

    def mail_release_matches(self):
        release = self.state.get("mail_release")
        if release is None:
            return False
        job = self.settled_mail_job()
        return (release["job_generation"] == str(job.get("generation")) and release["job_uid"] == job.get("uid")
                and all(release[name] == self.serving_revision(name)[0] for name in SERVICES))

    def resume_mail(self):
        value = self.schedule()
        self.check_schedule(value)
        require(instant(self.state["expires_at"]) > self.now(), "Lease expired before mail resume")
        if value["state"] == "PAUSED":
            self.api("POST", SCHEDULE_URL + ":resume")
        self.poll(lambda: self.schedule()["state"] == "ENABLED", 60, "mail schedule resume")
        require(instant(self.state["expires_at"]) > self.now(), "Lease expired during mail resume")
        self.mail_status = "release verified; schedule enabled (inbox delivery unverified)"

    def reconcile_mail_observation(self):
        schedule = self.schedule()
        try:
            self.check_schedule(schedule)
            return schedule, self.mail_release_matches()
        except (Exception, KeyboardInterrupt):
            self.pause_mail_after_failure()
            raise

    def pause_mail_after_failure(self):
        try:
            if self.schedule()["state"] == "ENABLED":
                self.pause_mail()
        except (Exception, KeyboardInterrupt):
            print("staging-lifecycle: mail pause could not be confirmed; reconcile before shutdown", file=sys.stderr)

    def verify_mail_active(self):
        schedule, release_matches = self.reconcile_mail_observation()
        if not release_matches:
            if schedule["state"] == "ENABLED":
                self.pause_mail()
                raise Failure("Unverified mail release had an enabled schedule; paused, deploy to reconcile")
            self.verify_mail_idle()
            self.mail_status = "paused; successful mail-aware deployment required"
            return
        require(schedule["state"] == "ENABLED", "Verified mail release is paused; run Staging ON to reconcile")
        self.mail_status = "release verified; schedule enabled (inbox delivery unverified)"

    def deploy_pause(self):
        self.active(minutes=20)
        self.no_migrations()
        # Persist invalidation before any candidate or migration changes.
        self.save(mail_release=None, phase="mail-pause")
        self.phase = "mail-pause"
        self.pause_mail()
        self.phase_start("deploy-mail-paused")

    def deploy_complete(self, expected):
        self.active()
        require(self.state["phase"] == "deploy-mail-paused" and self.state.get("mail_release") is None,
                "Mail rollout did not establish the paused release fence")
        self.settled_mail_job()
        self.verify_mail_idle()
        self.no_migrations()
        migration = self.api("GET", RUN + PARENT + "/jobs/" + JOB)
        migration_image = migration.get("template", {}).get("template", {}).get("containers", [{}])[0].get("image")
        latest = migration.get("latestCreatedExecution", {})
        require(migration_image == expected.get("CORE_IMAGE") and latest.get("completionTime")
                and latest.get("completionStatus") == "EXECUTION_SUCCEEDED",
                "Successful migration on the scanned Core image is required")
        release = self.mail_release_snapshot(expected)
        self.phase_start("deploy-mail-ready")
        self.verify_mail_idle()
        # All image, migration, serving revision and smoke gates precede resume.
        # Record readiness only after the control plane confirms resume. If an
        # interruption precedes this write, ON will keep the release fenced.
        try:
            self.resume_mail()
            self.save(mail_release=release, phase="ready")
        except (Exception, KeyboardInterrupt):
            try:
                self.pause_mail()
            except (Exception, KeyboardInterrupt):
                print("staging-lifecycle: mail pause could not be confirmed; reconcile before shutdown", file=sys.stderr)
            raise

    def wait_sql_operations(self):
        def complete():
            return all(operation.get("status") == "DONE" for operation in self.pages(
                SQL_API + "/operations?" + urlencode({"instance": SQL, "maxResults": 100}), "items"))
        self.poll(complete, 600, "pending Cloud SQL operations")

    def set_sql(self, policy, mail_executions=None):
        self.wait_sql_operations()
        value = self.sql()
        if value["settings"]["activationPolicy"] != policy:
            if policy == "NEVER":
                self.no_migrations()
                self.verify_mail_idle(mail_executions)
            operation = self.api("PATCH", SQL_API + f"/instances/{SQL}", {"settings": {
                "activationPolicy": policy, "settingsVersion": value["settings"]["settingsVersion"],
            }})
            name = operation.get("name")
            require(isinstance(name, str) and re.fullmatch(r"[a-zA-Z0-9-]+", name), "Invalid Cloud SQL operation acknowledgement")
            def done():
                result = self.api("GET", SQL_API + "/operations/" + name)
                if result.get("status") != "DONE":
                    return False
                require(not result.get("error"), "Cloud SQL activation operation failed; inspect GCP and rerun")
                return True
            self.poll(done, 600, "Cloud SQL activation operation")
        self.wait_sql_operations()
        def ready():
            current = self.sql()
            require(current.get("state") in {"RUNNABLE", "MAINTENANCE"}, "Cloud SQL is in an unexpected state; operator action required")
            # SQL Admin reports RUNNABLE both for running and owner-stopped
            # instances. NEVER + completed operation is the stopped contract.
            return current["settings"]["activationPolicy"] == policy and current["state"] == "RUNNABLE"
        self.poll(ready, 300, "Cloud SQL readiness/state")

    @staticmethod
    def distribution(value):
        targets = {}
        for item in value.get("traffic", []):
            if item.get("percent", 0) > 0:
                target = tuple((key, item[key]) for key in ("type", "revision") if key in item)
                targets[target] = targets.get(target, 0) + item["percent"]
        return [dict((*target, ("percent", percent))) for target, percent in sorted(targets.items())]

    @staticmethod
    def disabled(value):
        scaling = value.get("scaling", {})
        return (scaling.get("scalingMode") == "MANUAL" and scaling.get("manualInstanceCount", 0) == 0
                and not any(item.get("tag") for key in ("traffic", "trafficStatuses") for item in value.get(key, [])))

    @staticmethod
    def scaling_limits_match(before, after, enabled):
        owned = {"scalingMode", "manualInstanceCount"}
        old = {k: v for k, v in before.items() if k not in owned}
        new = {k: v for k, v in after.items() if k not in owned}
        if old == new:
            return True

        # Staging sets its 0/2 bounds on the revision. Cloud Run can report a
        # service maximum only in automatic mode, omitting it in MANUAL/0.
        # Accept that representation change only across the requested switch.
        manual, automatic = (before, after) if enabled else (after, before)
        count = manual.get("manualInstanceCount", 0)
        if (manual.get("scalingMode") != "MANUAL" or type(count) is not int or count != 0
                or automatic.get("scalingMode", "AUTOMATIC") != "AUTOMATIC"
                or automatic.get("manualInstanceCount") is not None
                or "maxInstanceCount" in manual):
            return False
        auto_limits, manual_limits = (new, old) if enabled else (old, new)
        maximum = auto_limits.get("maxInstanceCount")
        # A lower service cap would constrain even a single serving revision.
        return (type(maximum) is int and maximum >= REVISION_MAX_INSTANCES
                and auto_limits == {**manual_limits, "maxInstanceCount": maximum})

    def scale(self, service, enabled):
        before = self.poll(lambda: self.settled(service, allow_failed=True), 300, "Cloud Run reconciliation")
        scaling = before.get("scaling", {})
        desired = "AUTOMATIC" if enabled else "MANUAL"
        tags = any(item.get("tag") for key in ("traffic", "trafficStatuses") for item in before.get(key, []))
        require(not enabled or not tags, "Traffic tags remain; run Staging OFF to clean abandoned candidates before ON")
        manual_count = None if enabled else 0
        if (scaling.get("scalingMode", "AUTOMATIC") != desired
                or (enabled and scaling.get("manualInstanceCount") is not None)
                or (not enabled and (tags or scaling.get("manualInstanceCount", 0) != 0))):
            body = {"name": before["name"], "etag": before["etag"], "scaling": {
                # The Admin API clears the manual count with JSON null when
                # returning to automatic scaling; zero means manual shutdown.
                "scalingMode": desired, "manualInstanceCount": manual_count,
            }}
            mask = "scaling.scalingMode,scaling.manualInstanceCount"
            if not enabled and tags:
                body["traffic"] = self.distribution(before)
                mask += ",traffic"
            self.api("PATCH", self.service_url(service) + "?" + urlencode({"updateMask": mask}), body)
        def applied():
            after = self.settled(service, allow_failed=not enabled)
            if not after:
                return False
            require(after.get("template") == before.get("template") and self.distribution(after) == self.distribution(before),
                    "Cloud Run template/image or traffic distribution changed unexpectedly; operator reconciliation required")
            require(self.scaling_limits_match(scaling, after.get("scaling", {}), enabled),
                    "Cloud Run scaling limits changed unexpectedly")
            return (after.get("scaling", {}).get("scalingMode", "AUTOMATIC") == "AUTOMATIC"
                    and after.get("scaling", {}).get("manualInstanceCount") is None) if enabled else self.disabled(after)
        self.poll(applied, 300, "Cloud Run scaling/tag propagation")

    def preflight(self):
        project = self.api("GET", f"https://cloudresourcemanager.googleapis.com/v1/projects/{PROJECT}")
        require(project.get("projectId") == PROJECT and project.get("projectNumber") == NUMBER
                and project.get("lifecycleState") == "ACTIVE", "Unexpected GCP project")
        self.sql()
        services = {name: self.poll(lambda name=name: self.settled(name, allow_failed=True), 300, "Cloud Run reconciliation") for name in SERVICES}
        for name, value in services.items():
            template = value.get("template", {})
            require(template.get("serviceAccount") == f"offertrack-stg-{name}@{PROJECT}.iam.gserviceaccount.com", "Unexpected Cloud Run service identity")
            containers = template.get("containers", [])
            component = {"ai": "ai-service", "core": "core-api", "web": "web"}[name]
            require(len(containers) == 1 and re.fullmatch(
                rf"{REGION}-docker.pkg.dev/{PROJECT}/offertrack/{component}@sha256:[0-9a-f]{{64}}", containers[0].get("image", "")), "Cloud Run must retain an immutable staging image")
            require(template.get("scaling", {}).get("maxInstanceCount") == REVISION_MAX_INSTANCES
                    and template.get("scaling", {}).get("minInstanceCount", 0) == 0, "Cloud Run revision scaling differs from Terraform contract")
            require(template.get("timeout") == ("30s" if name == "web" else "60s"), "Cloud Run timeout differs from Terraform drain contract")
            if name in {"core", "web"}:
                require(value.get("ingress") == "INGRESS_TRAFFIC_INTERNAL_LOAD_BALANCER"
                        and value.get("defaultUriDisabled") is True and value.get("invokerIamDisabled") is True,
                        "Browser service ingress differs from Terraform security contract")
            else:
                require(not value.get("invokerIamDisabled", False) and template.get("vpcAccess", {}).get("egress") == "ALL_TRAFFIC",
                        "AI IAM or egress differs from Terraform security contract")
            if name == "core":
                require(template.get("vpcAccess", {}).get("egress") == "PRIVATE_RANGES_ONLY", "Core VPC differs from Terraform security contract")
                self.core_environment(containers[0])
            require(sum(item.get("percent", 0) for item in value.get("traffic", [])) == 100, "Cloud Run traffic distribution is invalid")
        return services

    def core_environment(self, container):
        env = {entry["name"]: entry for entry in container.get("env", [])}
        for key, expected in {
            "APP_CORE_URL": f"https://api.staging.{self.domain}", "APP_WEB_URL": f"https://staging.{self.domain}",
            "CORS_ALLOWED_ORIGINS": f"https://staging.{self.domain}",
            "GOOGLE_REDIRECT_URI": f"https://api.staging.{self.domain}/login/oauth2/code/google",
            "AUTH_COOKIE_SAME_SITE": "Lax", "AUTH_COOKIE_DOMAIN": "", "AUTH_COOKIE_SECURE": "true",
            "JWT_ACCESS_TOKEN_TTL": "15m", "AUTH_SESSION_INACTIVITY_TTL": "7d", "AUTH_SESSION_ABSOLUTE_TTL": "30d",
            "AUTH_SESSION_MAX_ACTIVE": "10", "AI_SERVICE_AUTH_MODE": "google-id-token", "SPRING_FLYWAY_ENABLED": "false",
            "RATE_LIMIT_FAIL_OPEN": "false", "SPRING_PROFILES_ACTIVE": "staging",
        }.items():
            require(key in env and env[key].get("value", "") == expected, "Core runtime differs from Terraform auth/security contract")
        pin = env.get("DEPENDENCY_HEALTH_KEY", {}).get("valueSource", {}).get("secretKeyRef", {})
        require(pin.get("secret") in {"offertrack-stg-dependency-health-key", f"projects/{PROJECT}/secrets/offertrack-stg-dependency-health-key"}
                and bool(re.fullmatch(r"[1-9][0-9]*", pin.get("version", ""))), "Core dependency-health secret pin is invalid")
        return pin["version"]

    def verify_off(self):
        self.verify_mail_idle()
        self.mail_status = "paused and idle"
        for name in SERVICES:
            value = self.poll(lambda name=name: self.settled(name, allow_failed=True), 300, "disabled Cloud Run reconciliation")
            require(self.disabled(value), "OFF state is inconsistent: Cloud Run is enabled or still tagged; run Staging OFF")
        self.wait_sql_operations()
        sql = self.sql()
        require(sql["state"] == "RUNNABLE" and sql["settings"]["activationPolicy"] == "NEVER", "OFF state is inconsistent: Cloud SQL is not owner-stopped; run Staging OFF")

    def active(self, minutes=0):
        require(self.state["state"] == "on", "Staging is OFF or incomplete; run Staging ON, then retry deployment")
        require(instant(self.state["expires_at"]) - self.now() >= timedelta(minutes=minutes),
                f"Activation lease has less than {minutes} minutes remaining; explicitly renew with Staging ON before deployment")
        self.verify_active_runtime()

    def verify_active_runtime(self):
        sql = self.sql()
        require(sql["state"] == "RUNNABLE" and sql["settings"]["activationPolicy"] == "ALWAYS", "Cloud SQL is not running; run Staging ON to reconcile")
        self.wait_sql_operations()
        for name in SERVICES:
            value = self.poll(lambda name=name: self.settled(name), 300, "serving Cloud Run reconciliation")
            require(value.get("scaling", {}).get("scalingMode", "AUTOMATIC") == "AUTOMATIC", "Cloud Run is disabled; run Staging ON to reconcile")

    def health(self):
        ai_token = os.environ.get("AI_ID_TOKEN", "").strip()
        require(bool(ai_token), "AI_ID_TOKEN is required for authenticated AI health")
        checks = [
            (f"https://offertrack-stg-ai-{NUMBER}.{REGION}.run.app/health", ai_token, None, "ok"),
            (f"https://api.staging.{self.domain}/actuator/health/readiness", None, None, "UP"),
        ]
        for url, token, _, expected in checks:
            def healthy(url=url, token=token, expected=expected):
                try:
                    result = self.http.request("GET", url, token=token)
                except ApiFailure as error:
                    if error.status in {429, 500, 502, 503, 504}:
                        return False
                    raise
                return result.get("status") == expected
            self.poll(healthy, 180, "application health")
        core = self.service("core")
        # Read the exact serving revision, not an abandoned candidate's secret pin.
        revisions = {item.get("revision") for item in core.get("trafficStatuses", []) if item.get("percent", 0) > 0}
        require(bool(revisions), "No serving Core revision was reported")
        pins = set()
        for revision in revisions:
            config = self.revision("core", revision)
            pins.add(self.core_environment(config["containers"][0]))
        require(len(pins) == 1, "Serving Core revisions have different health-secret pins; reconcile through Terraform")
        secret = self.api("GET", f"https://secretmanager.googleapis.com/v1/projects/{PROJECT}/secrets/offertrack-stg-dependency-health-key/versions/{pins.pop()}:access")
        try:
            key = base64.b64decode(secret["payload"]["data"], validate=True).decode()
        except (KeyError, ValueError, UnicodeError):
            raise Failure("Invalid dependency-health credential payload") from None
        require(bool(key) and not any(c in key for c in "\r\n"), "Invalid dependency-health credential")
        # Credential travels in memory through a request header, never argv/files/logs.
        self.dependency_health(key)
        edge = self.api("GET", f"https://compute.googleapis.com/compute/v1/projects/{PROJECT}/global/urlMaps/offertrack-stg-browser")
        matchers = edge.get("pathMatchers", [])
        require(edge.get("name") == "offertrack-stg-browser" and {matcher.get("name") for matcher in matchers} == {"core", "web"},
                "Browser edge differs from Terraform maintenance contract")
        maintenance_flags = []
        for matcher in matchers:
            rules = [rule for rule in matcher.get("routeRules", []) if rule.get("priority") == 1000]
            if rules:
                abort = rules[0].get("routeAction", {}).get("faultInjectionPolicy", {}).get("abort", {})
                require(len(rules) == 1 and abort.get("httpStatus") == 503 and abort.get("percentage") == 100,
                        "Browser edge maintenance rule is inconsistent")
            maintenance_flags.append(bool(rules))
        require(len(set(maintenance_flags)) == 1, "Browser services disagree on maintenance; reconcile through Terraform")
        maintenance = maintenance_flags[0]
        self.maintenance = maintenance
        print("staging-lifecycle: auth_maintenance_enabled=" + str(maintenance).lower())
        if maintenance:
            print("staging-lifecycle: operator action required: use the Terraform-controlled auth-security rollout before reopening application traffic")

    def dependency_health(self, key):
        # Keep custom header support at the same HTTP boundary as every other check.
        url = f"https://api.staging.{self.domain}/actuator/health/dependencies"
        self.poll(lambda: self.http.health(url, {"X-Dependency-Health-Key": key}, "UP"), 180, "authenticated dependency health")
        self.poll(lambda: self.http.health(f"https://staging.{self.domain}/login", {}, None), 180, "Web readiness")

    def on(self, hours, renew):
        services = self.preflight()
        require(not any(item.get("tag") for value in services.values() for key in ("traffic", "trafficStatuses")
                        for item in value.get(key, [])), "Traffic tags remain; run Staging OFF to clean abandoned candidates before ON")
        self.no_migrations()
        schedule, release_matches = self.reconcile_mail_observation()
        if not release_matches or self.state["state"] != "on":
            # A legacy seed or interrupted release may start infrastructure
            # under maintenance, but cannot enable message delivery.
            if schedule["state"] != "PAUSED" or self.mail_idle() is None:
                self.pause_mail()
            else:
                self.verify_mail_idle()
        current = self.now()
        if self.state["state"] == "off" or self.state["expires_at"] is None or renew:
            self.phase_start("lease")
            self.save(state="activating", activated_at=stamp(current), expires_at=stamp(current + timedelta(hours=hours)))
        else:
            require(instant(self.state["expires_at"]) > current, "Activation lease expired; run OFF or explicitly renew with Staging ON")
            self.save(state="activating")
        self.phase_start("sql-start")
        self.set_sql("ALWAYS")
        for name in SERVICES:
            self.phase_start("enable-" + name)
            self.scale(name, True)
        self.phase_start("health")
        try:
            self.health()
            require(instant(self.state["expires_at"]) > self.now(), "Lease expired during activation; run Staging OFF")
            self.phase_start("mail-ready")
            if release_matches and self.mail_release_matches():
                self.mail_release_snapshot()
                self.resume_mail()
            else:
                self.verify_mail_idle()
                require(self.maintenance is True, "Mail-aware deployment required before activation outside maintenance")
                self.save(mail_release=None)
                self.mail_status = "paused; successful mail-aware deployment required"
                print("staging-lifecycle: infrastructure healthy; mail release pending")
            self.save(state="on", phase="ready")
        except (Exception, KeyboardInterrupt):
            self.pause_mail_after_failure()
            raise

    def off(self):
        services = self.preflight()
        self.no_migrations()
        # Existing revisions can have an older request timeout than the latest
        # template. Include every serving/tagged revision in the drain bound.
        drain_seconds = 0
        for name, value in services.items():
            revisions = {item.get("revision") for item in value.get("trafficStatuses", [])
                         if item.get("percent", 0) > 0 or item.get("tag")}
            require(bool(revisions), "Cloud Run reported no traffic revisions; shutdown requires operator reconciliation")
            for revision in revisions:
                timeout = self.revision(name, revision).get("timeout", "")
                require(bool(re.fullmatch(r"[1-9][0-9]*s", timeout)) and int(timeout[:-1]) <= 3600,
                        "Cloud Run revision request timeout is invalid")
                drain_seconds = max(drain_seconds, int(timeout[:-1]) + 10)
        # Preserve any existing activation lease through failures. OFF/bootstrap
        # never invents one; an interrupted shutdown always resumes regardless
        # of expiration, and a later first ON can establish its normal lease.
        self.save(state="stopping")
        self.phase_start("mail-pause")
        mail_executions = self.pause_mail()
        for name in reversed(SERVICES):
            self.phase_start("disable-" + name)
            self.scale(name, False)
        self.phase_start("drain")
        # Wait the longest effective request deadline plus the platform's 10s
        # termination grace, verifying zero/tags each poll.
        deadline = self.monotonic() + drain_seconds
        def drained():
            for name in SERVICES:
                value = self.settled(name, allow_failed=True)
                require(value is not None and self.disabled(value), "Service changed while draining; SQL remains running")
            return self.monotonic() >= deadline
        self.poll(drained, drain_seconds + 5, "in-flight request drain")
        self.no_migrations()
        self.verify_mail_idle(mail_executions)
        self.phase_start("sql-stop")
        self.set_sql("NEVER", mail_executions)
        self.phase_start("verify-off")
        self.verify_off()
        self.save(state="off", activated_at=None, expires_at=None, phase="ready")

    def expire_locked(self):
        state = self.state["state"]
        if state == "off":
            self.phase = "verify-off"
            self.verify_off()
            return "off"
        if state != "stopping":
            expiry = instant(self.state["expires_at"])
            if expiry > self.now():
                self.preflight()
                if expiry > self.now():
                    require(state == "on", "Interrupted activation has an unexpired lease; rerun ON to reconcile, or OFF")
                    self.verify_active_runtime()
                    self.verify_mail_active()
                    if expiry > self.now():
                        return "unexpired"
        self.off()
        return "off"

    def execute(self, operation, hours=8, renew=False, initialize=False):
        require(operation in {"on", "off", "expire"}, "Unsupported lifecycle operation")
        require(type(hours) is int and 1 <= hours <= 20, "Activation duration must be an integer from 1 to 20 hours")
        require(not renew or operation == "on", "Explicit renewal is supported only for ON")
        if initialize:
            require(operation == "off", "Initialization is supported only for explicit OFF")
            try:
                self.store.read()
            except MissingState:
                # Creating only metadata does not assert the resources are OFF.
                self.preflight()
                self.no_migrations()
                self.store.write({"version": 1, "project": PROJECT, "region": REGION, "state": "stopping",
                                  "activated_at": None, "expires_at": None,
                                  "updated_at": stamp(self.now()), "phase": "validate", "lock": None}, "0")
        if operation == "expire":
            self.state, self.generation = self.store.read()
            self.verified_expiry = self.state["expires_at"]
            if self.state["state"] == "off" and self.state["lock"] is None:
                self.phase = "verify-off"
                self.verify_off()
                print("staging-lifecycle: state=off; no changes")
                return "off"
        self.acquire(operation)
        operation_failed = True
        try:
            if operation == "on":
                self.on(hours, renew)
                result = "on"
            elif operation == "off":
                self.off()
                result = "off"
            else:
                result = self.expire_locked()
            operation_failed = False
        finally:
            self.cleanup_lock(operation_failed=operation_failed)
        if result in {"on", "unexpired"} and instant(self.verified_expiry) <= self.now():
            # Another attempt may already own the lock. Only report the deadline we observed.
            self.phase = "publish-result"
            raise Failure("Observed lease deadline passed before publishing the result. Reconcile staging through the lifecycle workflow.")
        if result == "on":
            print(f"staging-lifecycle: state=on expires_at={self.state['expires_at']}")
        elif result == "off":
            print("staging-lifecycle: state=off")
        else:
            print(f"staging-lifecycle: lease unexpired expires_at={self.state['expires_at']}; no resource changes")
        return result


def failure_phase(lifecycle):
    phase = lifecycle.phase if lifecycle else "validate"
    return phase if phase in PHASES | {"release-lock", "publish-result"} else "unknown"


def write_summary(operation, result=None, lifecycle=None, *, failed=False):
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if not path or operation not in {"on", "off", "expire"}:
        return
    outcomes = {"on": "ON verified after health checks", "off": "OFF verified",
                "unexpired": "Unexpired lease verified; runtime unchanged"}
    lines = ["## Staging lifecycle", "", f"- Operation: {operation}"]
    if failed:
        lines.append(f"- Failure phase: {failure_phase(lifecycle)}")
    else:
        lines.append(f"- Outcome: {outcomes.get(result, 'incomplete; no verified outcome')}")
    if lifecycle and lifecycle.lock_release_failed:
        lines.append(f"- Warning: {LOCK_RELEASE_WARNING}")
    if lifecycle and lifecycle.verified_expiry:
        label = "Last confirmed lease expiry (UTC)" if failed else "Lease expiry (UTC)"
        lines.append(f"- {label}: {stamp(instant(lifecycle.verified_expiry))}")
    if lifecycle and type(lifecycle.maintenance) is bool:
        lines.append(f"- Observed maintenance: {'enabled' if lifecycle.maintenance else 'disabled'}")
    if lifecycle and lifecycle.mail_status:
        lines.append(f"- Auth mail: {lifecycle.mail_status}")
    try:
        with open(path, "w", encoding="utf-8") as summary:
            summary.write("\n".join(lines) + "\n")
    except (OSError, ValueError):
        print("staging-lifecycle: could not write job summary", file=sys.stderr)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("operation", choices=("on", "off", "expire", "deploy-acquire", "deploy-check",
                                              "deploy-pause", "deploy-complete", "deploy-release"))
    parser.add_argument("--hours", type=int, default=8)
    parser.add_argument("--renew", action="store_true")
    parser.add_argument("--initialize", action="store_true")
    args = parser.parse_args()
    owner = {"run_id": os.environ.get("GITHUB_RUN_ID", ""), "attempt": os.environ.get("GITHUB_RUN_ATTEMPT", "")}
    lifecycle = None
    result = None
    write_summary(args.operation)
    try:
        require(os.environ.get("GITHUB_REPOSITORY") == REPO and os.environ.get("GITHUB_REF") == "refs/heads/main",
                "Lifecycle automation requires the trusted repository and main branch")
        require(all(re.fullmatch(r"[1-9][0-9]*", value) for value in owner.values()), "A GitHub workflow run/attempt is required")
        lifecycle = Lifecycle(Http(), access_token(), os.environ.get("STAGING_BASE_DOMAIN", ""), owner)
        if args.operation == "deploy-acquire":
            lifecycle.acquire("deploy")
            try:
                lifecycle.preflight()
                lifecycle.active(minutes=70)
                lifecycle.no_migrations()
                lifecycle.check_schedule(lifecycle.schedule())
                lifecycle.mail_job()
                lifecycle.phase_start("deploy")
            except BaseException:
                lifecycle.cleanup_lock(operation_failed=True)
                raise
        elif args.operation in {"deploy-release", "deploy-check", "deploy-pause", "deploy-complete"}:
            lifecycle.state, lifecycle.generation = lifecycle.store.read()
            require(lifecycle.state["lock"] == dict(owner, operation="deploy"), "Deployment does not own the lifecycle lock")
            lifecycle.locked = True
            if args.operation == "deploy-release":
                lifecycle.cleanup_lock(operation_failed=False)
            elif args.operation == "deploy-pause":
                lifecycle.deploy_pause()
            elif args.operation == "deploy-complete":
                lifecycle.deploy_complete(os.environ)
            else:
                lifecycle.active(minutes=20)
                require(lifecycle.state["phase"] == "deploy-mail-paused", "Mail rollout is not fenced")
                lifecycle.verify_mail_idle()
        else:
            result = lifecycle.execute(args.operation, args.hours, args.renew, args.initialize)
    except Exception as error:
        # Only application-owned Failure text is safe to log; never repr API data.
        detail = str(error) if isinstance(error, Failure) else "Malformed API/state response; inspect control-plane status and rerun to reconcile"
        print(f"staging-lifecycle: failed phase={failure_phase(lifecycle)}: {detail}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print(f"staging-lifecycle: interrupted phase={failure_phase(lifecycle)}; verify state and retry after the attempt completes", file=sys.stderr)
        return 130
    finally:
        write_summary(args.operation, result, lifecycle, failed=result is None)
    return 0


if __name__ == "__main__":
    sys.exit(main())
