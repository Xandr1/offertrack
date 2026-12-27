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

from cloud import Failure, Http
from lifecycle import (BUCKET, INFRA, JOB, MAIL_DISPATCH_GRACE_SECONDS, MAIL_JOB, NUMBER, OBJECT, PARENT,
                       PROJECT, REGION, RUN, SERVICES, Lifecycle, require)

ROOT = Path(__file__).resolve().parents[2] / "infra/terraform/staging"
EDGE = "google_compute_url_map.browser[0]"
OPERATION_ROLE = "offertrackStgLifecycleOperation"
BOOTSTRAP = {
    "google_project_iam_custom_role.lifecycle_operation": {
        "project": PROJECT, "role_id": OPERATION_ROLE, "permissions": ["run.operations.get"]},
    "google_project_iam_member.lifecycle_operation": {
        "project": PROJECT, "role": f"projects/{PROJECT}/roles/{OPERATION_ROLE}", "condition": [],
        "member": f"serviceAccount:offertrack-stg-lifecycle@{PROJECT}.iam.gserviceaccount.com"},
    'google_storage_bucket_iam_member.lifecycle_state["infra"]': {
        "bucket": BUCKET, "role": f"projects/{PROJECT}/roles/offertrackStgLifecycleState",
        "member": "serviceAccount:" + INFRA,
        "condition": [{"title": "OnlyLifecycleObject",
                       "expression": f"resource.name == 'projects/_/buckets/{BUCKET}/objects/{OBJECT}'"}]},
}
RUNTIME = {f"google_cloud_run_v2_service.{s}[0]": f"offertrack-stg-{s}" for s in SERVICES}
RUNTIME.update({"google_cloud_run_v2_job.migrate[0]": JOB, "google_cloud_run_v2_job.auth_mail[0]": MAIL_JOB})
REVISION = "TRAFFIC_TARGET_ALLOCATION_TYPE_REVISION"
# Provider outputs can be unknown on update. Unknown inputs, including any
# unknown subtree of template, scaling or traffic, must never pass the guard.
OUTPUTS = {"conditions", "create_time", "creator", "effective_annotations", "effective_labels", "etag",
           "execution_count", "generation", "id", "last_modifier", "latest_created_execution",
           "latest_created_revision", "latest_ready_revision", "observed_generation", "reconciling",
           "terminal_condition", "terraform_labels", "traffic_statuses", "update_time", "uri", "urls"}


def unknown(value):
    if isinstance(value, dict):
        return any(unknown(item) for item in value.values())
    if isinstance(value, list):
        return any(unknown(item) for item in value)
    return value is not False


def verify_bootstrap(entry):
    address, change = entry["address"], entry["change"]
    require(address in BOOTSTRAP and entry["type"] == address.split(".")[0], "Unexpected bootstrap resource")
    expected = BOOTSTRAP[address]
    after = dict(change["after"])
    outputs = {"id", "etag"}
    if "role_id" in expected:
        outputs.update({"name", "deleted"})
        name = f"projects/{PROJECT}/roles/{OPERATION_ROLE}"
        require(after.get("name", name) == name and after.get("id", name) == name and not after.get("deleted"),
                "Unexpected bootstrap role")
    else:
        # Optional provider descriptions have no effect on IAM evaluation.
        after["condition"] = [{k: v for k, v in c.items() if k != "description"}
                              for c in after.get("condition") or []]
    before = change.get("before")
    require((not before or all(before.get(k) == expected[k] for k in ("project", "role_id", "bucket") if k in expected))
            and not unknown({k: v for k, v in change["after_unknown"].items() if k not in outputs})
            and all(after.get(key) == value for key, value in expected.items()),
            "Bootstrap requires the exact staging role, principals and lifecycle object condition")


def maintenance_shape(edge, enabled):
    """Remove only the exact maintenance rules. All other routing must compare equal."""
    result = {k: v for k, v in edge.items() if k not in {"path_matcher", "fingerprint"}}
    matchers = edge["path_matcher"]
    require(len(matchers) == 2 and {m["name"] for m in matchers} == {"web", "core"}, "Unexpected edge matchers")
    for matcher in matchers:
        rules = matcher["route_rules"]
        gates = [rule for rule in rules if rule["priority"] == 1000]
        require(len(gates) == int(enabled), "Maintenance must change on both browser matchers")
        if gates:
            gate, = gates
            match, = gate["match_rules"]
            action, = gate["route_action"]
            policy, = action["fault_injection_policy"]
            abort, = policy["abort"]
            require(match["prefix_match"] == "/" and not any(v for k, v in match.items() if k != "prefix_match")
                    and abort["http_status"] == 503 and abort["percentage"] == 100,
                    "Unexpected maintenance rule")
        result[matcher["name"]] = dict(matcher, route_rules=[r for r in rules if r not in gates])
    return result


def image(value, job):
    template, = value["template"]
    if job:
        template, = template["template"]
    container, = template["containers"]
    digest = container["image"]
    require(re.fullmatch(rf"{REGION}-docker\.pkg\.dev/{PROJECT}/offertrack/(core-api|ai-service|web)@sha256:[0-9a-f]{{64}}",
                         digest), "Runtime image must be an immutable staging digest")
    return digest


def revision_resets(plan):
    """Keep a deployed name only if resetting that name is the entire input diff."""
    revisions = {}
    for entry in plan["resource_changes"]:
        address, change = entry["address"], entry["change"]
        if address not in RUNTIME or entry["type"] != "google_cloud_run_v2_service" or change["actions"] != ["update"]:
            continue
        before, after = ({k: v for k, v in change[side].items() if k not in OUTPUTS} for side in ("before", "after"))
        previous, = before["template"]
        proposed, = after["template"]
        revision = previous.get("revision")
        if not revision or proposed.get("revision"):
            continue
        require(not unknown({k: v for k, v in change["after_unknown"].items() if k not in OUTPUTS}),
                "Unknown runtime input; resolve it and replan")
        if before == dict(after, template=[dict(proposed, revision=revision)]):
            name = RUNTIME[address]
            require(re.fullmatch(name + "-[a-z0-9-]+", revision), "Unexpected deployed revision")
            revisions[name.removeprefix("offertrack-stg-")] = revision
    return revisions


def classify(plan, domain, bootstrap=False):
    require(plan["format_version"].split(".")[0] == "1" and plan["applyable"] is True and plan["errored"] is False
            and (bootstrap or plan["complete"] is True) and not plan.get("deferred_changes")
            and not plan.get("action_invocations"), "Unsupported, incomplete or inapplicable plan")
    variables = plan["variables"]
    for key, expected in (("project_id", PROJECT), ("project_number", NUMBER), ("region", REGION),
                          ("staging_base_domain", domain), ("enable_cloud_run_runtime", True)):
        require(type(variables[key]["value"]) is type(expected) and variables[key]["value"] == expected,
                "Plan does not target the existing staging runtime")
    kinds, changes = set(), {}
    require(not revision_resets(plan), "Unresolved deployment revision drift; discard plan")
    for entry in plan["resource_changes"]:
        address, change = entry["address"], entry["change"]
        actions = change["actions"]
        require(not entry.get("previous_address") and not change.get("importing"), "Split state moves and imports")
        if bootstrap and (actions != ["no-op"] or address in BOOTSTRAP) and entry["mode"] == "managed":
            verify_bootstrap(entry)
        if actions == ["no-op"] or (entry["mode"] == "data" and actions == ["read"]):
            continue
        require(entry["mode"] == "managed" and actions in (["create"], ["update"])
                and address not in changes, "Unsupported action or replacement")
        before, after = change.get("before"), change["after"]
        if entry["type"].endswith("_iam_member") or entry["type"] == "google_project_iam_custom_role":
            require(re.fullmatch(r"google_[a-z0-9_]+\.[a-z0-9_]+(?:\[.*\])?", address)
                    and address.startswith(entry["type"] + ".") and after.get("project", PROJECT) == PROJECT,
                    "Unexpected IAM change")
            kinds.add("iam")
        else:
            require(address in RUNTIME or address == EDGE, "Unrecognized resource change; split the plan")
            require(actions == ["update"] and before["project"] == after["project"] == PROJECT,
                    "Only in-place staging updates are supported")
            outputs = {"fingerprint"} if address == EDGE else OUTPUTS
            require(not unknown({k: v for k, v in change["after_unknown"].items() if k not in outputs}),
                    "Unknown runtime input; resolve it and replan")
            if address == EDGE:
                enabled = variables["auth_maintenance_enabled"]["value"]
                require(type(enabled) is bool and before["name"] == after["name"] == "offertrack-stg-browser"
                        and maintenance_shape(before, not enabled) == maintenance_shape(after, enabled),
                        "Only an isolated maintenance toggle is supported")
                kinds.add("close" if enabled else "open")
            else:
                job = RUNTIME[address] in {JOB, MAIL_JOB}
                require(variables["auth_maintenance_enabled"]["value"] is True,
                        "Runtime changes require maintenance to remain enabled")
                require(before["name"] == after["name"] == RUNTIME[address]
                        and before["location"] == after["location"] == REGION
                        and all(before.get(key) == after.get(key) for key in ("client", "client_version"))
                        and image(before, job) == image(after, job), "Unexpected runtime identity or image change")
                if not job:
                    require(not after["template"][0].get("revision"), "Runtime changes require an unnamed revision")
                    target, = before["traffic"]
                    require(before["traffic"] == after["traffic"] and target["type"] == REVISION
                            and target["percent"] == 100 and not target.get("tag") and target["revision"]
                            and before["scaling"] == after["scaling"],
                            "Deploy a verified explicit revision first; Terraform cannot change traffic or scaling")
                kinds.add("runtime")
        changes[address] = change
    require(len(kinds) == 1, "Split IAM, maintenance and runtime changes into separate plans")
    return kinds.pop(), changes


def check_owner(controller):
    state, generation = controller.store.read()
    require(controller.locked and state["lock"] == dict(controller.owner, operation="terraform")
            and generation == controller.generation, "Lifecycle owner or generation changed; stop and inspect")


def pause_and_drain(controller):
    check_owner(controller)
    controller.no_migrations()
    controller.pause_mail()
    controller.budget(MAIL_DISPATCH_GRACE_SECONDS)
    controller.pause(MAIL_DISPATCH_GRACE_SECONDS)
    controller.wait_jobs_idle()
    controller.save(mail_release=None)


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
    check_owner(controller)
    if kind == "iam":
        return
    controller.no_migrations()
    maintenance = controller.maintenance_enabled()
    if kind != "runtime":
        expected = kind == "close" if applied else kind == "open"
        require(maintenance == expected, "Maintenance does not match the saved plan")
        if kind == "close":
            check_owner(controller)
            return
    else:
        require(maintenance, "Enable maintenance in a separate apply first")
    controller.require_active_lease(0 if applied else 20)
    require(controller.sql_idle(), "Pending SQL operation; reconcile ON first")
    controller.preflight()
    services = controller.verify_active_runtime()
    require(controller.http.health(f"https://api.staging.{controller.domain}/actuator/health/readiness", {}, "UP"),
            "Serving Core database readiness failed")
    if kind == "open":
        schedule = controller.schedule()
        controller.check_schedule(schedule)
        require(schedule["state"] == "ENABLED" and controller.mail_release_matches(services["core"], controller.mail_job()),
                "Successful mail-aware deployment required before reopening")
    for address, change in changes.items():
        if address not in RUNTIME:
            continue
        before = change["before"]
        name = RUNTIME[address]
        job = name in {JOB, MAIL_JOB}
        if job:
            value = controller.api("GET", RUN + PARENT + "/jobs/" + name)
            require(value["name"] == PARENT + "/jobs/" + name and controller.job_ready(value), "Job is not ready")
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
    if kind == "runtime" and not before_pause:
        require(controller.mail_idle() and controller.state.get("mail_release") is None, "Mail fence is missing")
    require(controller.maintenance_enabled() == maintenance, "Maintenance changed during validation")
    controller.no_migrations()
    sql = controller.sql()
    require(controller.sql_idle() and sql["state"] == "RUNNABLE" and sql["settings"]["activationPolicy"] == "ALWAYS",
            "SQL must be running and idle")
    controller.require_active_lease(0 if applied else 20)
    check_owner(controller)


def terraform(command, *args, bootstrap=False):
    # Mirror the local git tf-staging alias without shell interpolation. Do not
    # inherit debug logging or command injection through Terraform CLI options.
    env = {k: v for k, v in os.environ.items() if not k.startswith(("TF_LOG", "TF_CLI_ARGS", "TF_REATTACH_PROVIDERS"))}
    env.update(TF_IN_AUTOMATION="1", TF_WORKSPACE="default")
    for key in ("GOOGLE_IMPERSONATE_SERVICE_ACCOUNT", "GOOGLE_BACKEND_IMPERSONATE_SERVICE_ACCOUNT"):
        if bootstrap:
            env.pop(key, None)  # Privileged foundation operator's ADC.
        else:
            env[key] = INFRA
    result = subprocess.run(["terraform", f"-chdir={ROOT}", command, *args],
                            capture_output=True, stdin=subprocess.DEVNULL, env=env, timeout=900)
    require(result.returncode == 0, f"Terraform {command} failed; diagnostics withheld, inspect privately and replan")
    return result.stdout


def acquire(controller, generation=None):
    controller.acquire("terraform", expected_generation=generation)
    print(f"staging-apply: owner={controller.owner['id']} generation={controller.generation}", flush=True)


def run_plan(controller, domain, var_file, *, bootstrap=False):
    require(re.fullmatch(r"[a-zA-Z0-9_-]+\.local\.tfvars", var_file), "Use an ignored staging .local.tfvars basename")
    if not bootstrap:
        # Review is read-only. Even a completed intervening operation changes
        # the GCS generation, invalidating approval before any side effects.
        state, generation = controller.store.read()
        require(state["lock"] is None, "Terraform or GitHub owns staging; wait for release and replan")
    targets = [f"-target={name}" for name in sorted(BOOTSTRAP)] if bootstrap else []
    with tempfile.TemporaryDirectory(prefix="staging-") as directory:
        path = Path(directory) / "apply.tfplan"

        def create_plan(revisions):
            terraform("plan", "-input=false", f"-var-file={var_file}", f"-out={path}", *targets,
                      "-var=unchanged_service_revisions=" + json.dumps(revisions), bootstrap=bootstrap)
            digest = hashlib.sha256(path.read_bytes()).digest()
            plan = json.loads(terraform("show", "-json", str(path), bootstrap=bootstrap))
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
        kind, changes = classify(plan, domain, bootstrap)
        print(f"staging-apply: class={kind} resources={len(changes)}")
        for address, change in changes.items():
            # Only fixed bootstrap values or provider field names, never raw plan values.
            if bootstrap:
                print("  ", change["actions"][0], address, json.dumps(BOOTSTRAP[address]))
            else:
                fields = sorted(key for key, value in change["after"].items()
                                if re.fullmatch("[a-z_]+", key) and (change.get("before") or {}).get(key) != value)
                print("  ", change["actions"][0], address.split("[", 1)[0], ", ".join(fields))
        require(input("Type apply to approve this plan: ") == "apply", "Plan declined")
        require(hashlib.sha256(path.read_bytes()).digest() == digest, "Saved plan changed; refusing apply")
        if not bootstrap:
            acquire(controller, generation)
            controller.budget(900)
            if kind == "runtime":
                prerequisites(controller, kind, changes, before_pause=True)
                pause_and_drain(controller)
            prerequisites(controller, kind, changes)
        require(hashlib.sha256(path.read_bytes()).digest() == digest, "Saved plan changed; refusing apply")
        if not bootstrap:
            controller.budget(900)
            controller.phase = "applying"
        terraform("apply", "-input=false", str(path), bootstrap=bootstrap)
        if not bootstrap:
            prerequisites(controller, kind, changes, applied=True)
            controller.phase = "verified"


def reserve_recovery(controller, prior):
    controller.shutdown_resources()
    require(controller.maintenance_enabled(), "Close maintenance first")
    writes = controller.state.get("run_writes", {})
    write = writes.get("core")
    if write:
        require(isinstance(prior, str) and re.fullmatch("offertrack-stg-core-[a-z0-9-]+", prior),
                "Supply the previously verified Core revision to --reserve-recovery")
        ready_revision(controller, "core", prior)
        controller.run_operation("core", write)
        core = controller.service("core")
        scaling = core.get("scaling", {})
        require(controller.invariant(core) == write["invariant"]
                and controller.scaling_limits_match(write["scaling"], scaling, write["enabled"]),
                "Unexpected Core template, routing or scaling change")
        # Authorize just this routing delta. Preserve the template, latest
        # revision, scaling limits and operation ID across the manual rollback.
        route = {"revision": prior, "percent": 100}
        expected = dict(core, traffic=[dict(route, type=REVISION)], trafficStatuses=[route])
        approved = dict(write, invariant=controller.invariant(expected), scaling=scaling,
                        generation=str(max(int(write["generation"]), int(core["generation"]) + 1)))
    pause_and_drain(controller)
    controller.phase = "reserved"
    if write:
        controller.save(phase="recover-core", run_writes=dict(writes, core=approved))


def recover(controller, owner_id, generation):
    controller.state, controller.generation = controller.store.read()
    require(controller.state["lock"] == {"identity": INFRA, "operation": "terraform", "id": owner_id}
            and controller.generation == generation, "Recovery requires the exact local owner and current generation")
    require(input("Confirm owner and all child processes stopped, no outstanding cloud operations. Type the owner ID: ")
            == owner_id, "Recovery cancelled")
    controller.locked = True
    check_owner(controller)
    controller.shutdown_resources()
    require(controller.sql_idle() and all(controller.settled(s, allow_failed=True) for s in SERVICES),
            "Reconciliation outstanding; retain the lock")
    if controller.state.get("mail_release") is None:
        controller.pause_mail()
        controller.wait_jobs_idle()
    changes = {}
    if controller.state["phase"] == "recover-core":
        writes = dict(controller.state["run_writes"])
        write = writes.pop("core")
        controller.run_operation("core", write)
        core = controller.settled("core", allow_failed=True)
        require(core and controller.maintenance_enabled() and controller.state.get("mail_release") is None
                and int(core["generation"]) >= int(write["generation"])
                and controller.invariant(core) == write["invariant"] and core.get("scaling", {}) == write["scaling"],
                "Core rollback is incomplete or changed more than the approved route")
        ready_revision(controller, "core", serving(core))
        changes = {"phase": "validate", "run_writes": writes}
    check_owner(controller)
    controller.release(**changes)


def guarded(controller, var_file, reserve=False):
    try:
        if reserve:
            acquire(controller)
            reserve_recovery(controller, reserve)
        else:
            run_plan(controller, controller.domain, var_file)
    finally:
        if controller.phase in {"applying", "reserved"}:
            # The provider or a detached CLI child can outlive a failed apply.
            # Do not let another writer in on ambiguous failure or interruption.
            print(f"staging-apply: lock retained owner={controller.owner['id']} generation={controller.generation}; "
                  "follow operator recovery", file=sys.stderr)
            if controller.phase == "applying" and controller.state.get("mail_release") is None:
                check_owner(controller)
                controller.pause_mail_after_failure()
        else:
            controller.release()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--bootstrap-iam", action="store_true")
    mode.add_argument("--reserve-recovery", nargs="?", const=True, metavar="PRIOR")
    mode.add_argument("--recover", nargs=2, metavar=("OWNER", "GENERATION"))
    parser.add_argument("--var-file", default="runtime.local.tfvars")
    args = parser.parse_args()
    domain = os.environ.get("STAGING_BASE_DOMAIN", "")
    try:
        if args.bootstrap_iam:
            run_plan(None, domain, args.var_file, bootstrap=True)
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
                recover(controller, *args.recover)
            else:
                guarded(controller, args.var_file, args.reserve_recovery)
    except (Exception, KeyboardInterrupt) as error:
        detail = str(error) if isinstance(error, Failure) else "Interrupted or invalid input/response; inspect lock before retry"
        print(f"staging-apply: {detail}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
