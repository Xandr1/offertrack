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
from lifecycle import (BUCKET, INFRA, JOB, MAIL_JOB, NUMBER, OBJECT, PROJECT, REGION,
                       SERVICES, Lifecycle)
from maintenance import DEPLOYMENT_GATE, GATE_OWNERS, MANUAL_GATE

ROOT = Path(__file__).resolve().parents[2] / "infra/terraform/staging"
EDGE = "google_compute_url_map.browser[0]"
OPERATION_ROLE = "offertrackStgLifecycleOperation"
EDGE_ROLES = {
    "google_project_iam_custom_role.deployment_edge": (
        "offertrackStgDeploymentEdge", {"compute.urlMaps.get", "compute.urlMaps.update", "compute.backendServices.use"}),
    "google_project_iam_custom_role.deployment_edge_operation": (
        "offertrackStgEdgeOperation", {"compute.globalOperations.get"}),
}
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
ACCOUNT = rf"[a-z0-9-]+@{PROJECT}\.iam\.gserviceaccount\.com"
IAM_SCOPES = {
    "google_project_iam_custom_role": dict(project=PROJECT, role_id=r"[a-zA-Z0-9_.]+"),
    "google_project_iam_member": dict(project=PROJECT),
    "google_cloud_run_v2_service_iam_member": dict(project=PROJECT, location=REGION, name=r"offertrack-stg-[a-z0-9-]+"),
    "google_cloud_run_v2_job_iam_member": dict(project=PROJECT, location=REGION, name=r"offertrack-stg-[a-z0-9-]+"),
    "google_artifact_registry_repository_iam_member": dict(project=PROJECT, location=REGION, repository="offertrack"),
    "google_secret_manager_secret_iam_member": dict(project=PROJECT, secret_id=r"offertrack-stg-[a-z0-9-]+"),
    "google_service_account_iam_member": dict(service_account_id=rf"projects/{PROJECT}/serviceAccounts/{ACCOUNT}"),
    "google_storage_bucket_iam_member": dict(bucket=BUCKET),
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


def unknown_paths(value, path=()):
    if isinstance(value, (dict, list)):
        children = value.items() if isinstance(value, dict) else enumerate(value)
        for key, child in children:
            yield from unknown_paths(child, path + (key,))
    elif value is not False:
        yield path, value


def unknown(value, outputs=()):
    return any(not path or path[0] not in outputs for path, _ in unknown_paths(value))


def verify_bootstrap(entry):
    address, change = entry["address"], entry["change"]
    require(entry["type"] == address.split(".")[0], "Unexpected bootstrap resource")
    expected = BOOTSTRAP[address]
    after = dict(change["after"])
    if "role_id" in expected:
        name = f"projects/{PROJECT}/roles/{OPERATION_ROLE}"
        require(after.get("name", name) == name and after.get("id", name) == name and not after.get("deleted"),
                "Unexpected bootstrap role")
    else:
        # Optional provider descriptions have no effect on IAM evaluation.
        after["condition"] = [{k: v for k, v in c.items() if k != "description"}
                              for c in after.get("condition") or []]
    before = dict(change.get("before") or {})
    if "bucket" in expected:
        # Google records b/<name> when it reads a bucket IAM member.
        for value in (before, after):
            if value.get("bucket") == f"b/{BUCKET}":
                value["bucket"] = BUCKET
    require((not before or all(before.get(k) == expected[k] for k in ("project", "role_id", "bucket") if k in expected))
            and all(after.get(key) == value for key, value in expected.items()),
            "Bootstrap requires the exact staging role, principals and lifecycle object condition")


def verify_edge_role(entry, create_allowed):
    role_id, permissions = EDGE_ROLES[entry["address"]]
    name = f"projects/{PROJECT}/roles/{role_id}"
    change = entry["change"]
    role = change["after"]
    require(entry["type"] == "google_project_iam_custom_role" and entry["mode"] == "managed"
            and ((change["actions"] == ["no-op"] and change["before"] == role)
                 or (create_allowed and change["actions"] == ["create"] and change["before"] is None))
            and role.get("project") == PROJECT and role.get("role_id") == role_id
            and role.get("name", name) == role.get("id", name) == name and not role.get("deleted")
            and role.get("stage", "GA") == "GA" and isinstance(role.get("permissions"), list)
            and sorted(role["permissions"]) == sorted(permissions)
            and not unknown(change.get("before_sensitive", {})) and not unknown(change.get("after_sensitive", {})),
            "Expected exact staging edge roles. Use --bootstrap-edge-roles for creation only")


def iam_summary(resource, value):
    # Omit free text, Terraform instance keys and arbitrary IAM conditions.
    patterns = IAM_SCOPES[resource]
    require(all(re.fullmatch(pattern, value.get(k) or "") for k, pattern in patterns.items()), "Unsupported IAM scope")
    scope = {k: value[k] for k in patterns}
    if "role_id" in scope:
        permissions, stage = value.get("permissions"), value.get("stage")
        require(isinstance(permissions, list) and permissions and (stage is None or re.fullmatch("[A-Z]+", stage))
                and all(re.fullmatch(r"[a-zA-Z0-9_.]+", p) for p in permissions),
                "Unsupported IAM permissions")
        return dict(scope, stage=stage, permissions=sorted(permissions))
    member, role = value.get("member") or "", value.get("role") or ""
    if role in {f"projects/{PROJECT}/roles/{name}" for name, _ in EDGE_ROLES.values()}:
        require(resource == "google_project_iam_member"
                and member == f"serviceAccount:offertrack-stg-deployer@{PROJECT}.iam.gserviceaccount.com",
                "Unexpected deployment edge principal")
    if role == f"projects/{PROJECT}/roles/offertrackStgDeploymentEdge":
        require(len(value.get("condition") or []) == 1, "Missing deployment edge condition")
        condition, = value["condition"]
        expression = condition["expression"]
        require(condition["title"] == "OnlyStagingBrowserResource"
                and re.fullmatch(rf"resource\.name == 'projects/{PROJECT}/global/"
                                 r"(urlMaps/offertrack-stg-browser|backendServices/offertrack-stg-(web|core)-(candidate|stable))'",
                                 expression), "Unsupported deployment edge grant")
        return dict(scope, member=member, role=role, condition=expression)
    require(not value.get("condition") and re.fullmatch(rf"(projects/{PROJECT}/)?roles/[a-zA-Z0-9_.]+", role)
            and re.fullmatch(rf"serviceAccount:{ACCOUNT}"
                             rf"|principalSet://iam\.googleapis\.com/projects/{NUMBER}/locations/global/"
                             r"workloadIdentityPools/offertrack-github/attribute\.[a-z_]+/[a-z0-9:-]+", member),
            "Unsupported IAM grant or condition")
    return dict(scope, member=member, role=role)


def maintenance_shape(edge, priority, *, keep_gates=False):
    """Remove only the exact maintenance rules. All other routing must compare equal."""
    result = {k: v for k, v in edge.items() if k not in {"path_matcher", "fingerprint"}}
    matchers = edge["path_matcher"]
    require(len(matchers) == 2 and {m["name"] for m in matchers} == {"web", "core"}, "Unexpected edge matchers")
    for matcher in matchers:
        rules = matcher["route_rules"]
        gates = [rule for rule in rules if rule["priority"] in GATE_OWNERS]
        require([r["priority"] for r in gates] == ([] if priority is None else [priority]),
                "Unexpected maintenance ownership; redeploy or take over both matchers first")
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
        if keep_gates and gates:
            result[matcher["name"]]["gate"] = dict(gate, priority=MANUAL_GATE)
    return result


def check_maintenance_inputs(change, enabled):
    allowed = {("fingerprint",)}
    # Google 7.45 can compute an omitted max_stream_duration when adding a
    # route action. Only the new 503 rules validated by maintenance_shape qualify.
    if enabled is True:
        for i, matcher in enumerate(change["after"].get("path_matcher", [])):
            for j, rule in enumerate(matcher.get("route_rules", [])):
                actions = rule.get("route_action", [])
                if (rule.get("priority") == MANUAL_GATE and len(actions) == 1
                        and actions[0].get("max_stream_duration") in (None, [])):
                    allowed.add(("path_matcher", i, "route_rules", j, "route_action", 0, "max_stream_duration"))
    require(all(flag is True and path in allowed for path, flag in unknown_paths(change["after_unknown"])),
            "Unknown maintenance input; resolve it and replan")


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
        require(not unknown(change["after_unknown"], OUTPUTS),
                "Unknown runtime input; resolve it and replan")
        if before == dict(after, template=[dict(proposed, revision=revision)]):
            name = RUNTIME[address]
            require(re.fullmatch(name + "-[a-z0-9-]+", revision), "Unexpected deployed revision")
            revisions[name.removeprefix("offertrack-stg-")] = revision
    return revisions


def classify(plan, domain, bootstrap=False, *, edge_roles=False):
    require(plan["format_version"].split(".")[0] == "1" and plan["errored"] is False
            and (bootstrap or edge_roles or plan["complete"] is True) and not plan.get("deferred_changes")
            and not plan.get("action_invocations"), "Unsupported, incomplete or inapplicable plan")
    if edge_roles:
        require(not bootstrap and sorted(e["address"] for e in plan["resource_changes"]) == sorted(EDGE_ROLES)
                and all(c["actions"] == ["no-op"] for c in plan.get("output_changes", {}).values()),
                "Only the two deployment edge roles can be bootstrapped")
    variables = plan["variables"]
    for key, expected in (("project_id", PROJECT), ("project_number", NUMBER), ("region", REGION),
                          ("staging_base_domain", domain), ("enable_cloud_run_runtime", True)):
        require(type(variables[key]["value"]) is type(expected) and variables[key]["value"] == expected,
                "Plan does not target the existing staging runtime")
    require(not revision_resets(plan), "Unresolved deployment revision drift; discard plan")
    kinds, changes = set(), {}
    for entry in plan["resource_changes"]:
        address, change = entry["address"], entry["change"]
        actions = change["actions"]
        require(not entry.get("previous_address") and not change.get("importing"), "Split state moves and imports")
        if address in BOOTSTRAP:
            verify_bootstrap(entry)
        if address in EDGE_ROLES:
            verify_edge_role(entry, edge_roles)
        if actions == ["no-op"]:
            require(not unknown(change.get("after_unknown", {})), "Unknown no-op inputs")
            continue
        if entry["mode"] == "data" and actions == ["read"]:
            continue
        require(entry["mode"] == "managed" and actions in (["create"], ["update"])
                and address not in changes, "Unsupported action or replacement")
        require(not bootstrap or address in BOOTSTRAP, "Unexpected bootstrap resource")
        changes[address] = change
        before, after = change.get("before"), change["after"]
        if entry["type"] in IAM_SCOPES:
            require(re.fullmatch(r"google_[a-z0-9_]+\.[a-z0-9_]+(?:\[.*\])?", address)
                    and address.startswith(entry["type"] + ".") and after.get("project", PROJECT) == PROJECT,
                    "Unexpected IAM change")
            outputs = {"id", "etag"}
            if entry["type"] == "google_project_iam_custom_role":
                outputs.update({"name", "deleted"})
            require(not unknown(change["after_unknown"], outputs)
                    and not unknown(change.get("before_sensitive", {})) and not unknown(change.get("after_sensitive", {})),
                    "Unknown or sensitive IAM inputs; resolve and replan")
            kinds.add("iam")
            continue
        require(address in RUNTIME or address == EDGE, "Unrecognized resource change; split the plan")
        require(actions == ["update"] and before["project"] == after["project"] == PROJECT,
                "Only in-place staging updates are supported")
        if address == EDGE:
            enabled = variables["auth_maintenance_enabled"]["value"]
            claim = enabled and any(r["priority"] == DEPLOYMENT_GATE
                                    for m in before["path_matcher"] for r in m["route_rules"])
            check_maintenance_inputs(change, enabled and not claim)
            previous = DEPLOYMENT_GATE if claim else None if enabled else MANUAL_GATE
            require(type(enabled) is bool and before["name"] == after["name"] == "offertrack-stg-browser"
                    and maintenance_shape(before, previous, keep_gates=claim)
                    == maintenance_shape(after, MANUAL_GATE if enabled else None, keep_gates=claim),
                    "Only an isolated maintenance toggle is supported")
            kinds.add("claim" if claim else "close" if enabled else "open")
            continue
        require(not unknown(change["after_unknown"], OUTPUTS),
                "Unknown runtime input; resolve it and replan")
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
    if not changes:
        require((edge_roles or plan["complete"] is True) and plan["applyable"] is False
                and all(e["change"]["actions"] == ["no-op"] for e in plan["resource_changes"])
                and all(c["actions"] == ["no-op"] for c in plan.get("output_changes", {}).values()),
                "Incomplete or ambiguous empty plan")
        return None, {}
    require(plan["applyable"] is True, "Plan is inapplicable")
    require(len(kinds) == 1, "Split IAM, maintenance and runtime changes into separate plans")
    return kinds.pop(), changes


def check_owner(controller):
    state, generation = controller.store.read()
    lock = state["lock"] or {}
    require(controller.locked and lock.get("operation") == "terraform" and lock.get("id") == controller.owner["id"]
            and generation == controller.generation, "Lifecycle owner or generation changed; stop and inspect")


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
        check_owner(controller)
        return
    controller.require_settled_edge()
    if kind in {"close", "claim"}:
        expected = "manual" if applied else "deployment" if kind == "claim" else None
        require(controller.edge.read()[1] == expected, "Maintenance does not match the saved plan")
        controller.no_migrations()
        check_owner(controller)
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


def run_plan(controller, domain, var_file, *, bootstrap=False, edge_roles=False):
    require(not (bootstrap and edge_roles), "Choose one bootstrap scope")
    require(re.fullmatch(r"[a-zA-Z0-9_-]+\.local\.tfvars", var_file), "Use an ignored staging .local.tfvars basename")
    if not bootstrap:
        # Review is read-only. Even a completed intervening operation changes
        # the GCS generation, invalidating approval before any side effects.
        state, generation = controller.store.read()
        require(state["lock"] is None, "Terraform or GitHub owns staging; wait for release and replan")
    scope = EDGE_ROLES if edge_roles else BOOTSTRAP if bootstrap else {}
    targets = [f"-target={name}" for name in sorted(scope)]
    with tempfile.TemporaryDirectory(prefix="staging-") as directory:
        path = Path(directory) / "apply.tfplan"

        def create_plan(revisions):
            terraform("plan", "-input=false", f"-var-file={var_file}", f"-out={path}", *targets,
                      "-var=unchanged_service_revisions=" + json.dumps(revisions), bootstrap=bool(scope))
            digest = hashlib.sha256(path.read_bytes()).digest()
            plan = json.loads(terraform("show", "-json", str(path), bootstrap=bool(scope)))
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
        kind, changes = classify(plan, domain, bootstrap, edge_roles=edge_roles)
        if not changes:
            print("No changes")
            return
        print(f"staging-apply: class={kind} resources={len(changes)}")
        for address, change in changes.items():
            resource = address.split("[", 1)[0]
            if address in BOOTSTRAP:
                resource, summary = address, json.dumps(BOOTSTRAP[address])
            elif kind == "iam":
                values = [change["before"], change["after"]] if change.get("before") else [change["after"]]
                summary = " -> ".join(json.dumps(iam_summary(resource.split(".")[0], value)) for value in values)
            else:
                fields = sorted(key for key, value in change["after"].items()
                                if re.fullmatch("[a-z_]+", key) and (change.get("before") or {}).get(key) != value)
                summary = ", ".join(fields)
            print("  ", change["actions"][0], resource, summary)
        require(input("Type apply to approve this plan: ") == "apply", "Plan declined")
        require(hashlib.sha256(path.read_bytes()).digest() == digest, "Saved plan changed; refusing apply")
        if bootstrap:
            terraform("apply", "-input=false", str(path), bootstrap=True)
            return
        acquire(controller, generation)
        controller.budget(900)
        if kind == "runtime":
            prerequisites(controller, kind, changes, before_pause=True)
            controller.pause_and_drain()
        prerequisites(controller, kind, changes)
        if kind == "runtime":
            controller.save(mail_release=None)
        require(hashlib.sha256(path.read_bytes()).digest() == digest, "Saved plan changed; refusing apply")
        controller.budget(900)
        controller.phase = "applying"
        terraform("apply", "-input=false", str(path), bootstrap=edge_roles)
        prerequisites(controller, kind, changes, applied=True)
        controller.phase = "verified"


def recovery_digest(controller, core):
    # Both routes need a durable check even when Terraform left no lifecycle PATCH.
    snapshot = [core.get("uid"), core.get("ingress"), core.get("defaultUriDisabled"), core.get("invokerIamDisabled"),
                core.get("scaling", {}), controller.invariant(core)]
    return hashlib.sha256(json.dumps(snapshot, sort_keys=True).encode()).hexdigest()


def reserve_recovery(controller, core, prior, write):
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
    check_owner(controller)
    controller.no_migrations()
    controller.pause_and_drain()
    current = controller.service("core")
    require(controller.maintenance_enabled() and controller.sql_idle() and current["generation"] == core["generation"]
            and recovery_digest(controller, current) == proof["original"], "Staging changed during the recovery drain")
    controller.phase = "reserved"
    controller.save(lock=dict(controller.state["lock"], recovery=proof), mail_release=None, **changes)
    print(f"staging-apply: reserved owner={controller.owner['id']} generation={controller.generation}", flush=True)


def recover(controller, owner_id=None, generation=None, prior=None):
    if owner_id:
        controller.state, controller.generation = controller.store.read()
        require(controller.generation == generation and (controller.state["lock"] or {}).get("id") == owner_id,
                "Recovery requires the exact local owner and current generation")
        require(input("Confirm owner and children stopped and operations terminal. Type the owner ID: ") == owner_id,
                "Recovery cancelled")
        controller.locked = True
    check_owner(controller)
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
        return reserve_recovery(controller, core, prior, write)
    if controller.state.get("mail_release") is None:
        controller.pause_mail()
        controller.wait_jobs_idle()
    check_owner(controller)
    controller.release(**changes)


def guarded(controller, var_file, reserve=None, *, edge_roles=False, recover_edge=False):
    try:
        if recover_edge:
            acquire(controller)
            controller.recover_edge()
            print("staging-apply: pending URL map write reconciled. Maintenance verified on both hosts")
        elif reserve:
            acquire(controller)
            recover(controller, prior=reserve)
        else:
            run_plan(controller, controller.domain, var_file, edge_roles=edge_roles)
    finally:
        if controller.phase == "applying":
            # The provider or a detached CLI child can outlive a failed apply.
            # Do not let another writer in on ambiguous failure or interruption.
            print(f"staging-apply: lock retained owner={controller.owner['id']} generation={controller.generation}; "
                  "follow operator recovery", file=sys.stderr)
            if controller.state.get("mail_release") is None:
                check_owner(controller)
                controller.pause_mail_after_failure()
        elif controller.phase != "reserved":
            controller.release()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--bootstrap-iam", action="store_true")
    mode.add_argument("--bootstrap-edge-roles", action="store_true")
    mode.add_argument("--recover-edge", action="store_true")
    parser.add_argument("--reserve-recovery", metavar="PRIOR")
    parser.add_argument("--recover", nargs=2, metavar=("OWNER", "GENERATION"))
    parser.add_argument("--var-file", default="runtime.local.tfvars")
    args = parser.parse_args()
    if (args.bootstrap_iam or args.bootstrap_edge_roles or args.recover_edge) and (args.recover or args.reserve_recovery is not None):
        parser.error("Bootstrap and edge reconciliation cannot be combined with Core or lock recovery")
    if args.reserve_recovery is not None and not re.fullmatch("offertrack-stg-core-[a-z0-9-]+", args.reserve_recovery):
        parser.error("Supply the previously verified Core revision")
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
                recover(controller, *args.recover, prior=args.reserve_recovery)
            else:
                guarded(controller, args.var_file, args.reserve_recovery,
                        edge_roles=args.bootstrap_edge_roles, recover_edge=args.recover_edge)
    except (Exception, KeyboardInterrupt) as error:
        detail = str(error) if isinstance(error, Failure) else "Interrupted or invalid input/response; inspect lock before retry"
        print(f"staging-apply: {detail}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
