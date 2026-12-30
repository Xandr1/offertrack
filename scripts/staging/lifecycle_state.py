"""Generation-fenced lifecycle.json v1 snapshots and GitHub/Terraform locks."""

import os
import re
import sys
from datetime import UTC, datetime, timedelta
from urllib.parse import urlencode

from cloud import ApiFailure, Failure, require
from maintenance import OPERATION_NAME

PROJECT = "offertrack-staging"
NUMBER = "765846644391"
REGION = "europe-central2"
JOB = "offertrack-stg-migrate"
MAIL_JOB = "offertrack-stg-auth-mail"
BUCKET = "offertrack-staging-lifecycle-765846644391"
OBJECT = "lifecycle.json"
REPO = "Xandr1/offertrack"
INFRA = f"offertrack-stg-infra@{PROJECT}.iam.gserviceaccount.com"
RUN_OPERATION = rf"projects/(?:{PROJECT}|{NUMBER})/locations/{REGION}/operations/([a-zA-Z0-9_-]{{1,128}})"
SERVICES = ("ai", "core", "web")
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


class LifecycleState:
    def __init__(self, http, token, owner, now):
        self.http, self.token, self.owner, self.now = http, token, owner, now
        self.store = Store(http, token, now=now)
        self.state, self.generation = None, None
        self.locked = False
        self.phase = "validate"
        self.verified_expiry = None
        self.lock_release_failed = False

    def initialize_stopping(self):
        self.store.write({"version": 1, "project": PROJECT, "region": REGION, "state": "stopping",
                          "activated_at": None, "expires_at": None,
                          "updated_at": stamp(self.now()), "phase": "validate", "lock": None}, "0")

    def load(self):
        require(not self.locked, "Cannot replace a held lifecycle lock")
        self.state, self.generation = self.store.read()
        self.verified_expiry = self.state["expires_at"]

    def candidate(self, **changes):
        snapshot = {**self.state, **changes, "updated_at": stamp(self.now())}
        if snapshot.get("edge_write") is None:
            snapshot.pop("edge_write", None)
        return snapshot

    def save(self, **changes):
        self._persist(self.candidate(**changes), self.generation)

    def _persist(self, candidate, generation):
        # Cleanup must use the last acknowledged snapshot after an uncertain write.
        generation = self.store.write(candidate, generation)
        self.state, self.generation, self.verified_expiry = candidate, generation, candidate["expires_at"]
        return generation

    def record_edge_intent(self, write):
        self.check_owner(edge=True)
        previous = self.state.get("edge_write")
        candidate = self.candidate(edge_write=write)
        generation = None
        try:
            generation = self._persist(candidate, self.generation)
            self.check_owner(edge=True)
            return previous
        except (Exception, KeyboardInterrupt):
            # PATCH hasn't started. The acknowledged generation fences rollback
            # even if reads fail. Only a lost acknowledgement needs a snapshot check.
            if generation is None:
                current, generation = self.store.read()
                if current != candidate:  # Includes the lock owner and request ID.
                    raise
            self._persist(self.candidate(edge_write=previous), generation)
            raise

    def resume(self, operation, *, expected_generation=None):
        self.load()
        lock = self.state["lock"] or {}
        if operation == "terraform":
            require(self.generation == expected_generation and lock.get("operation") == operation
                    and lock["identity"] == self.owner["identity"] and lock["id"] == self.owner["id"],
                    "Recovery requires the exact local owner and current generation")
        else:
            require(operation == "deploy" and lock == dict(self.owner, operation="deploy"),
                    "Deployment does not own the lifecycle lock")
        self.phase = self.state["phase"]
        self.locked = True

    def check_owner(self, *, edge=False):
        state, generation = self.store.read()
        lock = state["lock"]
        require(self.locked and lock and generation == self.generation and lock == self.state["lock"]
                and all(lock.get(key) == value for key, value in self.owner.items()),
                "Lifecycle owner or generation changed; stop and inspect")
        if edge:
            operation = "terraform" if self.owner.get("identity") == INFRA else "deploy"
            require(lock == dict(self.owner, operation=operation), "Unexpected URL map lock")

    def acquire(self, operation, *, expected_generation=None):
        self.load()
        require(expected_generation is None or self.generation == expected_generation,
                "Staging changed during review; discard the plan and replan")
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
