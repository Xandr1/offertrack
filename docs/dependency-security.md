# Dependency security baseline

This document covers the source dependency OSV policy. The independent
production-image Trivy policy, including the non-blocking accepted residual
risk for HIGH/CRITICAL findings without an upstream fix, is documented in
[Production container images](container-images.md#container-vulnerability-policy).

Dependabot source dependency and GitHub Actions configurations retain their
security-update groups and zero version-update PR limits. Docker is the explicit
exception. Weekly version updates for the three application base images may
appear without a CVE, including digest-only rebuilds. Image variants, immutable
pins, native OS package maintenance and required review are documented in
[runtime image maintenance](container-images.md#runtime-image-maintenance).

**OSV dependency scan (advisory)** runs pinned OSV-Scanner 2.3.8 on every pull
request, including source-only changes. Use `workflow_dispatch` for diagnostics.
There is no scheduled or push scan. Advisories published between PRs can go
undetected until the next PR scan or an explicit diagnostic run.

The evaluator counts `packages[].groups[]` once per package entry. It uses
finite numeric or string `max_severity` scores in the CVSS range 0–10. Critical
starts at 9.0, High at 7.0, Medium at 4.0, and Low at 0.0. Missing or unusable
scores appear as Unknown.

| Scan outcome | Evaluator exit | Advisory check |
| --- | --- | --- |
| Valid clean report, scanner exit 0 | 0 | Pass |
| Valid findings, scanner exit 1, no Critical group with a confirmed applicable fix | 0 | Pass with findings |
| Valid findings, scanner exit 1, at least one Critical group with a confirmed applicable fix | 1 | Fail |
| Unexpected scanner exit, missing or malformed report, exit/report mismatch, or evaluator failure such as a missing or broken comparator | 2 | Fail as a technical error |

The workflow captures the scanner exit, refuses pre-existing reports, and runs
evaluation and upload even if an earlier step fails. A green check can still
contain vulnerabilities, and a red check requires reading the policy result or
technical diagnostic. The summary shows severity counts, package, ecosystem,
installed version, advisory IDs, score, fix status, and applicable fixed version
when known. The raw report is retained for three days.

Fix confirmation follows transitive aliases within each package entry and
ignores withdrawn records. It requires a newer `fixed` event closing the
interval that contains the installed version. Matching advisory ranges and
version lists can disqualify a candidate if they still mark it as affected.
The evaluator reports the earliest remaining advisory boundary in ecosystem order.
An earlier patch, another version line, `last_affected`, `limit`, or a versions
list alone cannot confirm a fix.

“No applicable fix” means the evidence identifies the installed release as
affected without a published patch for its interval. “Indeterminate” covers
unresolved conflicts and missing, unsupported, or non-applicable evidence.
Malformed event structure fails the scan with exit 2, even if another advisory
contains a confirmed fix. Fixability describes published advisory evidence
independently of automatic resolution in OfferTrack's dependency graph.
See the [OSV range specification](https://ossf.github.io/osv-schema/#affectedranges-field).

### Local evaluator setup

From the repository root, create a dedicated Python 3.11 environment, install
the shared pip pin, then install the wheel pins and hashes from
`scripts/osv/requirements.txt`. The workflow and Dependabot policy contract tests use `ruamel.yaml`
in safe YAML 1.2 mode. The evaluator itself uses the comparator wheels.

```bash
evaluator_env="$(mktemp -d)"
python3.11 -m venv "$evaluator_env"
"$evaluator_env/bin/python" -m pip --disable-pip-version-check install \
  --only-binary=:all: --require-hashes -r apps/ai-service/requirements-pip.txt
"$evaluator_env/bin/python" -m pip --disable-pip-version-check install \
  --only-binary=:all: --require-hashes -r scripts/osv/requirements.txt
PATH="" "$evaluator_env/bin/python" scripts/osv/tests/test-evaluate-results.py
```

In PowerShell with Python 3.11 on PATH, use the same commands with
`$evaluatorEnv = Join-Path $env:TEMP 'offertrack-osv-evaluator'`, `python -m venv
$evaluatorEnv`, and `& "$evaluatorEnv/Scripts/python.exe"` as the environment's
Python command. Tests and evaluation run offline after setup. Run
`scripts/osv/evaluate-results.py` with that Python, the saved JSON report, the
original scanner exit code, and a summary path.

The evaluator uses `semver` for npm, including prerelease precedence and
build metadata equivalence, and `packaging` for PyPI PEP 440 versions and project
name normalization. It uses `univers.maven.Version` for Maven's dotted numeric
releases with an optional alphabetic qualifier and ordinal. A multi-letter
qualifier can use a hyphen before its ordinal, as in `2.0-rc-1`. An
ordinal can be followed by one alphabetic suffix, as in `22.0-rc1-android`. These
forms, dotted qualifiers with attached ordinals, and the `RELEASE` alias were
checked against Maven 3.9.15 `ComparableVersion`. A dot before the qualifier
combined with a hyphen before its ordinal, as in `2.0.rc-1`, is indeterminate
even with a trailing suffix because normalization can change Maven's ordering.
Maven strings over 512 characters, constraints,
wildcards, placeholders, and qualifier forms outside this subset are
indeterminate. An unsupported listed version in a matching advisory leaves
the group indeterminate. Comparison supports npm
`SEMVER` ranges and `ECOSYSTEM` ranges for these three ecosystems, including
the OSV `introduced: "0"` sentinel. Git ranges, wildcard package names,
ambiguous event sequences, unsupported versions, and other ecosystems cannot
establish a fix.

The scan covers:

- the complete pnpm resolution in `pnpm-lock.yaml`;
- a resolved Maven inventory, including test scope, generated from
  `dependency:tree` in OSV custom-lock format;
- the Python runtime lock, `apps/ai-service/pylock.toml`; and
- the Python runtime-plus-test lock, `apps/ai-service/pylock.test.toml`.

The pnpm 12 lockfile is split into environment and project documents by
`scripts/osv/split-pnpm-lockfile.sh`. Both documents are explicit scanner
inputs; an unexpected lockfile layout fails before scanning.

The historical baseline verified locally with OSV-Scanner 2.3.8 on 2026-11-15 was:

- blocking Critical findings: **0** (down from 6 before remediation);
- non-blocking High findings: **11**;
- non-blocking Medium findings: **8**;
- Low or unknown-severity findings: **0**;
- ignored advisory IDs: **0**; and
- raw findings: **19**, including repeated packages across the two Python locks.

The scanner returned 1 for the remaining findings and the then-current evaluator
returned 0.

## Accepted risk

The repository's `osv-scanner.toml` contains no ignored advisory IDs.
Reviewed exceptions remain supported when
they have an advisory ID and `ignoreUntil` expiry. Exceptions are still removed
by OSV-Scanner before this evaluator runs; the evaluator does not reimplement
ignore or expiry enforcement. Exceptions must not be extended merely to keep CI
green.

## Temporary JavaScript overrides

Use the pnpm version pinned in root `package.json`. `pnpm-workspace.yaml` explicitly
requires registry releases to be at least 1440 minutes (24 hours) old, sets
`minimumReleaseAgeStrict: true` to reject unsatisfied age constraints, and sets
`minimumReleaseAgeIgnoreMissingTime: false` to reject undated releases. There
are no freshness exclusions; frozen installs retain pnpm's lockfile policy
verification. `allowBuilds` is the build-script policy, with scripts for
`sharp` and `unrs-resolver` explicitly disabled.

The following overrides retain the reviewed fixed versions. Convergence
selectors (`package@`) pin only dependency edges whose declared semver ranges
accept the target. `@babel/core@`, `form-data@`, `handlebars@`, `nanoid@`, and `postcss@` use
this form; the two old PostCSS selectors converge on one target. The separate
`brace-expansion` and `js-yaml` selectors retain fixes for two major versions,
which a single convergence selector cannot express. `browserslist@<=4.28.6`
retains its explicit vulnerable range. The `sharp` pin remains unconditional as
a reviewed security baseline. Changing that reviewed target is a separate
dependency update.

These security overrides are temporary:

| Override | Advisory | Introduced by | Remove when |
| --- | --- | --- | --- |
| `@babel/core@` -> 7.29.6 | `GHSA-4x5r-pxfx-6jf8` | Jest/ts-jest | The supported upstream graph resolves 7.29.6 or later without the override. |
| `brace-expansion` 1.1.14 -> 1.1.18 and 5.0.6 -> 5.0.9 | `GHSA-mh99-v99m-4gvg`, `GHSA-rgw5-rvv9-x895` | `minimatch` 3.x and 10.x through ESLint and Jest | Both supported `minimatch` branches resolve their corresponding fixed `brace-expansion` release. |
| `form-data@` -> 4.0.6 | `GHSA-hmw2-7cc7-3qxx` | `jest-environment-jsdom` -> `jsdom` | jsdom's supported graph resolves 4.0.6 or later. |
| `handlebars@` -> 4.7.10 | `GHSA-8r5x-fm3f-whwj`, `GHSA-p8wg-vrv2-v86f` | `ts-jest` | The supported ts-jest graph resolves 4.7.10 or later without the override. |
| `baseline-browser-mapping` 2.10.32 -> 2.11.21 | `GHSA-w5vr-8v7q-w6rv` | Next/browserslist | The supported graph resolves 2.11.21 or later without the override. |
| `js-yaml` 3.14.2 -> 3.15.2 | `GHSA-h67p-54hq-rp68`, `GHSA-5p4m-2wfm-xmqj`, `GHSA-2883-xcg3-v3hh` | Jest coverage -> `@istanbuljs/load-nyc-config` | The Jest coverage graph resolves a fixed 3.x release or removes it. |
| `js-yaml` 4.1.1 -> 4.3.2 | `GHSA-h67p-54hq-rp68`, `GHSA-5p4m-2wfm-xmqj`, `GHSA-2883-xcg3-v3hh` | ESLint | The supported ESLint graph resolves 4.3.2 or later. |
| `nanoid@` -> 3.3.18 | `GHSA-28wg-ghj8-5hjv`, `GHSA-2v37-7h3g-55p8` | PostCSS | The supported PostCSS graph resolves 3.3.18 or later without the override. |
| `postcss@` -> 8.5.23 (replaces the 8.4.31 and 8.5.15 selectors) | `GHSA-qx2v-qp2m-jg93`, `GHSA-r28c-9q8g-f849`, `GHSA-fxqj-rqcc-2cmp` | Next and Tailwind CSS | Both supported requesters resolve 8.5.23 or later. |
| `sharp` -> 0.35.5 | `GHSA-f88m-g3jw-g9cj`, `GHSA-wq5f-xc86-pv6w` | Next | The supported Next graph resolves a fixed Sharp release without the override. |

After regeneration, a frozen pnpm install resolved each fixed version. Frontend
lint, typecheck, all 49 Jest suites (336 tests), and the Next production build
passed in the CI Node/pnpm toolchain. Remove an override only after the same
checks and no Critical group with a confirmed applicable fix remains.

On 2026-11-15, the Next.js upgrade to 16.4.1 addressed the Critical
image-optimization and cache-function RCE advisories
[`GHSA-2464-fhr4-w9xw`](https://github.com/vercel/next.js/security/advisories/GHSA-2464-fhr4-w9xw)
and [`GHSA-673q-mjm6-r5xr`](https://github.com/vercel/next.js/security/advisories/GHSA-673q-mjm6-r5xr).
See the [Web manifest](../apps/web/package.json) for the current Next.js and
`eslint-config-next` versions.
The Handlebars override fixes the two Critical JavaScript-injection advisories
in the test dependency graph. The OSV threshold, scan coverage, fail-closed
checks, and advisory-ignore configuration are unchanged.

## Maven dependency management

Core uses Java 25 and [Spring Boot 4.0.11](https://github.com/spring-projects/spring-boot/releases/tag/v4.0.11).
This includes the fix for [CVE-2026-59414](https://spring.io/security/cve-2026-59414/)
in `spring-boot-security`. The Boot BOM manages Spring Framework 7.0.12,
Spring Security 7.0.10, Tomcat 11.0.30, Jackson 3.1.9 and Jackson 2.21.9.
The MVC, OAuth client, Flyway, MVC test, security test, and jOOQ test dependencies
use Boot 4's modular starters. Application JSON uses Jackson 3; Jackson annotations
retain their upstream `com.fasterxml.jackson.annotation` package. Flyway and JJWT
still require Jackson 2 internally, without a Jackson 2 Spring mapper
or compatibility auto-configuration.

Java 25 requires explicit configuration of the existing Boot configuration
annotation processor. Formatting uses Spotless 3.10.3 and google-java-format
1.30.0: the previous formatter fails against Java 25's javac APIs, and
[Spotless's migration notes](https://github.com/diffplug/spotless/blob/main/plugin-maven/CHANGES.md)
require google-java-format 1.30.0 or later on Java 25. Existing formatting checks
and unused-import removal remain enabled.

The table records the original migration from Boot 3 to Boot 4.0.8.

| Previous override | Boot 4.0.8 baseline | Reason for removal |
| --- | --- | --- |
| Jackson BOM 2.21.5 | Jackson 3.1.5; isolated Jackson 2.21.5 | Both generations needed temporary security overrides. |
| Spring Security 6.5.11 | 7.0.7 | Use the supported Boot 4 security stack. |
| Tomcat 10.1.59 | 11.0.24 | Tomcat 11 needed a temporary security override. |
| Logback 1.5.35 | 1.5.38 | Managed version exceeds the previous security baseline. |
| Log4j 2.25.5 | 2.25.5 | Managed version matches the previous security baseline. |
| Netty 4.1.137.Final | 4.2.17.Final | Boot manages the current generation; Core has no Netty runtime dependency. |
| Commons Lang 3.18.0 | 3.19.0 | Managed version exceeds the previous security baseline. |
| PostgreSQL JDBC 42.7.13 | 42.7.13 | Managed version matches the previous security baseline. |
| Commons Compress 1.28.0 | Testcontainers 2.0.5 resolves 1.28.0 | The previous Testcontainers 1.x vulnerable transitive version is gone. |

Before merging, verify the resolved Maven dependencies, container smoke tests
and image scans. Boot 4.0.11 supersedes these temporary security pins.

- `jackson-bom.version=3.1.7` and `jackson-2-bom.version=2.21.7`. OSV and
  Trivy flagged the Boot 4.0.8 versions for parser and databind denial-of-service
  advisories, including `CVE-2026-89407`, `CVE-2026-89425`, `CVE-2026-68497`,
  `CVE-2026-91776`, and `CVE-2026-91777`. The upstream
  [Jackson 3.1.7](https://github.com/FasterXML/jackson/wiki/Jackson-Release-3.1.7)
  and [Jackson 2.21.7](https://github.com/FasterXML/jackson/wiki/Jackson-Release-2.21.7)
  releases contain the fixes. Jackson 2 remains confined to third-party use.
- `tomcat.version=11.0.29`.

The OSV scan flagged Boot 4.0.8's Tomcat 11.0.24 for Critical advisories
`GHSA-9xv2-5v5q-p794` / `CVE-2026-65905`, `GHSA-gcx9-497g-6cp6` /
`CVE-2026-65182`, and `GHSA-h3x4-894j-xpx5` / `CVE-2026-68525`.
[Apache's Tomcat 11 security notes](https://tomcat.apache.org/security-11.html)
document fixes in 11.0.25; 11.0.26 also addresses the subsequent HTTP/2 regression
`CVE-2026-86350`. Tomcat 11.0.29 fixes Critical `CVE-2026-118028`
(`GHSA-hjgg-fgrg-v37h`).

The Core runtime image requires Alpine's `libexpat` at `2.8.5-r0` or later.
The original update from `2.8.4-r0` addressed the fixable HIGH `CVE-2026-93990`
reported by Trivy. OpenSSL, `libcrypto3`, and `libssl3` previously moved together
from `3.5.8-r0` to `3.5.9-r0` after the Alpine 3.23 repository replaced the prior
revision with the upstream security update. See the [Alpine package](https://pkgs.alpinelinux.org/package/v3.23/main/x86_64/openssl)
and [OpenSSL release notes](https://openssl-library.org/news/openssl-3.5-notes/).

Those three packages now require `3.5.10-r0` or later. Core uses
[targeted Alpine minimums](container-images.md#container-vulnerability-policy),
including the BusyBox, libfontenc and zlib fixes. Temurin uses Java 25.0.5.1+2
or a newer fixed Java 25 build.
Exact package pins can fail when the configured repositories replace older
revisions. A fresh build of the same commit can resolve newer signed packages
that satisfy the minimums while keeping the Temurin base digest fixed. Scan the
resulting image. Fixable CRITICAL findings and scanner or report failures block.
Fixable HIGH and unfixed HIGH/CRITICAL findings remain visible without blocking.

JJWT 0.13.0 and Google Auth
1.51.0 remain explicit application dependencies not managed by Boot. Source OSV
and production container Trivy gates retain their existing policies; no advisory
ignore or severity-threshold change accompanies this migration.

## Python lock generation

The Python locks target Linux and Python 3.11. The lock generator, local AI
service scripts, CI, and Docker builds use the pip version and wheel hash in
`apps/ai-service/requirements-pip.txt`.

```bash
cd apps/ai-service
bash scripts/lock-dependencies.sh
```

The script is the explicit developer dependency-maintenance command. It
regenerates both locks, removes only the local-project entry, and updates
separate SHA-256 manifests covering `pyproject.toml` and the corresponding
lock. A lock-regeneration change must commit both locks and both manifests.

Ordinary pull-request CI does not regenerate locks or resolve a new graph
against live PyPI. It verifies both committed manifests with `sha256sum
--check`, installs the pinned pip version, and installs third-party test
dependencies from the committed `pylock.test.toml`. Because each manifest also
covers `pyproject.toml`, changing the project dependency inputs without
regenerating the corresponding locks fails these checks. The production image
independently verifies and installs the committed production lock,
`pylock.toml`.

The test dependency range now requires pytest 9.0.3 or later within major
version 9, resolving `GHSA-6w46-j5rx-g56g`; the generated test lock currently
resolves pytest 9.1.1.

Both Python locks resolve `certifi` 2026.10.18, which removes compromised
emSign CA trust for
[`GHSA-6q48-6c7w-9gw2`](https://github.com/certifi/python-certifi/security/advisories/GHSA-6q48-6c7w-9gw2)
(`PYSEC-2026-4320`). This targeted regeneration constrains the other packages
to their existing versions and updates both lock checksum manifests.

Normal service startup and tests do not install the local project. If packaging
verification requires an installation, first install all third-party build and
runtime dependencies from the applicable lock, then use:

```bash
python -m pip install --no-deps --no-build-isolation .
```

This prevents local-project installation from re-resolving third-party
dependencies.

## Required checks and staging

The default-branch ruleset requires **Frontend**, **AI service**, **Backend**,
**Terraform**, and **Playwright E2E**. The advisory OSV workflow is independent of
those checks and of staging deployment and lifecycle. Deployment still requires
a successful trusted `main` push run of `ci.yml` for the exact selected SHA before
Google authentication, and exact immutable deployment images must pass the
[blocking Trivy policy](container-images.md#container-vulnerability-policy).

On a future authorized PR, verify the OSV job actually runs on an ordinary
source-only change, shows its own conclusion and artifact, and remains outside
the five required checks. Local contracts verify workflow definitions only.
