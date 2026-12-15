#!/usr/bin/env python3
"""Report OSV findings and fail on Critical groups with a confirmed fix."""

import argparse
import json
import math
import os
import re
import sys
from dataclasses import dataclass
from pathlib import Path

try:
    from packaging.utils import canonicalize_name
    from packaging.version import InvalidVersion, Version as PyPIVersion
    from semver import Version as NpmVersion
    from univers.maven import Version as MavenVersion
except Exception:
    print("OSV evaluation error: comparator dependencies are unavailable; install scripts/osv/requirements.txt.",
          file=sys.stderr)
    raise SystemExit(2) from None

CUTOFFS = ((9, "Critical"), (7, "High"), (4, "Medium"), (0, "Low"))
RANGE_TYPES = {"npm": {"SEMVER", "ECOSYSTEM"}, "PyPI": {"ECOSYSTEM"}, "Maven": {"ECOSYSTEM"}}
EVENTS = {"introduced", "fixed", "last_affected", "limit"}
BOUNDARY_ORDER = {"fixed": 0, "introduced": 1, "last_affected": 2}
MAVEN_CONCRETE = re.compile(
    r"([0-9]+(?:\.[0-9]+)*)"
    r"(?:([.-]?)([a-zA-Z]+)(?:(-?[0-9]+)(?:-([a-zA-Z]+))?)?)?"
)
Version = NpmVersion | PyPIVersion | MavenVersion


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
        name = canonicalize_name(name)
    return ecosystem, name


@dataclass(frozen=True)
class Event:
    kind: str
    version: str


@dataclass(frozen=True)
class Range:
    kind: str
    events: list[Event]


@dataclass(frozen=True)
class Affected:
    package: tuple[str, str] | None
    ranges: list[Range]
    versions: list[str]


@dataclass(frozen=True)
class Advisory:
    ids: set[str]
    affected: list[Affected]


@dataclass(frozen=True)
class Finding:
    ecosystem: str
    package: str
    installed: str
    ids: list[str]
    score: float | None
    advisories: list[Advisory]


def load_range(entry):
    entry = object_value(entry)
    events = []
    for event in array(entry.get("events")):
        event = object_value(event)
        if len(event) != 1 or not EVENTS.intersection(event):
            raise PolicyError("Invalid OSV range event.")
        kind, version = next(iter(event.items()))
        events.append(Event(kind, string(version)))
    if not events:
        raise PolicyError("OSV range events must not be empty.")
    kinds = {event.kind for event in events}
    if "introduced" not in kinds:
        raise PolicyError("OSV range must contain an introduced event.")
    if {"fixed", "last_affected"} <= kinds:
        raise PolicyError("OSV range cannot contain both fixed and last_affected events.")
    return Range(string(entry.get("type")), events)


def load_advisories(package):
    advisories = []
    for record in array(package.get("vulnerabilities", [])):
        record = object_value(record)
        ids = {string(record.get("id")), *strings(record.get("aliases", []))}
        affected = []
        for item in array(record.get("affected", [])):
            item = object_value(item)
            ranges = [load_range(entry) for entry in array(item.get("ranges", []))]
            key = identity(item["package"]) if "package" in item else None
            affected.append(Affected(key, ranges, strings(item.get("versions", []))))
        if "withdrawn" in record:
            string(record["withdrawn"])
        else:
            advisories.append(Advisory(ids, affected))
    return advisories


def group_advisories(ids, advisories):
    # OSV aliases are transitive. Only connect records from this package entry.
    matches = []
    remaining = list(advisories)
    while True:
        unmatched = []
        for advisory in remaining:
            if ids.intersection(advisory.ids):
                matches.append(advisory)
                ids.update(advisory.ids)
            else:
                unmatched.append(advisory)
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
        yield from (entry for entry in advisory.affected
                    if entry.package == (finding.ecosystem, finding.package))


def parse_version(ecosystem: str, raw: str) -> Version | None:
    if ecosystem == "npm":
        try:
            return NpmVersion.parse(raw.removeprefix("v"))
        except ValueError:
            return None
    if ecosystem == "PyPI":
        try:
            return PyPIVersion(raw)
        except InvalidVersion:
            return None
    if ecosystem == "Maven" and len(raw) <= 512:
        match = MAVEN_CONCRETE.fullmatch(raw)
        if match:
            release, qualifier_separator, qualifier, ordinal, suffix = match.groups()
            if qualifier is None:
                return MavenVersion(release)
            # Normalizing a separated ordinal can change how Maven orders dotted qualifiers and shorthands.
            if ordinal and ordinal.startswith("-") and (qualifier_separator == "." or len(qualifier) == 1):
                return None
            # Normalize verified spellings before comparing with univers.
            qualifier = "final" if qualifier.lower() == "release" else qualifier
            ordinal = (ordinal or "").removeprefix("-")
            normalized = f"{release}-{qualifier}{ordinal}"
            if suffix:
                normalized += "-final" if suffix.lower() == "release" else f"-{suffix}"
            return MavenVersion(normalized)
    return None


@dataclass(frozen=True)
class Interval:
    start: Version | None
    end: Version | None
    inclusive_end: bool
    fixed: str | None

    def contains(self, version: Version) -> bool:
        return (self.start is None or self.start <= version) and (
            self.end is None or version < self.end or self.inclusive_end and version == self.end)


def intervals(version_range: Range, ecosystem: str) -> list[Interval] | None:
    boundaries = []
    limits = []
    unlimited = False
    for event in version_range.events:
        if event.kind == "introduced" and event.version == "0":
            boundaries.append((None, event))
        elif event.kind == "limit" and event.version == "*":
            unlimited = True
        else:
            version = parse_version(ecosystem, event.version)
            if version is None:
                return None
            if event.kind == "limit":
                limits.append(version)
            else:
                boundaries.append((version, event))
    limit = None if unlimited else max(limits, default=None)
    boundaries.sort(key=lambda pair: (pair[0] is not None, pair[0], BOUNDARY_ORDER[pair[1].kind]))
    start = None
    opened = False
    result = []
    for version, event in boundaries:
        if event.kind == "introduced":
            if opened:
                return None
            start, opened = version, True
        else:
            if not opened or (version == start and event.kind == "fixed"):
                return None
            truncated = limit is not None and version >= limit
            result.append(Interval(start, limit if truncated else version,
                                   event.kind == "last_affected" and not truncated,
                                   event.version if event.kind == "fixed" and (limit is None or version <= limit) else None))
            opened = False
    if opened:
        result.append(Interval(start, limit, False, None))
    return result or None


def fix_status(finding: Finding):
    installed = parse_version(finding.ecosystem, finding.installed)
    if installed is None:
        return "Indeterminate", None, "Installed version or ecosystem is unsupported"

    known = []
    listed = []
    for entry in applicable_entries(finding):
        for raw in entry.versions:
            version = parse_version(finding.ecosystem, raw)
            if version is None:
                return "Indeterminate", None, "Matching advisory has an unsupported listed version"
            listed.append(version)
        for version_range in entry.ranges:
            parsed = (intervals(version_range, finding.ecosystem)
                      if version_range.kind in RANGE_TYPES[finding.ecosystem] else None)
            if parsed is None:
                return "Indeterminate", None, "Matching advisory has an unsupported or ambiguous range"
            known.extend(parsed)

    applicable = [interval for interval in known if interval.contains(installed)]
    candidates = []
    conflict = False
    for interval in applicable:
        if interval.fixed is None or interval.end is None:
            continue
        version = interval.end
        if version in listed or any(other.contains(version) for other in known):
            conflict = True
        else:
            candidates.append((version, interval.fixed))
    if candidates:
        _, fixed = min(candidates, key=lambda candidate: candidate[0])
        return "Confirmed", fixed, "Advisory fixed event closes the installed version's affected interval"
    if conflict:
        return "Indeterminate", None, "Matching advisories still identify the proposed fixed version as affected"
    if applicable or installed in listed:
        return "No applicable fix", None, "Applicable metadata has no published fixed version for this interval"
    return "Indeterminate", None, "Missing or non-applicable advisory metadata"


def severity(score):
    return (
        "Unknown"
        if score is None
        else next(name for minimum, name in CUTOFFS if score >= minimum)
    )


def safe(value):
    return re.sub(r"[^a-zA-Z0-9._+!@:/-]", "?", value[:160])


def write_summary(path: Path, findings):
    buckets = {name: [] for name in ("Critical", "High", "Medium", "Low", "Unknown")}
    blocking = 0
    for finding in findings:
        level = severity(finding.score)
        status, fixed, reason = fix_status(finding)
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
    blocking = write_summary(args.summary, findings)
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
