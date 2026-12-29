"""Pure guard checks for saved staging Terraform plans."""

import json
import re
from enum import Enum

from cloud import require
from lifecycle_state import (BUCKET, INFRA, JOB, MAIL_JOB, NUMBER, OBJECT, PROJECT, REGION,
                             SERVICES)
from maintenance import DEPLOYMENT_GATE, GATE_OWNERS, MANUAL_GATE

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


class PlanMode(Enum):
    # Targets, Terraform provider/backend impersonation, lifecycle lock.
    NORMAL = (), INFRA, True
    LIFECYCLE_BOOTSTRAP = tuple(sorted(BOOTSTRAP)), None, False
    EDGE_ROLE_BOOTSTRAP = tuple(sorted(EDGE_ROLES)), None, True

    def __init__(self, targets, impersonate, requires_lock):
        self.targets = targets
        self.impersonate = impersonate
        self.requires_lock = requires_lock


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


def classify(plan, domain, mode=PlanMode.NORMAL):
    require(plan["format_version"].split(".")[0] == "1" and plan["errored"] is False
            and (mode.targets or plan["complete"] is True) and not plan.get("deferred_changes")
            and not plan.get("action_invocations"), "Unsupported, incomplete or inapplicable plan")
    if mode is PlanMode.EDGE_ROLE_BOOTSTRAP:
        require(tuple(sorted(e["address"] for e in plan["resource_changes"])) == mode.targets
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
            verify_edge_role(entry, mode is PlanMode.EDGE_ROLE_BOOTSTRAP)
        if actions == ["no-op"]:
            require(not unknown(change.get("after_unknown", {})), "Unknown no-op inputs")
            continue
        if entry["mode"] == "data" and actions == ["read"]:
            continue
        require(entry["mode"] == "managed" and actions in (["create"], ["update"])
                and address not in changes, "Unsupported action or replacement")
        require(not mode.targets or address in mode.targets, "Unexpected bootstrap resource")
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
        require((mode is PlanMode.EDGE_ROLE_BOOTSTRAP or plan["complete"] is True) and plan["applyable"] is False
                and all(e["change"]["actions"] == ["no-op"] for e in plan["resource_changes"])
                and all(c["actions"] == ["no-op"] for c in plan.get("output_changes", {}).values()),
                "Incomplete or ambiguous empty plan")
        return None, {}
    require(plan["applyable"] is True, "Plan is inapplicable")
    require(len(kinds) == 1, "Split IAM, maintenance and runtime changes into separate plans")
    return kinds.pop(), changes


def review_changes(kind, changes):
    """Expose only validated IAM details and changed field names for operator review."""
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
        yield change["actions"][0], resource, summary
