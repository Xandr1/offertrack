#!/usr/bin/env python3
"""On-demand staging with field-masked scaling, SQL activation and mail schedule control.

All cloud I/O goes through Http.request; no SDK or third-party dependencies.
GCS generations fence every state/lock update. GitHub proves abandoned lock owners
terminal before recovery; elapsed wall time alone never permits stealing a lock.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import re
import sys
import time
import uuid
from datetime import UTC, datetime, timedelta
from urllib.parse import urlencode

from cloud import ApiFailure, Failure, Http, access_token, require
from maintenance import BrowserEdge, OPERATION_NAME

PROJECT = "offertrack-staging"
NUMBER = "765846644391"
REGION = "europe-central2"
SQL = "offertrack-stg-postgres"
JOB = "offertrack-stg-migrate"
MAIL_JOB = "offertrack-stg-auth-mail"
BUCKET = "offertrack-staging-lifecycle-765846644391"
OBJECT = "lifecycle.json"
REPO = "Xandr1/offertrack"
INFRA = f"offertrack-stg-infra@{PROJECT}.iam.gserviceaccount.com"
PARENT = f"projects/{PROJECT}/locations/{REGION}"
RUN = "https://run.googleapis.com/v2/"
SCHEDULE_NAME = PARENT + "/jobs/" + MAIL_JOB
MAIL_URL = RUN + SCHEDULE_NAME
SCHEDULE_URL = "https://cloudscheduler.googleapis.com/v1/" + SCHEDULE_NAME
MAIL_INVOKER = f"offertrack-stg-mail-invoker@{PROJECT}.iam.gserviceaccount.com"
MAIL_DISPATCH_GRACE_SECONDS = 120
SQL_PENDING_SECONDS = 1200
SQL_ACTIVATION_SECONDS = 1200
RUN_OPERATION = rf"projects/(?:{PROJECT}|{NUMBER})/locations/{REGION}/operations/([a-zA-Z0-9_-]{{1,128}})"
SQL_API = f"https://sqladmin.googleapis.com/v1/projects/{PROJECT}"
SERVICES = ("ai", "core", "web")
REVISION_MAX_INSTANCES = 2
STATES = {"off", "on", "activating", "stopping"}
# Retain earlier v1 phase values so interrupted operations remain recoverable.
PHASES = {"validate", "lease", "sql-start", "enable-ai", "enable-core", "enable-web",
          "health", "disable-web", "disable-core", "disable-ai", "drain", "sql-stop",
          "verify-off", "ready", "deploy", "mail-pause", "mail-ready",
          "deploy-mail-paused", "deploy-mail-ready", "deploy-maintenance", "deploy-reopen"}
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


class MissingState(Failure):
    pass


class MailStatusUnavailable(Failure):
    pass


def validate_state(state, now=None):
    fields = {
        "version", "project", "region", "state", "expires_at", "activated_at",
        "updated_at", "phase", "lock",
    }
    optional = {"mail_release", "run_writes", "edge_write", "drain_seconds", "drain_until"}
    require(isinstance(state, dict) and fields <= set(state) <= fields | optional,
            "Lifecycle state is missing or malformed; use the documented recovery procedure")
    require(type(state["version"]) is int and state["version"] == 1 and state["project"] == PROJECT and state["region"] == REGION,
            "Lifecycle state targets an unexpected environment")
    require(state["state"] in STATES and state["phase"] in PHASES, "Invalid lifecycle state or phase")
    instant(state["updated_at"])
    edge = state.get("edge_write")
    if edge is not None:
        require(isinstance(edge, dict) and set(edge) == {"intent", "request_id", "operation"}
                and edge["intent"] in ("close", "reopen")
                and isinstance(edge["request_id"], str)
                and re.fullmatch(r"[a-f0-9]{8}-[a-f0-9]{4}-4[a-f0-9]{3}-[89ab][a-f0-9]{3}-[a-f0-9]{12}", edge["request_id"])
                and (edge["operation"] is None or (isinstance(edge["operation"], str)
                                                  and re.fullmatch(OPERATION_NAME, edge["operation"]))),
                "Invalid pending URL map write")
    writes = state.get("run_writes", {})
    require(isinstance(writes, dict) and set(writes) <= set(SERVICES), "Invalid outstanding services")
    for write in writes.values():
        require(isinstance(write, dict) and set(write) == {"operation", "generation", "invariant", "enabled", "scaling", "failure"}
                and (write["operation"] is None or (isinstance(write["operation"], str) and re.fullmatch(RUN_OPERATION, write["operation"])))
                and isinstance(write["generation"], str) and re.fullmatch(r"[1-9]\d*", write["generation"])
                and all(isinstance(item, str) and re.fullmatch(r"[0-9a-f]{64}", item)
                        for item in (write["invariant"], write["failure"]))
                and type(write["enabled"]) is bool and isinstance(write["scaling"], dict)
                and set(write["scaling"]) <= {"scalingMode", "minInstanceCount", "maxInstanceCount", "manualInstanceCount"},
                "Invalid pending Cloud Run write")
    require(type(state.get("drain_seconds", 0)) is int and 0 <= state.get("drain_seconds", 0) <= 3610,
            "Invalid shutdown drain duration")
    if state.get("drain_until") is not None:
        instant(state["drain_until"])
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
    if isinstance(lock, dict) and lock.get("operation") == "terraform":
        require(set(lock) - {"recovery"} == {"operation", "identity", "id"} and lock["identity"] == INFRA
                and isinstance(lock["id"], str) and re.fullmatch(r"[a-f0-9]{32}", lock["id"]),
                "Malformed Terraform lock owner")
        if "recovery" in lock:
            proof = lock["recovery"]
            require(isinstance(proof, dict) and set(proof) == {"original", "approved", "generation"}
                    and type(proof["generation"]) is int and proof["generation"] > 0
                    and all(isinstance(proof[k], str) and re.fullmatch(r"[0-9a-f]{64}", proof[k])
                            for k in ("original", "approved")), "Malformed Core recovery reservation")
    elif lock is not None:
        require(isinstance(lock, dict) and set(lock) == {"run_id", "attempt", "operation"}, "Malformed lifecycle lock")
        require(all(isinstance(lock[key], str) and re.fullmatch(r"[1-9][0-9]*", lock[key])
                    for key in ("run_id", "attempt")), "Malformed lifecycle lock owner")
        require(lock["operation"] in {"on", "off", "expire", "deploy"}, "Malformed lifecycle lock operation")
    release = state.get("mail_release")
    if release is not None:
        release_fields = {"core", "job_generation", "job_uid"}
        require(isinstance(release, dict) and set(release) in (release_fields, release_fields | {"ai", "web"}),
                "Malformed mail release metadata")
        require(isinstance(release["core"], str) and re.fullmatch(r"offertrack-stg-core-[a-z0-9-]+", release["core"]),
                "Malformed mail release revision")
        require(isinstance(release["job_generation"], str) and re.fullmatch(r"[1-9][0-9]*", release["job_generation"])
                and isinstance(release["job_uid"], str) and re.fullmatch(r"[0-9a-f-]{36}", release["job_uid"]),
                "Malformed mail release job identity")
        # Preserve the verified producer/job pair in earlier v1 metadata.
        if "ai" in release:
            state = {**state, "mail_release": {key: release[key] for key in release_fields}}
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
        self.edge = BrowserEdge(self, PROJECT, "offertrack-stg",
                                {"web": f"staging.{domain}", "core": f"api.staging.{domain}"})
        self.state, self.generation = None, None
        self.locked = False
        self.phase = "validate"
        self.verified_expiry = None
        self.maintenance = None
        self.mail_status = None
        self.lock_release_failed = False
        self.deadline = monotonic() + 37 * 60
        self.disabled_services = {}

    def budget(self, seconds=0):
        require(self.monotonic() + seconds < self.deadline,
                "Workflow time budget exhausted; cleanup reserved, rerun to reconcile")

    def api(self, method, url, body=None):
        self.budget()
        return self.http.request(method, url, token=self.token, body=body)

    def poll(self, check, seconds, description, *, interval=5):
        deadline = min(self.monotonic() + seconds, self.deadline)
        while True:
            self.budget()
            value = check()
            if value:
                return value
            remaining = deadline - self.monotonic()
            require(remaining > 0, f"Timed out during {description}; rerun ON/OFF to reconcile")
            self.pause(min(interval, remaining))

    def save(self, **changes):
        self.persist({**self.state, **changes, "updated_at": stamp(self.now())}, self.generation)

    def persist(self, candidate, generation):
        # Restore the original v1 shape once the edge is reconciled.
        if candidate.get("edge_write") is None:
            candidate.pop("edge_write", None)
        # Cleanup must use the last acknowledged snapshot after an uncertain write.
        generation = self.store.write(candidate, generation)
        self.state, self.generation, self.verified_expiry = candidate, generation, candidate["expires_at"]
        return generation

    def phase_start(self, phase):
        self.phase = phase
        self.save(phase=phase)
        print(f"staging-lifecycle: phase={phase}", flush=True)

    def acquire(self, operation, *, expected_generation=None):
        self.state, self.generation = self.store.read()
        require(expected_generation is None or self.generation == expected_generation,
                "Staging changed during review; discard the plan and replan")
        self.verified_expiry = self.state["expires_at"]
        lock = self.state["lock"]
        if lock:
            require(lock["operation"] != "terraform", "Terraform owns staging; use the documented operator recovery procedure")
            require(operation != "terraform", "GitHub owns staging; let the owning workflow finish or reconcile through GitHub")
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

    def release(self, **changes):
        if self.locked:
            self.save(lock=None, **changes)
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
        require(value.get("template", {}).get("serviceAccount") == f"offertrack-stg-{service}@{PROJECT}.iam.gserviceaccount.com",
                "Unexpected Cloud Run service identity")
        return value

    def revision(self, service, name):
        require(isinstance(name, str), "Cloud Run revision identity is missing")
        service_name = "offertrack-stg-" + service
        prefix = f"{PARENT}/services/{service_name}/revisions/"
        if re.fullmatch(service_name + r"-[a-z0-9-]+", name):
            name = prefix + name
        require(bool(re.fullmatch(re.escape(prefix + service_name) + r"-[a-z0-9-]+", name)), "Unexpected Cloud Run revision identity")
        value = self.api("GET", RUN + name)
        require(value.get("name") == name and not value.get("deleteTime"), "Unexpected Cloud Run revision")
        return value

    def settled(self, service, allow_failed=False):
        value = self.service(service)
        return value if self.reconciled(value, allow_failed) else None

    @staticmethod
    def reconciled(value, allow_failed=False):
        if (value.get("reconciling") or not re.fullmatch(r"[1-9]\d*", str(value.get("generation")))
                or str(value["generation"]) != str(value.get("observedGeneration"))):
            return False
        status = value.get("terminalCondition", {}).get("state")
        require(status == "CONDITION_SUCCEEDED" or (allow_failed and status == "CONDITION_FAILED"),
                "Cloud Run reconciliation failed; inspect GCP and rerun to reconcile")
        return True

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

    def executions_idle(self, url):
        prefix = url.removeprefix(RUN) + "/executions/"
        query = urlencode({"pageSize": 100, "fields": "nextPageToken,executions(name,completionTime,reconciling,runningCount)"})
        for execution in self.pages(url + "/executions?" + query, "executions"):
            require(isinstance(execution.get("name"), str) and execution["name"].startswith(prefix),
                    "Unexpected job execution")
            if (not self.completed(execution) or execution.get("reconciling", False) is not False
                    or type(execution.get("runningCount", 0)) is not int or execution.get("runningCount", 0)):
                return False
        return True

    @staticmethod
    def completed(execution):
        try:
            return datetime.fromisoformat(execution["completionTime"]).tzinfo is not None
        except (KeyError, TypeError, ValueError):
            return False

    def no_migrations(self):
        url = RUN + PARENT + f"/jobs/{JOB}"
        job = self.api("GET", url)
        require(job.get("name") == f"{PARENT}/jobs/{JOB}" and not job.get("deleteTime"), "Unexpected migration job")
        require(self.job_idle(url, job), "Active, pending or uncertain migration prevents lifecycle changes; wait for it to finish")
        return job

    def retry_mail_read(self, url):
        # A failed status read is inconclusive. Validate the returned resource separately.
        for attempt in range(3):
            try:
                return self.api("GET", url)
            except Failure as error:
                transient = not isinstance(error, ApiFailure) or error.status in {408, 429, 500, 502, 503, 504}
                if attempt == 2 or not transient:
                    raise MailStatusUnavailable(f"Mail status read unavailable. {error}") from None
                self.pause(5)

    def schedule(self, *, retry_read=False):
        value = self.retry_mail_read(SCHEDULE_URL) if retry_read else self.api("GET", SCHEDULE_URL)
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

    def set_mail_schedule(self, schedule, enabled):
        desired = "ENABLED" if enabled else "PAUSED"
        if enabled:
            self.check_schedule(schedule)
            require(instant(self.state["expires_at"]) > self.now(), "Lease expired before mail resume")
        if schedule["state"] != desired:
            schedule = self.api("POST", SCHEDULE_URL + (":resume" if enabled else ":pause"))
            require(schedule.get("name") == SCHEDULE_NAME and schedule.get("state") == desired,
                    "Mail schedule transition was not confirmed")
        if enabled:
            require(instant(self.state["expires_at"]) > self.now(), "Lease expired during mail resume")
        self.mail_status = "release verified; schedule enabled (inbox delivery unverified)" if enabled else "paused"

    def pause_mail(self):
        schedule = self.schedule()
        self.set_mail_schedule(schedule, False)
        # Acknowledge the pause even if the configured target or retry policy drifted.
        self.check_schedule(schedule)
        paused = self.schedule()
        require(paused["state"] == "PAUSED", "Mail pause was not observed")
        self.check_schedule(paused)

    def pause_mail_after_failure(self):
        # SQL stays available on these failure paths. Draining is required before
        # migration and shutdown, not to suspend a potentially stale release.
        deadline = self.deadline
        try:
            self.deadline = max(deadline, self.monotonic() + 65)
            self.set_mail_schedule(self.schedule(), False)
        except (Exception, KeyboardInterrupt):
            print("staging-lifecycle: mail pause could not be confirmed; reconcile before shutdown", file=sys.stderr)
        finally:
            self.deadline = deadline

    def mail_job(self, *, retry_read=False):
        job = self.retry_mail_read(MAIL_URL) if retry_read else self.api("GET", MAIL_URL)
        require(job.get("name") == SCHEDULE_NAME and not job.get("deleteTime"), "Unexpected mail job")
        return job

    def idle_mail_job(self):
        schedule = self.schedule()
        require(schedule["state"] == "PAUSED", "Mail schedule is enabled; SQL must remain available")
        self.check_schedule(schedule)
        job = self.mail_job()
        return job if self.job_idle(MAIL_URL, job) else None

    def job_idle(self, url, job):
        latest = job.get("latestCreatedExecution", {})
        count = job.get("executionCount", 0)
        require(type(count) is int and count >= 0 and isinstance(latest, dict),
                "Job execution accounting is malformed")
        # A dispatch can appear in the job before the execution list.
        if not self.job_ready(job) or (count and not latest) or (
                latest and (not latest.get("name") or not self.completed(latest)
                            or latest.get("completionStatus") not in {"EXECUTION_SUCCEEDED", "EXECUTION_FAILED", "EXECUTION_CANCELLED"})):
            return False
        # A newer execution may finish before an older one. Check all retained
        # executions, but fetch only status fields and stop at the first unfinished one.
        if not self.executions_idle(url):
            return False
        # Detect a new dispatch during the paginated read without retaining history.
        after = self.api("GET", url)
        return after == job

    def wait_jobs_idle(self):
        def idle():
            self.no_migrations()
            return self.idle_mail_job()
        self.poll(idle, 360, "mail execution drain", interval=15)
        self.mail_status = "paused and idle"

    def pause_and_drain(self):
        self.pause_mail()
        self.budget(MAIL_DISPATCH_GRACE_SECONDS)
        self.pause(MAIL_DISPATCH_GRACE_SECONDS)
        self.wait_jobs_idle()

    @staticmethod
    def job_ready(job):
        return (not job.get("reconciling") and bool(job.get("generation")) and str(job["generation"]) == str(job.get("observedGeneration"))
                and job.get("terminalCondition", {}).get("state") == "CONDITION_SUCCEEDED")

    @staticmethod
    def serving_core_revision(core):
        traffic = [item for item in core.get("trafficStatuses", []) if item.get("percent", 0) > 0]
        if len(traffic) == 1 and traffic[0]["percent"] == 100:
            return traffic[0].get("revision", "").rsplit("/", 1)[-1]
        return None

    def mail_release_matches(self, core, job):
        release = self.state.get("mail_release")
        return bool(release and self.job_ready(job) and release["core"] == self.serving_core_revision(core)
                    and release["job_uid"] == job.get("uid") and release["job_generation"] == str(job.get("generation")))

    def verify_mail_active(self, core):
        try:
            schedule = self.schedule(retry_read=True)
            self.check_schedule(schedule)
            verified = self.mail_release_matches(core, self.mail_job(retry_read=True))
            require((schedule["state"] == "ENABLED") == verified, "Mail schedule differs from the verified release; run Staging ON to reconcile")
            self.mail_status = "release verified; schedule enabled (inbox delivery unverified)" if verified else "paused; successful mail-aware deployment required"
            return verified
        except MailStatusUnavailable:
            self.mail_status = "status unavailable (schedule unchanged)"
            raise
        except Failure:
            self.pause_mail_after_failure()
            raise

    def check_edge_owner(self):
        state, generation = self.store.read()
        operation = "terraform" if self.owner.get("identity") == INFRA else "deploy"
        require(self.locked and generation == self.generation and state["lock"] == self.state["lock"] == dict(self.owner, operation=operation),
                "URL map lock or generation changed")

    def require_settled_edge(self):
        require(not self.state.get("edge_write"),
                "Unresolved URL map write. Recover through Deploy staging or guarded --recover-edge before activation")

    def write_edge(self, edge, enabled):
        # A previous terminal write stays fenced until its compensating close
        # replaces it in one generation-conditional save.
        previous = self.state.get("edge_write")
        self.check_edge_owner()
        if not enabled:
            self.require_settled_edge()
            require(self.state["lock"]["operation"] == "deploy", "Only deployment may reopen traffic")
        self.budget()
        write = dict(intent="close" if enabled else "reopen", request_id=str(uuid.uuid4()), operation=None)
        candidate = {**self.state, "edge_write": write, "updated_at": stamp(self.now())}
        acknowledged = None
        try:
            acknowledged = self.persist(candidate, self.generation)
            self.check_edge_owner()
            self.budget()
            if not enabled:
                self.require_active_lease(minutes=5)
        except (Exception, KeyboardInterrupt):
            # Only this execution knows PATCH hasn't started. A lost GCS
            # acknowledgement requires proving the entire attempted snapshot.
            current, generation = self.store.read()
            if current == candidate and (acknowledged is None or generation == acknowledged):
                self.persist({**current, "edge_write": previous, "updated_at": stamp(self.now())}, generation)
            raise
        try:
            name = self.edge.submit(edge, enabled, write["request_id"])
        except ApiFailure as error:
            if error.status in {400, 401, 403, 404, 412}:
                # Definitive rejection. A lost response or 5xx stays outstanding.
                self.save(edge_write=previous)
            raise
        write = dict(write, operation=name)
        self.save(edge_write=write)
        require(self.edge.wait(write), "URL map update failed. Reconcile before continuing")

    def confirm_closed(self, owner, *, offline=False):
        require(owner, "Missing browser maintenance")
        self.edge.verify(owner, offline=offline)
        self.check_edge_owner()
        if self.state.get("edge_write"):
            self.save(edge_write=None)

    def recover_edge(self):
        """Finish a prior operation. Recovery may close the edge, never reopen it."""
        self.check_edge_owner()
        write = self.state.get("edge_write")
        require(write, "No pending URL map write")
        offline = self.state["state"] == "off"
        if offline:
            self.verify_off()
        if not write["operation"] and self.owner.get("identity") == INFRA:
            write = dict(write, operation=self.edge.find_operation(write["request_id"]))
            self.save(edge_write=write)
        succeeded = self.edge.wait(write)
        edge, owner = self.edge.read()
        if succeeded:
            require(owner == "manual" or bool(owner) == (write["intent"] == "close"),
                    "URL map does not yet match the completed operation. Retry recovery")
        else:
            print("staging-lifecycle: prior URL map operation failed. Checking maintenance")
        if owner is None:
            self.write_edge(edge, True)
            owner = "deployment"
        self.confirm_closed(owner, offline=offline)

    def deploy_maintenance(self):
        self.phase = "deploy-maintenance"
        self.require_settled_edge()
        require(self.state["phase"] == "deploy", "Deployment preparation is incomplete")
        self.require_active_lease(minutes=20)
        self.budget(180)
        edge, owner = self.edge.read()
        if owner is None:
            self.write_edge(edge, True)
            owner = "deployment"
        self.confirm_closed(owner)
        self.require_active_lease(minutes=20)
        self.phase_start("deploy-maintenance")
        print(f"staging-lifecycle: verified {owner} maintenance")

    def deploy_check(self):
        self.require_settled_edge()
        self.active(minutes=20)
        require(self.state["phase"] == "deploy-maintenance" and self.maintenance_enabled(),
                "Verified maintenance required before migration")
        self.no_migrations()
        self.phase = "mail-pause"
        self.pause_and_drain()
        self.require_active_lease(minutes=20)
        # Fence before returning to the migration step. If drain fails, the
        # previous compatible release can still be recovered with ON.
        self.phase = "deploy-mail-paused"
        self.save(mail_release=None, phase=self.phase)

    def verify_mail_job(self, job, core_revision, image):
        # Verify the sender once, after migration and the existing staging smoke.
        # Its UID/generation and the immutable serving Core revision fence later ONs.
        template = job["template"]
        task = template["template"]
        containers = task["containers"]
        require(template.get("taskCount", 1) == 1 and template.get("parallelism", 1) == 1
                and task.get("maxRetries", 0) == 0 and task.get("timeout") == "110s"
                and task.get("serviceAccount") == f"offertrack-stg-auth-mail@{PROJECT}.iam.gserviceaccount.com"
                and task.get("vpcAccess", {}).get("egress") == "PRIVATE_RANGES_ONLY"
                and task.get("vpcAccess") == core_revision.get("vpcAccess")
                and len(containers) == 1 and not containers[0].get("command") and not containers[0].get("args"),
                "Mail job differs from the runtime contract")
        core = core_revision["containers"][0]
        require(containers[0].get("image") == core.get("image") == image, "Mail job and serving Core digests differ")
        self.core_environment(core)
        env = {entry["name"]: entry for entry in containers[0].get("env", [])}
        core_env = {entry["name"]: entry for entry in core.get("env", [])}
        shared = ("APP_WEB_URL", "DATABASE_URL", "DB_USER", "MAIL_FROM", "SMTP_HOST", "SMTP_PORT", "SMTP_USERNAME",
                  "SPRING_PROFILES_ACTIVE", "SPRING_FLYWAY_ENABLED", "RATE_LIMIT_FAIL_OPEN",
                  "SPRING_DATASOURCE_HIKARI_CONNECTION_TIMEOUT", "SPRING_DATASOURCE_HIKARI_MINIMUM_IDLE")
        expected_env = {key: core_env[key].get("value", "") for key in shared}
        expected_env.update({
            "OFFERTRACK_RUN_MODE": "auth-mail", "SPRING_DATASOURCE_HIKARI_MAXIMUM_POOL_SIZE": "2",
            "MAIL_SMTP_STARTTLS_ENABLE": "true", "MAIL_SMTP_STARTTLS_REQUIRED": "true",
            "MAIL_SMTP_CHECK_SERVER_IDENTITY": "true",
        })
        require(expected_env["DB_USER"] == "offertrack_app"
                and {key: entry.get("value", "") for key, entry in env.items() if not entry.get("valueSource")} == expected_env,
                "Mail runtime differs from protected Core configuration")
        secrets = {"RATE_LIMIT_KEY_SECRET": "offertrack-stg-rate-limit-key-secret",
                   "DB_PASSWORD": "offertrack-stg-db-app-password", "SMTP_PASSWORD": "offertrack-stg-smtp-password"}
        require({key for key, entry in env.items() if entry.get("valueSource")} == set(secrets),
                "Mail job must reference only the required secrets")
        for key, name in secrets.items():
            pin = env[key]["valueSource"].get("secretKeyRef", {})
            core_pin = core_env.get(key, {}).get("valueSource", {}).get("secretKeyRef", {})
            allowed = (name, f"projects/{PROJECT}/secrets/{name}", f"projects/{NUMBER}/secrets/{name}")
            require(pin.get("secret") in allowed and core_pin.get("secret") in allowed
                    and bool(re.fullmatch(r"[1-9][0-9]*", pin.get("version", "")))
                    and pin.get("version") == core_pin.get("version"),
                    "Mail secret reference or numeric version differs from serving Core")

    def deploy_complete(self, expected):
        self.require_settled_edge()
        self.require_active_lease()
        require(self.state["phase"] == "deploy-mail-paused" and self.state.get("mail_release") is None,
                "Mail rollout did not establish the paused release fence")
        schedule = self.schedule()
        require(schedule["state"] == "PAUSED", "Mail schedule must remain paused during deployment")
        self.check_schedule(schedule)
        image = expected.get("CORE_IMAGE", "")
        require(bool(re.fullmatch(rf"{REGION}-docker\.pkg\.dev/{PROJECT}/offertrack/core-api@sha256:[0-9a-f]{{64}}", image)),
                "Scanned Core image is required")
        migration = self.api("GET", RUN + PARENT + "/jobs/" + JOB)
        latest = migration.get("latestCreatedExecution", {})
        require(migration.get("template", {}).get("template", {}).get("containers", [{}])[0].get("image") == image
                and latest.get("completionTime") and latest.get("completionStatus") == "EXECUTION_SUCCEEDED",
                "Successful migration on the scanned Core image is required")
        core = self.serving_core_revision(self.poll(lambda: self.settled("core"), 180, "serving Core reconciliation"))
        require(bool(core) and core == expected.get("CORE_REVISION"), "Core is not serving the verified deployment revision")

        def updated():
            job = self.mail_job()
            containers = job.get("template", {}).get("template", {}).get("containers", [])
            if (job.get("reconciling") or str(job.get("generation")) != str(job.get("observedGeneration"))
                    or len(containers) != 1 or containers[0].get("image") != image):
                return None
            require(self.job_ready(job), "Mail job reconciliation failed")
            return job

        job = self.poll(updated, 180, "mail job reconciliation")
        self.verify_mail_job(job, self.revision("core", core), image)
        self.phase = "deploy-mail-ready"
        # Once the release has passed its gates, commit the proof before enabling
        # the trigger. A failed resume is recoverable with an ordinary ON.
        self.save(mail_release={"core": core, "job_uid": job.get("uid"), "job_generation": str(job.get("generation"))},
                  phase="ready")
        try:
            self.set_mail_schedule(self.schedule(), True)
        except (Exception, KeyboardInterrupt):
            self.pause_mail_after_failure()
            raise
        require(self.verify_mail_active(self.service("core")), "Active mail release required before reopening")
        return self.deploy_reopen()

    def deploy_reopen(self):
        self.phase = "deploy-reopen"
        self.require_settled_edge()
        edge, owner = self.edge.read()
        require(owner, "Maintenance missing before reopening")
        self.require_active_lease()
        if owner == "manual":
            self.confirm_closed(owner)
            self.require_active_lease()
            return "manual maintenance remains enabled"

        # Reserve time inside the rollout budget to close again on a failed
        # verification. Lock cleanup runs independently and never opens traffic.
        self.budget(120)
        self.require_active_lease(minutes=5)
        deadline = self.deadline
        self.deadline -= 120
        try:
            self.write_edge(edge, False)
            self.edge.verify(None)
            self.check_edge_owner()
            self.require_active_lease()
            self.save(edge_write=None)
        except (Exception, KeyboardInterrupt):
            self.deadline = deadline
            try:
                if self.state.get("edge_write"):
                    self.recover_edge()
            except (Exception, KeyboardInterrupt):
                print("staging-lifecycle: closure unconfirmed; inspect both hosts before recovery", file=sys.stderr)
            raise
        finally:
            self.deadline = deadline
        return "verified normal Web and Core traffic"

    def sql_idle(self):
        return all(operation.get("status") == "DONE" for operation in self.pages(
            SQL_API + "/operations?" + urlencode({"instance": SQL, "maxResults": 100}), "items"))

    def wait_sql_operations(self):
        self.poll(self.sql_idle, SQL_PENDING_SECONDS, "pending Cloud SQL operations")

    def set_sql(self, policy):
        self.wait_sql_operations()
        if policy == "NEVER":
            # OFF has already paused the trigger and allowed the dispatch grace.
            # Confirm quiescence after pending SQL operations, before stopping SQL.
            self.wait_jobs_idle()
            self.verify_disabled()
            self.no_migrations()
        value = self.sql()
        if value["settings"]["activationPolicy"] != policy:
            if policy == "ALWAYS":
                require(instant(self.state["expires_at"]) > self.now(), "Lease expired before SQL activation")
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
            self.poll(done, SQL_ACTIVATION_SECONDS, "Cloud SQL activation operation")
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
        count = scaling.get("manualInstanceCount", 0)
        return (scaling.get("scalingMode") == "MANUAL" and type(count) is int and count == 0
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

    @classmethod
    def invariant(cls, value):
        # Persist only a digest, never the template/environment. Tags may disappear,
        # but neither desired targets nor the actual serving split may change.
        observed = {}
        for key in ("traffic", "trafficStatuses"):
            for item in value.get(key, []):
                percent = item.get("percent", 0)
                require(type(percent) is int and 0 <= percent <= 100, "Invalid Cloud Run traffic percentage")
        for item in value.get("trafficStatuses", []):
            if item.get("percent", 0) > 0:
                revision = item["revision"].rsplit("/", 1)[-1]
                observed[revision] = observed.get(revision, 0) + item["percent"]
        distribution = cls.distribution(value)
        require(sum(observed.values()) == sum(t["percent"] for t in distribution) == 100,
                "Cloud Run traffic distribution is invalid")
        return hashlib.sha256(json.dumps([value["template"], value.get("latestCreatedRevision"), distribution, observed],
                                         sort_keys=True).encode()).hexdigest()

    def record_write(self, service, write):
        if self.locked:
            writes = dict(self.state.get("run_writes", {}))
            if write:
                writes[service] = write
            else:
                writes.pop(service, None)
            self.save(run_writes=writes)

    def run_operation(self, service, name, acknowledgement=None):
        match = isinstance(name, str) and re.fullmatch(RUN_OPERATION, name)
        require(match, "Missing or invalid Cloud Run operation acknowledgement")
        context = f"service={service} operation={match[1]}"
        print(f"staging-lifecycle: phase={self.phase} {context}", flush=True)

        def complete(result):
            require(result.get("name") == name and type(result.get("done", False)) is bool,
                    f"Malformed Cloud Run operation {context}")
            if "error" in result:
                code = (result["error"] or {}).get("code")
                require(result.get("done") is True and "response" not in result and type(code) is int and code > 0,
                        f"Malformed Cloud Run operation error {context}")
            if "response" in result:
                require(result.get("done") is True and result["response"].get("name") == self.service_url(service).removeprefix(RUN),
                        f"Unexpected Cloud Run operation result {context}")
            return result if result.get("done") else None

        return (acknowledgement and complete(acknowledgement)) or self.poll(
            lambda: complete(self.api("GET", RUN + name)), 300, f"Cloud Run operation {context}")

    def finish_write(self, service, write, acknowledgement=None):
        result = self.run_operation(service, write["operation"], acknowledgement)
        context = f"service={service} operation={write['operation'].rsplit('/', 1)[-1]}"
        if "error" in result:
            # Keep the operation ID for recovery. Only a later owner may repair
            # a confirmed failure, after checking the original write invariants.
            if acknowledgement is not None:
                raise Failure(f"Cloud Run update failed {context} code={result['error']['code']}")
            return False

        def applied():
            after = self.settled(service, allow_failed=not write["enabled"])
            if not after or int(after["generation"]) < int(write["generation"]):
                return False
            require(after["terminalCondition"]["state"] == "CONDITION_SUCCEEDED"
                    or self.condition_digest(after) == write["failure"], f"New Cloud Run reconciliation failure {context}")
            require(self.invariant(after) == write["invariant"],
                    f"Cloud Run template/image or traffic distribution changed unexpectedly {context}")
            scaling = after.get("scaling", {})
            require(self.scaling_limits_match(write["scaling"], scaling, write["enabled"]),
                    f"Cloud Run scaling limits changed unexpectedly {context}")
            if write["enabled"]:
                return (scaling.get("scalingMode", "AUTOMATIC") == "AUTOMATIC"
                        and scaling.get("manualInstanceCount") is None
                        and not any(item.get("tag") for key in ("traffic", "trafficStatuses") for item in after.get(key, [])))
            return self.disabled(after) and after

        result = self.poll(applied, 300, f"Cloud Run scaling/tag propagation {context}")
        if not write["enabled"]:
            self.disabled_services[service] = result["generation"]
        self.record_write(service, None)
        return True

    @staticmethod
    def condition_digest(value):
        return hashlib.sha256(json.dumps(value["terminalCondition"], sort_keys=True).encode()).hexdigest()

    def scale(self, service, enabled):
        pending = (self.state or {}).get("run_writes", {}).get(service)
        if pending and pending["operation"] and self.finish_write(service, pending):
            pending = None
        if enabled:
            before = self.poll(lambda: self.settled(service, allow_failed=True), 300, "Cloud Run reconciliation")
        else:
            before = self.settled(service, allow_failed=True)
            require(before, f"service={service} is still reconciling; skipped conflicting shutdown write")
        invariant = self.invariant(before)
        if not enabled and self.locked:
            duration = self.drain_duration(service, before)
            # Remember the longest timeout before removing any tags. A retry
            # cannot reconstruct a dropped candidate from current traffic.
            if duration > self.state.get("drain_seconds", 0) or not self.disabled(before):
                self.save(drain_seconds=max(duration, self.state.get("drain_seconds", 0)), drain_until=None)
        if pending:
            require(invariant == pending["invariant"], "Unacknowledged update changed template/image or routing")
        scaling = before.get("scaling", {})
        if pending:
            require(self.scaling_limits_match(pending["scaling"], scaling, pending["enabled"]),
                    "Unacknowledged update changed scaling limits")
        desired = "AUTOMATIC" if enabled else "MANUAL"
        tags = any(item.get("tag") for key in ("traffic", "trafficStatuses") for item in before.get(key, []))
        require(not enabled or not tags, "Traffic tags remain; run Staging OFF to clean abandoned candidates before ON")
        manual_count = None if enabled else 0
        if (pending or scaling.get("scalingMode", "AUTOMATIC") != desired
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
            require(body["etag"], "Missing Cloud Run etag")
            # A repair after a lost acknowledgement may be an idempotent update.
            # Require a fresh successful operation even in that case.
            unchanged = self.disabled(before) if not enabled else (
                scaling.get("scalingMode", "AUTOMATIC") == "AUTOMATIC" and scaling.get("manualInstanceCount") is None)
            write = dict(operation=None, generation=str(int(before["generation"]) + int(not unchanged)), invariant=invariant,
                         scaling=scaling, enabled=enabled, failure=self.condition_digest(before))
            self.record_write(service, write)
            try:
                result = self.api("PATCH", self.service_url(service) + "?" + urlencode({"updateMask": mask}), body)
                name = result.get("name")
                require(isinstance(name, str) and re.fullmatch(RUN_OPERATION, name),
                        f"Invalid Cloud Run operation acknowledgement service={service}")
                write = dict(write, operation=name)
                self.record_write(service, write)
                self.finish_write(service, write, result)
            except (Failure, KeyboardInterrupt):
                # Never resend in this attempt. Even on Ctrl-C try to observe
                # the outcome; the next owner resumes from durable intent.
                try:
                    self.service(service)
                except Failure:
                    pass
                raise
        elif enabled:
            require(before.get("terminalCondition", {}).get("state") == "CONDITION_SUCCEEDED",
                    "Cloud Run reconciliation failed; inspect GCP and rerun to reconcile")
        else:
            self.disabled_services[service] = before["generation"]

    def environment(self):
        project = self.api("GET", f"https://cloudresourcemanager.googleapis.com/v1/projects/{PROJECT}")
        require(project.get("projectId") == PROJECT and project.get("projectNumber") == NUMBER
                and project.get("lifecycleState") == "ACTIVE", "Unexpected GCP project")
        return self.sql()

    def preflight(self, *, active=False):
        sql = self.environment()
        if active:
            require(not self.state.get("run_writes"), "Cloud Run writes still need reconciliation")
            require(sql["state"] == "RUNNABLE" and sql["settings"]["activationPolicy"] == "ALWAYS",
                    "Cloud SQL is not running; run Staging ON to reconcile")
        services = {name: self.poll(lambda name=name: self.settled(name, allow_failed=not active),
                                    300, "Cloud Run reconciliation") for name in SERVICES}
        for name, value in services.items():
            if active:
                require(value.get("scaling", {}).get("scalingMode", "AUTOMATIC") == "AUTOMATIC",
                        "Cloud Run is disabled; run Staging ON to reconcile")
            template = value.get("template", {})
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

    def verify_disabled(self):
        require(not self.state.get("run_writes"), "Cloud Run writes still need reconciliation")
        for name in SERVICES:
            value = self.settled(name, allow_failed=True)
            require(value and self.disabled(value), "OFF state is inconsistent: Cloud Run is enabled or still tagged; run Staging OFF")
            require(value["generation"] == self.disabled_services.get(name, value["generation"]),
                    "Service changed while draining; reconcile shutdown")

    def verify_off(self):
        self.environment()
        self.verify_disabled()
        self.no_migrations()
        self.wait_sql_operations()
        sql = self.sql()
        require(sql["state"] == "RUNNABLE" and sql["settings"]["activationPolicy"] == "NEVER", "OFF state is inconsistent: Cloud SQL is not owner-stopped; run Staging OFF")
        require(self.idle_mail_job(), "OFF state is inconsistent: mail executions are unfinished; run Staging OFF")
        self.mail_status = "paused and idle"

    def require_active_lease(self, minutes=0):
        require(self.state["state"] == "on", "Staging is OFF or incomplete; run Staging ON, then retry deployment")
        remaining = instant(self.state["expires_at"]) - self.now()
        require(remaining > timedelta(0) and remaining >= timedelta(minutes=minutes),
                f"Activation lease has less than {minutes} minutes remaining; explicitly renew with Staging ON before deployment")

    def active(self, minutes=0):
        self.require_active_lease(minutes)
        self.wait_sql_operations()
        services = self.preflight(active=True)
        self.require_active_lease(minutes)
        return services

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
        return core

    def maintenance_enabled(self):
        return self.edge.read()[1] is not None

    def dependency_health(self, key):
        # Keep custom header support at the same HTTP boundary as every other check.
        url = f"https://api.staging.{self.domain}/actuator/health/dependencies"
        self.poll(lambda: self.http.health(url, {"X-Dependency-Health-Key": key}, "UP"), 180, "authenticated dependency health")
        self.poll(lambda: self.http.health(f"https://staging.{self.domain}/login", {}, None), 180, "Web readiness")

    def on(self, hours, renew):
        def observe_maintenance():
            _, owner = self.edge.read()
            self.maintenance = f"enabled ({owner})" if owner else "disabled"
            return owner

        self.require_settled_edge()
        services = self.preflight()
        require(not any(item.get("tag") for value in services.values() for key in ("traffic", "trafficStatuses")
                        for item in value.get(key, [])), "Traffic tags remain; run Staging OFF to clean abandoned candidates before ON")
        self.no_migrations()
        try:
            schedule = self.schedule()
            self.check_schedule(schedule)
            owner = observe_maintenance()
            verified = self.mail_release_matches(services["core"], self.mail_job())
            require(verified or owner, "Mail-aware deployment required before activation outside maintenance")
            if schedule["state"] == "ENABLED" and (
                    self.state["state"] != "on" or not verified):
                self.set_mail_schedule(schedule, False)
            current = self.now()
            if self.state["state"] == "off" or self.state["expires_at"] is None or renew:
                self.phase_start("lease")
                self.save(state="activating", activated_at=stamp(current), expires_at=stamp(current + timedelta(hours=hours)),
                          drain_until=None)
            else:
                require(instant(self.state["expires_at"]) > current, "Activation lease expired; run OFF or explicitly renew with Staging ON")
                self.save(state="activating", drain_until=None)
            self.phase_start("sql-start")
            self.set_sql("ALWAYS")
            for name in SERVICES:
                require(instant(self.state["expires_at"]) > self.now(), "Lease expired before service activation")
                self.phase_start("enable-" + name)
                self.scale(name, True)
            self.phase_start("health")
            core = self.health()
            if owner:
                self.edge.verify(owner)
            require(instant(self.state["expires_at"]) > self.now(), "Lease expired during activation; run Staging OFF")
            self.phase = "mail-ready"
            verified = self.mail_release_matches(core, self.mail_job())
            if not verified:
                owner = observe_maintenance()
                require(owner, "Mail-aware deployment required before activation outside maintenance")
            self.set_mail_schedule(self.schedule(), verified)
            if not verified:
                self.mail_status = "paused; successful mail-aware deployment required"
                print("staging-lifecycle: infrastructure healthy; mail release pending")
            print(f"staging-lifecycle: observed maintenance {self.maintenance}")
            if owner == "deployment":
                print("staging-lifecycle: fix the failed phase and rerun Deploy staging to reopen automatically")
            elif owner == "manual":
                print("staging-lifecycle: operator action required: use the Terraform-controlled auth-security rollout before reopening application traffic")
            self.save(state="on", phase="ready", mail_release=self.state.get("mail_release") if verified else None)
        except (Exception, KeyboardInterrupt):
            self.pause_mail_after_failure()
            raise

    def shutdown_resources(self):
        self.environment()
        # Exact identity only. A busy service cannot veto its peers.
        services = {name: self.service(name) for name in SERVICES}
        self.mail_job()
        self.no_migrations()
        return services

    def drain_duration(self, name, value):
        revisions = {item.get("revision") for item in value.get("trafficStatuses", [])
                     if item.get("percent", 0) > 0 or item.get("tag")}
        require(bool(revisions), "Cloud Run reported no traffic revisions; shutdown requires operator reconciliation")
        # Also cover a newly desired tag not yet reflected in trafficStatuses.
        for item in value.get("traffic", []):
            if item.get("tag"):
                revisions.add(item.get("revision") or value.get("latestReadyRevision"))
        seconds = 0
        for revision in revisions:
            timeout = self.revision(name, revision).get("timeout", "")
            require(bool(re.fullmatch(r"[1-9][0-9]*s", timeout)) and int(timeout[:-1]) <= 3600,
                    "Cloud Run revision request timeout is invalid")
            seconds = max(seconds, int(timeout[:-1]) + 10)
        return seconds

    def off(self):
        self.shutdown_resources()
        self.phase = "mail-pause"
        self.save(state="stopping", phase=self.phase)
        self.pause_mail()
        mail_dispatch_deadline = self.monotonic() + MAIL_DISPATCH_GRACE_SECONDS
        failures = {}
        for name in reversed(SERVICES):
            self.phase_start("disable-" + name)
            self.no_migrations()
            try:
                self.scale(name, False)
            except Failure as error:
                failures[self.phase] = str(error)
        if failures:
            self.phase_start(next(iter(failures)))
            raise Failure(" | ".join(f"{phase}: {detail}" for phase, detail in failures.items()))
        self.phase_start("drain")
        if not self.state.get("drain_until"):
            self.save(drain_until=stamp(self.now() + timedelta(seconds=self.state["drain_seconds"] + 1)))
        # Persist the deadline so even a 3600s revision can drain across attempts.
        self.verify_disabled()
        remaining = (instant(self.state["drain_until"]) - self.now()).total_seconds()
        deadline = max(mail_dispatch_deadline, self.monotonic() + remaining)
        while (wait := deadline - self.monotonic()) > 0:
            self.budget(wait)
            self.pause(wait)
        self.verify_disabled()
        self.phase_start("sql-stop")
        self.set_sql("NEVER")
        self.phase_start("verify-off")
        self.verify_off()
        self.save(state="off", activated_at=None, expires_at=None, phase="ready", drain_seconds=0, drain_until=None)

    def expire_locked(self):
        state = self.state["state"]
        if state == "off":
            self.phase = "verify-off"
            self.verify_off()
            return "off"
        if state != "stopping":
            expiry = instant(self.state["expires_at"])
            if expiry > self.now():
                deadline = self.deadline
                self.deadline = min(deadline, self.monotonic() + (expiry - self.now()).total_seconds())
                try:
                    require(state == "on", "Interrupted activation has an unexpired lease; rerun ON to reconcile, or OFF")
                    services = self.active()
                    self.verify_mail_active(services["core"])
                    self.require_settled_edge()
                    if expiry > self.now():
                        return "unexpired"
                except Failure:
                    if expiry > self.now():
                        raise
                finally:
                    self.deadline = deadline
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
                self.shutdown_resources()
                self.store.write({"version": 1, "project": PROJECT, "region": REGION, "state": "stopping",
                                  "activated_at": None, "expires_at": None,
                                  "updated_at": stamp(self.now()), "phase": "validate", "lock": None}, "0")
        if operation in {"off", "expire"}:
            self.state, self.generation = self.store.read()
            self.verified_expiry = self.state["expires_at"]
            if self.state["state"] == "off" and self.state["lock"] is None:
                self.phase = "verify-off"
                try:
                    self.verify_off()
                except Failure:
                    if operation == "expire":
                        raise
                else:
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
    if lifecycle and lifecycle.maintenance:
        lines.append(f"- Observed maintenance: {lifecycle.maintenance}")
    if lifecycle and lifecycle.mail_status:
        lines.append(f"- Auth mail: {lifecycle.mail_status}")
    try:
        with open(path, "w", encoding="utf-8") as summary:
            summary.write("\n".join(lines) + "\n")
    except (OSError, ValueError):
        print("staging-lifecycle: could not write job summary", file=sys.stderr)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("operation", choices=("on", "off", "expire", "deploy-acquire", "deploy-maintenance", "deploy-check",
                                              "deploy-complete", "deploy-release"))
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
        if "STAGING_DEADLINE" in os.environ:
            lifecycle.deadline = time.monotonic() + int(os.environ["STAGING_DEADLINE"]) - time.time()
        if args.operation == "deploy-acquire":
            lifecycle.acquire("deploy")
            try:
                if lifecycle.state.get("edge_write"):
                    lifecycle.phase = "deploy-maintenance"
                    lifecycle.require_active_lease(minutes=70)
                    lifecycle.recover_edge()
                lifecycle.active(minutes=70)
                lifecycle.no_migrations()
                lifecycle.check_schedule(lifecycle.schedule())
                lifecycle.mail_job()
                lifecycle.phase_start("deploy")
            except BaseException:
                lifecycle.cleanup_lock(operation_failed=True)
                raise
        elif args.operation in {"deploy-release", "deploy-maintenance", "deploy-check", "deploy-complete"}:
            lifecycle.state, lifecycle.generation = lifecycle.store.read()
            require(lifecycle.state["lock"] == dict(owner, operation="deploy"), "Deployment does not own the lifecycle lock")
            lifecycle.phase = lifecycle.state["phase"]
            lifecycle.locked = True
            if args.operation == "deploy-release":
                lifecycle.cleanup_lock(operation_failed=False)
            elif args.operation == "deploy-maintenance":
                lifecycle.deploy_maintenance()
            elif args.operation == "deploy-complete":
                traffic = lifecycle.deploy_complete(os.environ)
                print(f"staging-lifecycle: {traffic}")
                if os.environ.get("GITHUB_OUTPUT"):
                    with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as output:
                        print(f"browser_traffic={traffic}", file=output)
            else:
                lifecycle.deploy_check()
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
