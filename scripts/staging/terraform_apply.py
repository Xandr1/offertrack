#!/usr/bin/env python3
"""Review a fresh staging plan, then apply under the lifecycle lock. Run from the repository root."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import uuid
from pathlib import Path

from cloud import Failure, Http, require
from lifecycle import Lifecycle
from lifecycle_state import INFRA, JOB, MAIL_JOB
from terraform_plan import REVISION, RUNTIME, PlanMode, classify, image, review_changes, revision_resets

ROOT = Path(__file__).resolve().parents[2] / "infra/terraform/staging"


def serving(value):
    target, = value["traffic"]
    status, = value["trafficStatuses"]
    revision = status["revision"].rsplit("/", 1)[-1]
    require(target["type"] == REVISION and target["revision"].rsplit("/", 1)[-1] == revision
            and target["percent"] == status["percent"] == 100 and not target.get("tag") and not status.get("tag"),
            "Deploy first; a verified explicit serving revision without tags is required")
    return revision


def ready_revision(controller, service, name):
    revision = controller.revision(service, name)
    require(any(c["type"] == "Ready" and c["state"] == "CONDITION_SUCCEEDED"
                for c in revision["conditions"]), "Revision is not ready; keep maintenance")


def prerequisites(controller, kind, changes, *, applied=False, before_pause=False):
    if kind == "iam":
        controller.check_owner()
        return
    controller.require_settled_edge()
    if kind in {"close", "claim"}:
        expected = "manual" if applied else "deployment" if kind == "claim" else None
        require(controller.edge.read()[1] == expected, "Maintenance does not match the saved plan")
        controller.no_migrations()
        controller.check_owner()
        return

    minutes = 0 if applied else 20
    controller.require_active_lease(minutes)
    services = controller.preflight(active=True)
    require(controller.http.health(f"https://api.staging.{controller.domain}/actuator/health/readiness", {}, "UP"),
            "Serving Core database readiness failed")
    mail = controller.mail_job() if kind == "open" or before_pause else controller.idle_mail_job()
    if kind == "open":
        schedule = controller.schedule()
        controller.check_schedule(schedule)
        require(schedule["state"] == "ENABLED" and controller.mail_release_matches(services["core"], mail),
                "Successful mail-aware deployment required before reopening")
    elif not before_pause:
        require(mail and (not applied or controller.state.get("mail_release") is None), "Mail fence is missing")
    migration = controller.no_migrations()
    for address, change in changes.items():
        if address not in RUNTIME:
            continue
        before = change["before"]
        name = RUNTIME[address]
        job = name in {JOB, MAIL_JOB}
        if job:
            value = migration if name == JOB else mail
            require(controller.job_ready(value), "Job is not ready")
            template = value["template"]["template"]
        else:
            service = name.removeprefix("offertrack-stg-")
            value = services[service]
            require(serving(value) == before["traffic"][0]["revision"].rsplit("/", 1)[-1], "Serving revision changed")
            template = value["template"]
            previous = before["latest_created_revision"].rsplit("/", 1)[-1]
            latest = value["latestCreatedRevision"].rsplit("/", 1)[-1]
            if applied:
                if before["template"] != change["after"]["template"]:
                    require(latest != previous, "Template update did not create a fresh revision; keep maintenance")
                ready_revision(controller, service, value["latestCreatedRevision"])
            else:
                require(latest == previous, "Latest revision changed; discard plan")
        container, = template["containers"]
        require(value["uid"] == before["uid"] and container["image"] == image(before, job),
                "Runtime identity or digest changed; discard plan")
        generation, previous = int(value["generation"]), int(before["generation"])
        require(generation > previous if applied else generation == previous, "Stale plan or unobserved runtime update")
    expected = "manual" if kind == "runtime" or not applied else None
    require(controller.edge.read()[1] == expected, "Maintenance does not match the saved plan")
    require(controller.sql_idle(), "Pending SQL operation; reconcile ON first")
    controller.require_active_lease(minutes)
    controller.check_owner()


def terraform(mode, command, *args):
    # Mirror the local git tf-staging alias without shell interpolation. Do not
    # inherit debug logging or command injection through Terraform CLI options.
    env = {k: v for k, v in os.environ.items() if not k.startswith(("TF_LOG", "TF_CLI_ARGS", "TF_REATTACH_PROVIDERS"))}
    env.update(TF_IN_AUTOMATION="1", TF_WORKSPACE="default")
    for key in ("GOOGLE_IMPERSONATE_SERVICE_ACCOUNT", "GOOGLE_BACKEND_IMPERSONATE_SERVICE_ACCOUNT"):
        if mode.impersonate:
            env[key] = mode.impersonate
        else:
            env.pop(key, None)  # Privileged foundation operator's ADC.
    result = subprocess.run(["terraform", f"-chdir={ROOT}", command, *args],
                            capture_output=True, stdin=subprocess.DEVNULL, env=env, timeout=900)
    require(result.returncode == 0, f"Terraform {command} failed; diagnostics withheld, inspect privately and replan")
    return result.stdout


def acquire(controller, generation=None):
    controller.acquire("terraform", expected_generation=generation)
    print(f"staging-apply: owner={controller.owner['id']} generation={controller.generation}", flush=True)


def run_plan(controller, domain, var_file, *, mode=PlanMode.NORMAL):
    require(mode.requires_lock == (controller is not None), "Unexpected plan executor")
    require(re.fullmatch(r"[a-zA-Z0-9_-]+\.local\.tfvars", var_file), "Use an ignored staging .local.tfvars basename")
    if mode.requires_lock:
        # Review is read-only. Even a completed intervening operation changes
        # the GCS generation, invalidating approval before any side effects.
        state, generation = controller.store.read()
        require(state["lock"] is None, "Terraform or GitHub owns staging; wait for release and replan")
    targets = [f"-target={name}" for name in mode.targets]
    with tempfile.TemporaryDirectory(prefix="staging-") as directory:
        path = Path(directory) / "apply.tfplan"

        def create_plan(revisions):
            terraform(mode, "plan", "-input=false", f"-var-file={var_file}", f"-out={path}", *targets,
                      "-var=unchanged_service_revisions=" + json.dumps(revisions))
            digest = hashlib.sha256(path.read_bytes()).digest()
            plan = json.loads(terraform(mode, "show", "-json", str(path)))
            require(hashlib.sha256(path.read_bytes()).digest() == digest, "Saved plan changed during review")
            return plan, digest

        plan, digest = create_plan({})
        # The provider sends any configured revision on PATCH. Replan only
        # unchanged services with their current names, never pin a real update.
        revisions = revision_resets(plan)
        if revisions:
            plan, digest = create_plan(revisions)
            unchanged = {entry["address"] for entry in plan["resource_changes"] if entry["change"]["actions"] == ["no-op"]}
            require(all(f"google_cloud_run_v2_service.{s}[0]" in unchanged for s in revisions),
                    "Deployment drift did not resolve; replan")
        kind, changes = classify(plan, domain, mode)
        if not changes:
            print("No changes")
            return
        print(f"staging-apply: class={kind} resources={len(changes)}")
        for action, resource, summary in review_changes(kind, changes):
            print("  ", action, resource, summary)
        require(input("Type apply to approve this plan: ") == "apply", "Plan declined")
        require(hashlib.sha256(path.read_bytes()).digest() == digest, "Saved plan changed; refusing apply")
        if not mode.requires_lock:
            terraform(mode, "apply", "-input=false", str(path))
            return
        acquire(controller, generation)
        try:
            controller.budget(900)
            if kind == "runtime":
                prerequisites(controller, kind, changes, before_pause=True)
                controller.pause_and_drain()
            prerequisites(controller, kind, changes)
            if kind == "runtime":
                controller.save(mail_release=None)
            require(hashlib.sha256(path.read_bytes()).digest() == digest, "Saved plan changed; refusing apply")
            controller.budget(900)
        except BaseException:
            controller.release()
            raise

        # A detached provider may outlive the CLI. Keep the lock from the
        # start of apply through successful verification, even on cancellation.
        try:
            terraform(mode, "apply", "-input=false", str(path))
            prerequisites(controller, kind, changes, applied=True)
        except BaseException:
            print(f"staging-apply: lock retained owner={controller.owner['id']} generation={controller.generation}; "
                  "follow operator recovery", file=sys.stderr)
            if controller.state.get("mail_release") is None:
                controller.check_owner()
                controller.pause_mail_after_failure()
            raise
        controller.release()


def recovery_digest(controller, core):
    # Both routes need a durable check even when Terraform left no lifecycle PATCH.
    snapshot = [core.get("uid"), core.get("ingress"), core.get("defaultUriDisabled"), core.get("invokerIamDisabled"),
                core.get("scaling", {}), controller.invariant(core)]
    return hashlib.sha256(json.dumps(snapshot, sort_keys=True).encode()).hexdigest()


def reservation_changes(controller, core, prior, write):
    ready_revision(controller, "core", prior)
    changes = {}
    if write:
        require(controller.invariant(core) == write["invariant"] and controller.scaling_limits_match(
            write["scaling"], core.get("scaling", {}), write["enabled"]), "Unexpected Core change")
        need_operation = write["operation"] is None
    else:
        need_operation = not controller.reconciled(core, allow_failed=True)
    if need_operation:
        # A lost PATCH acknowledgement needs the same proof as a stuck Terraform update.
        name = input("Full Cloud Run operation name for the interrupted Core update: ").strip()
        result = controller.run_operation("core", name)
        targets = [result[k] for k in ("response", "metadata") if k in result]
        require(targets and all(core.get(k) and target.get(k) == core[k]
                                for target in targets for k in ("name", "uid", "generation"))
                and (not write or write["generation"] == core["generation"]),
                "Cannot verify the operation for this Core generation")
        if write:
            changes["run_writes"] = dict(controller.state["run_writes"], core=dict(write, operation=name))
    route = {"revision": prior, "percent": 100}
    expected = dict(core, traffic=[dict(route, type=REVISION)], trafficStatuses=[route])
    proof = dict(original=recovery_digest(controller, core), approved=recovery_digest(controller, expected),
                 generation=int(core["generation"]))
    controller.check_owner()
    controller.no_migrations()
    controller.pause_and_drain()
    current = controller.service("core")
    require(controller.maintenance_enabled() and controller.sql_idle() and current["generation"] == core["generation"]
            and recovery_digest(controller, current) == proof["original"], "Staging changed during the recovery drain")
    return dict(lock=dict(controller.state["lock"], recovery=proof), mail_release=None, **changes)


def recovery_changes(controller, prior):
    controller.check_owner()
    services = controller.shutdown_resources()
    core = services.pop("core")
    require(controller.sql_idle() and all(controller.reconciled(s, allow_failed=True) for s in services.values())
            and (prior or controller.reconciled(core, allow_failed=True)), "Reconciliation outstanding; retain the lock")

    proof = controller.state["lock"].get("recovery")
    writes = controller.state.get("run_writes", {})
    write = writes.get("core")
    if prior or proof:
        controller.require_settled_edge()
        require(controller.maintenance_enabled(), "Close maintenance first")
        if write and (write["operation"] or proof):
            controller.run_operation("core", write["operation"])
    changes = {}
    if proof:
        require(controller.state.get("mail_release") is None, "Recovery requires a paused mail release")
        current = recovery_digest(controller, core)
        version = int(core["generation"])
        if version != proof["generation"] or current != proof["original"]:
            require(not prior and version > proof["generation"] and current == proof["approved"]
                    and controller.reconciled(core),
                    "Core changed more than the approved route")
            ready_revision(controller, "core", serving(core))
            if write:
                changes["run_writes"] = {k: v for k, v in writes.items() if k != "core"}
        # An untouched reservation may be cancelled or corrected. The original
        # write remains pending for the next lifecycle owner in either case.
    if prior:
        return reservation_changes(controller, core, prior, write)
    if controller.state.get("mail_release") is None:
        controller.pause_mail()
        controller.wait_jobs_idle()
    controller.check_owner()
    return changes


def recover(controller, owner_id=None, generation=None, prior=None):
    if owner_id is not None:
        require(owner_id == controller.owner["id"], "Unexpected Terraform recovery owner")
        controller.resume("terraform", expected_generation=generation)
        require(input("Confirm owner and children stopped and operations terminal. Type the owner ID: ") == owner_id,
                "Recovery cancelled")
    else:
        acquire(controller)
    try:
        changes = recovery_changes(controller, prior)
    except BaseException:
        if owner_id is None:
            controller.release()
        raise

    if prior:
        # Even a lost acknowledgement may have committed the reservation.
        controller.save(**changes)
        print(f"staging-apply: reserved owner={controller.owner['id']} generation={controller.generation}", flush=True)
    else:
        controller.release(**changes)


def guarded(controller, var_file, reserve=None, *, mode=PlanMode.NORMAL, recover_edge=False):
    if recover_edge:
        acquire(controller)
        try:
            controller.recover_edge()
            print("staging-apply: pending URL map write reconciled. Maintenance verified on both hosts")
        finally:
            controller.release()
    elif reserve:
        recover(controller, prior=reserve)
    else:
        run_plan(controller, controller.domain, var_file, mode=mode)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    parser.set_defaults(mode=PlanMode.NORMAL)
    mode.add_argument("--bootstrap-iam", dest="mode", action="store_const", const=PlanMode.LIFECYCLE_BOOTSTRAP)
    mode.add_argument("--bootstrap-edge-roles", dest="mode", action="store_const", const=PlanMode.EDGE_ROLE_BOOTSTRAP)
    mode.add_argument("--recover-edge", action="store_true")
    parser.add_argument("--reserve-recovery", metavar="PRIOR")
    parser.add_argument("--recover", nargs=2, metavar=("OWNER", "GENERATION"))
    parser.add_argument("--var-file", default="runtime.local.tfvars")
    args = parser.parse_args()
    if (args.mode is not PlanMode.NORMAL or args.recover_edge) and (args.recover or args.reserve_recovery is not None):
        parser.error("Bootstrap and edge reconciliation cannot be combined with Core or lock recovery")
    if args.reserve_recovery is not None and not re.fullmatch("offertrack-stg-core-[a-z0-9-]+", args.reserve_recovery):
        parser.error("Supply the previously verified Core revision")
    domain = os.environ.get("STAGING_BASE_DOMAIN", "")
    try:
        if not args.mode.requires_lock:
            run_plan(None, domain, args.var_file, mode=args.mode)
        else:
            result = subprocess.run([shutil.which("gcloud") or "gcloud", "auth", "print-access-token",
                                     f"--impersonate-service-account={INFRA}", "--quiet"],
                                    capture_output=True, text=True, timeout=45)
            token = result.stdout.strip()
            require(result.returncode == 0 and token and not any(ch.isspace() for ch in token),
                    "Infra impersonation failed; check approved gcloud credentials")
            owner_id = args.recover[0] if args.recover else uuid.uuid4().hex
            controller = Lifecycle(Http(), token, domain, {"identity": INFRA, "id": owner_id})
            if args.recover:
                recover(controller, *args.recover, prior=args.reserve_recovery)
            else:
                guarded(controller, args.var_file, args.reserve_recovery,
                        mode=args.mode, recover_edge=args.recover_edge)
    except (Exception, KeyboardInterrupt) as error:
        detail = str(error) if isinstance(error, Failure) else "Interrupted or invalid input/response; inspect lock before retry"
        print(f"staging-apply: {detail}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
