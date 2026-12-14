#!/usr/bin/env python3
"""Report OSV findings and fail on Critical groups with a confirmed fix."""

import argparse
import json
import math
import os
import re
import subprocess
import sys
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path

CUTOFFS = ((9, "Critical"), (7, "High"), (4, "Medium"), (0, "Low"))
RANGE_TYPES = {"npm": {"SEMVER", "ECOSYSTEM"}, "PyPI": {"ECOSYSTEM"}, "Maven": {"ECOSYSTEM"}}
EVENTS = {"introduced", "fixed", "last_affected", "limit"}


class PolicyError(Exception):
    pass


def parse_score(value):
    if isinstance(value, bool):
        return None
    try:
        score = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return score if math.isfinite(score) and 0 <= score <= 10 else None


def array(value):
    if not isinstance(value, list):
        raise PolicyError("Expected an array in the OSV report.")
    return value


def object_value(value):
    if not isinstance(value, dict):
        raise PolicyError("Expected an object in the OSV report.")
    return value


def string(value):
    if not isinstance(value, str) or not value.strip():
        raise PolicyError("Expected a non-empty string in the OSV report.")
    return value


def strings(value):
    return [string(item) for item in array(value)]


def unique_keys(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise PolicyError("Duplicate key in OSV-Scanner JSON.")
    return result


def invalid_constant(_):
    raise PolicyError("Invalid numeric constant in OSV-Scanner JSON.")


def identity(package):
    package = object_value(package)
    ecosystem, name = string(package.get("ecosystem")), string(package.get("name"))
    if ecosystem == "PyPI":
        name = re.sub(r"[-_.]+", "-", name).lower()
    return ecosystem, name


@dataclass
class Finding:
    ecosystem: str
    package: str
    installed: str
    ids: list[str]
    score: float | None
    advisories: list


def load_advisories(package):
    advisories = []
    for record in array(package.get("vulnerabilities", [])):
        record = object_value(record)
        ids = {string(record.get("id")), *strings(record.get("aliases", []))}
        affected = []
        for item in array(record.get("affected", [])):
            item = object_value(item)
            ranges = []
            for entry in array(item.get("ranges", [])):
                entry = object_value(entry)
                events = []
                for event in array(entry.get("events")):
                    event = object_value(event)
                    if len(event) != 1 or not EVENTS.intersection(event):
                        raise PolicyError("Invalid OSV range event.")
                    kind, version = next(iter(event.items()))
                    events.append((kind, string(version)))
                if not events:
                    raise PolicyError("OSV range events must not be empty.")
                ranges.append((string(entry.get("type")), events))
            affected.append((identity(item.get("package")), ranges, strings(item.get("versions", []))))
        advisories.append((ids, affected if "withdrawn" not in record else []))
    return advisories


def group_advisories(ids, advisories):
    # OSV aliases are transitive. Only connect records from this package entry.
    matches = []
    remaining = list(advisories)
    while True:
        unmatched = []
        for record_ids, affected in remaining:
            if ids.intersection(record_ids):
                matches.append(affected)
                ids.update(record_ids)
            else:
                unmatched.append((record_ids, affected))
        if len(unmatched) == len(remaining):
            return matches
        remaining = unmatched


def load_findings(path: Path):
    try:
        contents = path.read_text(encoding="utf-8")
    except OSError as error:
        raise PolicyError("Missing OSV-Scanner result file.") from error
    if not contents.strip():
        raise PolicyError("OSV-Scanner produced an empty result file.")
    try:
        document = json.loads(contents, object_pairs_hook=unique_keys, parse_constant=invalid_constant)
    except ValueError as error:
        raise PolicyError("Invalid OSV-Scanner JSON.") from error
    if not isinstance(document, dict) or not isinstance(document.get("results"), list):
        raise PolicyError("OSV-Scanner JSON must contain a results array.")

    findings = []
    for result in document["results"]:
        for package in array(object_value(result).get("packages")):
            package = object_value(package)
            ecosystem, name = identity(package.get("package"))
            installed = string(package["package"].get("version"))
            advisories = load_advisories(package)
            groups = array(package.get("groups"))
            if not groups:
                raise PolicyError("OSV packages with findings must have groups.")
            for group in groups:
                group = object_value(group)
                ids = strings(group.get("ids"))
                if not ids:
                    raise PolicyError("OSV group IDs must be a non-empty array.")
                aliases = set(strings(group.get("aliases", [])))
                matches = group_advisories(aliases.union(ids), advisories)
                findings.append(Finding(ecosystem, name, installed, ids,
                                        parse_score(group.get("max_severity")), matches))
    return findings


def applicable_entries(finding):
    for advisory in finding.advisories:
        yield [(ranges, versions) for package, ranges, versions in advisory
               if package == (finding.ecosystem, finding.package)]


def version_ranks(findings):
    versions = defaultdict(set)
    for finding in findings:
        if finding.ecosystem not in RANGE_TYPES:
            continue
        for entries in applicable_entries(finding):
            for ranges, listed in entries:
                versions[finding.ecosystem].update([finding.installed, *listed])
                for kind, events in ranges:
                    if kind in RANGE_TYPES[finding.ecosystem]:
                        versions[finding.ecosystem].update(version for _, version in events)
    if not versions:
        return {}
    try:
        result = subprocess.run(
            ["go", "run", "-mod=readonly", "."],
            cwd=Path(__file__).resolve().with_name("version-order"),
            input=json.dumps({key: sorted(values) for key, values in versions.items()}),
            capture_output=True, encoding="utf-8", check=True, timeout=120,
        )
        return json.loads(result.stdout)
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        raise PolicyError("Ecosystem version ordering failed; check the pinned Go tool and module.") from error


@dataclass
class Interval:
    start: int
    end: int | float
    inclusive_end: bool = False
    fixed: str | None = None

    def contains(self, rank):
        return self.start <= rank and (rank < self.end or self.inclusive_end and rank == self.end)


def intervals(events, ranks):
    ordered = []
    limits = []
    kinds = {kind for kind, _ in events}
    if "introduced" not in kinds or {"fixed", "last_affected"} <= kinds:
        return None
    for kind, version in events:
        if kind == "introduced" and version == "0":
            rank = 0  # OSV beginning-of-time sentinel, before any real version.
        elif kind == "limit" and version == "*":
            rank = math.inf
        else:
            rank = ranks.get(version)
            if rank is None:
                return None
        if kind == "limit":
            limits.append(rank)
        else:
            ordered.append((rank, kind, version))
    limit = max(limits, default=math.inf)
    start = None
    result = []
    for rank, kind, version in sorted(ordered):
        if kind == "introduced":
            if start is not None:
                return None
            start = rank
        else:
            if start is None or rank < start or (rank == start and kind == "fixed"):
                return None
            result.append(Interval(start, min(rank, limit), kind == "last_affected" and rank < limit,
                                   version if kind == "fixed" and rank <= limit else None))
            start = None
    if start is not None:
        result.append(Interval(start, limit))
    return result or None


def fix_status(finding, ordering):
    ranks = ordering.get(finding.ecosystem, {})
    installed = ranks.get(finding.installed)
    if installed is None:
        return "Indeterminate", None, "No comparable matching advisory versions"

    candidates = []
    found_applicable = False
    unsupported = False
    for entries in applicable_entries(finding):
        known = []
        listed = set()
        for ranges, versions in entries:
            listed.update(ranks.get(version) for version in versions)
            for kind, events in ranges:
                parsed = (intervals(events, ranks) if kind in RANGE_TYPES[finding.ecosystem] else None)
                if parsed is None:
                    unsupported = True
                else:
                    known.extend(parsed)
        applicable = [interval for interval in known if interval.contains(installed)]
        found_applicable |= bool(applicable) or installed in listed
        for interval in applicable:
            fixed = interval.fixed
            if fixed and ranks[fixed] not in listed and not any(other.contains(ranks[fixed]) for other in known):
                candidates.append(fixed)
    if candidates:
        return "Confirmed", min(candidates, key=lambda version: (ranks[version], version)), "Advisory fixed event closes the installed version's affected interval"
    if found_applicable and not unsupported:
        return "No applicable fix", None, "Applicable metadata has no confirmed newer fixed version"
    return "Indeterminate", None, "Missing, unsupported, or non-applicable advisory metadata"


def severity(score):
    return (
        "Unknown"
        if score is None
        else next(name for minimum, name in CUTOFFS if score >= minimum)
    )


def safe(value):
    return re.sub(r"[^a-zA-Z0-9._+!@:/-]", "?", value[:160])


def write_summary(path: Path, findings, ordering):
    buckets = {name: [] for name in ("Critical", "High", "Medium", "Low", "Unknown")}
    blocking = 0
    for finding in findings:
        level = severity(finding.score)
        status, fixed, reason = fix_status(finding, ordering)
        blocking += level == "Critical" and fixed is not None
        buckets[level].append((finding, status, fixed, reason))

    lines = ["## OSV dependency scan (advisory)", "",
             f"**Total groups:** {len(findings)}",
             f"**Critical groups with a confirmed fix:** {blocking}", ""]
    for name, bucket in buckets.items():
        lines.append(f"**{name} findings:** {len(bucket)}")
        for finding, status, fixed, reason in bucket:
            ids = ", ".join(f"`{safe(advisory)}`" for advisory in finding.ids)
            version = f" (`{safe(fixed)}`)" if fixed else ""
            score = finding.score if finding.score is not None else "unknown"
            lines.append(
                f"- `{safe(finding.ecosystem)}` `{safe(finding.package)}` "
                f"`{safe(finding.installed)}` · {ids} · CVSS `{score}` · {status}{version}. {reason}."
            )
        lines.append("")
    with path.open("a", encoding="utf-8") as summary:
        summary.write("\n".join(lines))
    return blocking


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--results", type=Path, required=True)
    parser.add_argument("--scanner-exit-code", type=int, required=True)
    parser.add_argument(
        "--summary", type=Path, default=os.environ.get("GITHUB_STEP_SUMMARY")
    )
    args = parser.parse_args()
    if args.summary is None:
        raise PolicyError("No GitHub Actions summary path was provided.")
    if args.scanner_exit_code not in (0, 1):
        raise PolicyError(
            f"Unexpected OSV-Scanner exit code: {args.scanner_exit_code}."
        )
    findings = load_findings(args.results)
    if bool(findings) != (args.scanner_exit_code == 1):
        raise PolicyError("OSV-Scanner exit code and findings disagree.")
    blocking = write_summary(args.summary, findings, version_ranks(findings))
    print(f"OSV groups: {len(findings)}. Critical groups with a confirmed fix: {blocking}.")
    return int(blocking > 0)


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except PolicyError as error:
        print(f"OSV scan or evaluation error: {error}", file=sys.stderr)
        raise SystemExit(2) from None
    except Exception:
        print("OSV evaluation error: could not process results or write the summary.", file=sys.stderr)
        raise SystemExit(2) from None
