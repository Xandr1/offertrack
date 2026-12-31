"""Temporary browser maintenance on a Terraform-managed global URL map."""

import re
from copy import deepcopy
from urllib.parse import urlencode

from cloud import ApiFailure, require


# Priority is visible in both Compute and Terraform. The provider drops
# route-rule descriptions. Change both matchers in one conditional write.
MANUAL_GATE = 1000
DEPLOYMENT_GATE = 1001
GATE_OWNERS = {MANUAL_GATE: "manual", DEPLOYMENT_GATE: "deployment"}
URL_MAP_OPERATION_SECONDS = 90
ROUTING_PROPAGATION_SECONDS = 180
OPERATION_NAME = r"[a-zA-Z0-9_-]{1,128}"
FAULT = {"abort": {"httpStatus": 503, "percentage": 100}}
PROBES = {
    "web": {"/login"},
    "core": {"/actuator/health", "/actuator/health/liveness", "/actuator/health/readiness",
             "/actuator/health/dependencies"},
}


class BrowserEdge:
    def __init__(self, client, project, prefix, hosts):
        self.client, self.hosts = client, hosts
        self.name = prefix + "-browser"
        self.root = f"projects/{project}/global"
        self.base = f"https://compute.googleapis.com/compute/v1/{self.root}"
        self.url = f"{self.base}/urlMaps/{self.name}"
        self.backend = f"{self.root}/backendServices/{prefix}-"

    def check_probes(self, name, rules):
        require(sorted(r["priority"] for r in rules) == [10, 20], "Unexpected maintenance bypass")
        for rule in rules:
            candidate = rule["priority"] == 10
            backend = self.backend + name + ("-candidate" if candidate else "-stable")
            headers = {(":method", "GET")}
            if candidate:
                headers.add(("x-offertrack-route", "candidate"))
            matches = rule["matchRules"]
            require(rule["service"].endswith("/" + backend) and not rule.get("routeAction")
                    and len(matches) == len(PROBES[name])
                    and {m.get("fullPathMatch") for m in matches} == PROBES[name],
                    "Browser deployment probes differ from Terraform")
            for match in matches:
                actual = match.get("headerMatches", [])
                require(not any(v for k, v in match.items() if k not in {"fullPathMatch", "headerMatches"})
                        and len(actual) == len(headers)
                        and not any(h.get("invertMatch") for h in actual)
                        and {(h["headerName"].lower(), h.get("exactMatch")) for h in actual} == headers,
                        "Unexpected maintenance bypass")

    def read(self):
        edge = self.client.api("GET", self.url)
        matchers = edge.get("pathMatchers", [])
        require(edge.get("name") == self.name and edge.get("fingerprint") and len(matchers) == 2
                and len(edge.get("hostRules", [])) == 2
                and {r["pathMatcher"]: r["hosts"] for r in edge["hostRules"]} == {k: [v] for k, v in self.hosts.items()}
                and {m.get("name") for m in matchers} == set(PROBES),
                "Browser edge differs from Terraform maintenance contract")
        owners = set()
        for matcher in matchers:
            name, rules = matcher["name"], matcher["routeRules"]
            require(matcher["defaultService"].endswith("/" + self.backend + name + "-stable"),
                    "Unexpected default browser backend")
            self.check_probes(name, [r for r in rules if r["priority"] not in GATE_OWNERS])
            gates = [r for r in rules if r["priority"] in GATE_OWNERS]
            if not gates:
                owners.add(None)
                continue
            require(len(gates) == 1 and len(gates[0]["matchRules"]) == 1, "Ambiguous maintenance rule")
            gate = gates[0]
            match = gate["matchRules"][0]
            action = gate["routeAction"]
            require(gate["service"].endswith("/" + self.backend + "core-stable")
                    and match.get("prefixMatch") == "/" and not any(v for k, v in match.items() if k != "prefixMatch")
                    and action.get("faultInjectionPolicy") == FAULT
                    and not any(v for k, v in action.items() if k not in {"faultInjectionPolicy", "maxStreamDuration"})
                    and not any(v for k, v in gate.items() if k not in {"priority", "matchRules", "service", "routeAction"}),
                    "Browser edge maintenance rule is inconsistent")
            owners.add(GATE_OWNERS[gate["priority"]])
        require(len(owners) == 1, "Browser services disagree on maintenance ownership; reconcile through Terraform")
        return edge, owners.pop()

    def prepare(self, edge, enabled, request_id):
        matchers = deepcopy(edge["pathMatchers"])
        service = next(m["defaultService"] for m in matchers if m["name"] == "core")
        for matcher in matchers:
            if enabled:
                matcher["routeRules"].append({"priority": DEPLOYMENT_GATE, "service": service,
                                              "matchRules": [{"prefixMatch": "/"}],
                                              "routeAction": {"faultInjectionPolicy": FAULT}})
            else:
                matcher["routeRules"] = [r for r in matcher["routeRules"] if r["priority"] != DEPLOYMENT_GATE]
        return self.url + "?" + urlencode({"requestId": request_id}), {
            "fingerprint": edge["fingerprint"], "pathMatchers": matchers,
        }

    def submit(self, url, body):
        # Budget and ownership were checked immediately before crossing this boundary.
        operation = self.client.http.request("PATCH", url, token=self.client.token, body=body)
        name = operation.get("name", "")
        require(isinstance(name, str) and re.fullmatch(OPERATION_NAME, name), "Invalid URL map operation")
        return name

    def check_operation(self, result, request_id):
        require(result.get("clientOperationId") == request_id
                and result.get("targetLink") in {self.url, self.url.replace("compute.googleapis.com", "www.googleapis.com")}
                and result.get("status") in {"PENDING", "RUNNING", "DONE"},
                "Unexpected URL map operation identity or status")

    def find_operation(self, request_id):
        # Only the existing infra identity may list operations after a lost acknowledgement.
        query = urlencode({"filter": f'clientOperationId = "{request_id}"',
                           "fields": "nextPageToken,items(name,targetLink,clientOperationId,status)"})
        matches = list(self.client.pages(f"{self.base}/operations?{query}", "items"))
        require(len(matches) == 1, "Cannot identify a unique URL map operation. Keep the pending write")
        result, = matches
        self.check_operation(result, request_id)
        return result["name"]

    def wait(self, write):
        name = write["operation"]
        require(name, "Missing URL map acknowledgement. Use the guarded --recover-edge procedure")

        def finished():
            result = self.client.api("GET", f"{self.base}/operations/{name}")
            self.check_operation(result, write["request_id"])
            require(result.get("name") == name, "URL map operation name changed")
            return result if result["status"] == "DONE" else None

        result = self.client.poll(finished, URL_MAP_OPERATION_SECONDS, "URL map update")
        return "error" not in result and not result.get("httpErrorStatusCode") and not result.get("httpErrorMessage")

    def verify(self, owner, *, offline=False, propagation_seconds=ROUTING_PROPAGATION_SECONDS):
        require(not offline or owner, "Cannot verify open traffic while OFF")

        def routed():
            for name, path in (("web", "/register"), ("core", "/auth/csrf")):
                for headers in ({}, {"X-OfferTrack-Route": "candidate"}):
                    self.client.budget()
                    try:
                        status = self.client.http.request("GET", "https://" + self.hosts[name] + path,
                                                          headers=headers, json_response=False)
                    except ApiFailure as error:
                        status = error.status
                    if status != (503 if owner else 200):
                        return False
            if offline:
                return True
            self.client.budget()
            if not self.client.http.health("https://" + self.hosts["web"] + "/login", {}, None):
                return False
            self.client.budget()
            return self.client.http.health("https://" + self.hosts["core"] + "/actuator/health/readiness", {}, "UP")

        self.client.poll(routed, propagation_seconds, "browser routing propagation")
        require(self.read()[1] == owner, "Browser maintenance changed during propagation")
