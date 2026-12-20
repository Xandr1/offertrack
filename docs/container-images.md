# Production container images

Checkpoint 1 provides three repeatable production images and a bounded,
production-like container smoke suite. It does not define a production
deployment topology or production secrets.

## Prerequisites and platform

Run the scripts from the repository root in Bash. On Windows, use Git Bash.
The build requires:

- Docker Engine with Docker Compose v2 and Buildx;
- a Java 25 JDK on the host, including the `jar` tool;
- Node.js for Web build-input validation; and
- network access for the Maven wrapper and the pinned container bases when
  they are not already cached.

The smoke suite additionally requires Python 3 and `curl` on the host.

All application images and the PostgreSQL smoke service target
`linux/amd64`. Builds use `docker buildx build --platform linux/amd64 --load`,
and the scripts reject a loaded image whose inspected platform is not
`linux/amd64`. An ARM host therefore needs Docker's amd64 emulation; these
images are not multi-architecture images.

## Build commands

Build and load all three images with explicit Web build inputs:

```bash
bash scripts/containers/build-images.sh \
  --app-env production \
  --next-public-api-url https://api.example.com \
  --tag local
```

The result is:

```text
offertrack/web:local
offertrack/core-api:local
offertrack/ai-service:local
```

`--tag` defaults to `local`. `--components` accepts a comma-separated selection
of `web`, `core-api`, and `ai-service` and defaults to all three. The staging
workflow prepares all three immutable images, including Web with the final
public Core URL, and scans their resolved digests before creating any candidate
revision or running the migration. `--app-env` is required
when Web is selected and accepts exactly
`local`, `development`, `test`, `e2e`, `staging`, or `production`.
`--next-public-api-url` is also required when Web is selected. The validator rejects credentials,
queries, fragments, non-HTTP(S) schemes, and unsafe protected-environment
hosts. Staging and production require HTTPS and a non-local, non-loopback,
non-unspecified host. Invalid or duplicate arguments are rejected before any
Docker command runs.

`APP_ENV` and `NEXT_PUBLIC_API_URL` are public build inputs, not secrets. The
API URL is compiled into browser JavaScript. Neither variable is retained in
the final Web image environment or supplied to its smoke container.

### Core host packaging

The build script starts the pinned PostgreSQL codegen service under a unique
Compose project. Docker assigns its loopback host port, which the script reads
with `docker compose port`. A temporary three-entry Compose env file contains
only the deterministic codegen database name, user, and password; it is passed
with `--env-file`, is never sourced, and the repository `.env` is not used.
Caller `POSTGRES_DB`, `POSTGRES_USER`, and `POSTGRES_PASSWORD` values are removed
from codegen Compose invocations so they cannot override that file.

With explicit process-scoped database variables, the script runs:

```text
mvnw clean flyway:migrate package -DskipTests
```

The Maven lifecycle performs jOOQ generation. The script then requires exactly
one application JAR, verifies its Spring Boot launcher, start class, application
class, and embedded libraries, and stages only that JAR into the runtime-only
Java image. A Java 25 JDK is required on the host even though the resulting
image contains only the pinned Temurin 25 JRE.

## Runtime contracts

The images have these non-root defaults:

| Image | User | Bind and port defaults | PID 1 |
| --- | --- | --- | --- |
| Web | `1000:1000` | `HOSTNAME=0.0.0.0`, `PORT=3000` | `node server.js` |
| Core | `10001:10001` | `server.port=${PORT:${SERVER_PORT:8080}}`, with `SERVER_PORT=8080` in server mode | `java -jar /app/app.jar` |
| AI | `10001:10001` | `HOST=0.0.0.0`, `PORT=8000` | Python launching `uvicorn app.main:app` |

Web also defaults to `NODE_ENV=production` and disables Next telemetry. Its
standalone root is `/app`, with runtime assets at
`/app/apps/web/public` and `/app/apps/web/.next/static`; its working directory
is `/app/apps/web`. The runtime stage does not contain the builder dependency
store.

The same Core image supports `OFFERTRACK_RUN_MODE=server` (the default) and the
one-shot `OFFERTRACK_RUN_MODE=migrate` and `OFFERTRACK_RUN_MODE=auth-mail` paths. The entrypoint and non-root user do
not change between modes. Core server mode enables graceful shutdown. A shutdown
phase defaults to 10 seconds via
`SPRING_LIFECYCLE_TIMEOUT_PER_SHUTDOWN_PHASE`; `PORT` overrides
`SERVER_PORT`, which overrides port 8080. The E2E profile uses the same fallback
shape with 18080 as its final default.

Local and smoke containers set `AI_SERVICE_AUTH_MODE=internal-key` with an empty
`AI_SERVICE_AUDIENCE`. The protected Cloud Run Core container uses
`AI_SERVICE_AUTH_MODE=google-id-token` and matching root HTTPS values for
`AI_SERVICE_BASE_URL` and `AI_SERVICE_AUDIENCE`. ADC supplies the Google
identity at request time, while `AI_SERVICE_INTERNAL_API_KEY` remains required.
No static GCP key file belongs in the image or runtime configuration. Staging
Cloud Run IAM permits the Core identity to invoke only the AI service.

Migration mode accepts only `OFFERTRACK_RUN_MODE=migrate`, `DATABASE_URL`,
`DB_USER`, and `DB_PASSWORD`. It runs embedded Flyway migrations and exits,
without starting Spring or an HTTP listener. `SPRING_FLYWAY_ENABLED` controls
only automatic server-mode migration; direct migration mode ignores it.

Auth-mail mode uses the identical image digest after the additive migration.
It processes a bounded batch with runtime database credentials, SMTP, Web URL,
and mail budget/HMAC configuration, then exits without starting HTTP or Flyway.
Use a separate trigger and verify backlog and delivery before reopening traffic.
The proposed Cloud Run Job and rollout details are in the
[auth rollout runbook](auth-security-rollout.md#auth-mail-delivery-and-rollout-gate).

AI installs production dependencies into `/opt/venv` and copies only that
virtual environment and application code into its runtime stage. The builder's
`/usr/local` is not copied.

## Runtime image maintenance

Dependabot checks the three application Dockerfiles weekly, with a shared limit
of one open Docker version-update PR. The permitted runtime lines are Temurin 25
JRE on Alpine 3.23, Node 24 on Bookworm slim, and Python 3.11 on Trixie slim.
Web and AI each declare their external base once; their independent builder and
runtime stages inherit that same pristine base. Keep explicit version tags and
immutable digests. The pre-existing Web and AI pins identify amd64 manifests;
their exact contents are retained for the initial refactor. Future Dependabot
updates must pin the multi-platform index and contain a linux/amd64 image.

An incoming base-image PR can contain a version bump or a digest-only rebuild
without an associated CVE. Review the first hosted Dependabot run after merge
in the repository's Dependabot update logs. Confirm that all three Dockerfiles
are discovered, the image names and runtime tag suffixes (including Temurin's
underscore build number) are parsed correctly, the supported version lines and
PR limit are respected, and digest-only proposals retain explicit tags. Inspect
each proposed index with `docker buildx imagetools inspect`. Hosted behavior
must be established from the actual run.

Routine OS package maintenance is a separate developer command, run from the
repository root with Python 3, Docker and Buildx:

```bash
python3 scripts/containers/refresh-runtime-images.py --check
python3 scripts/containers/refresh-runtime-images.py --write --component core-api
python3 scripts/containers/refresh-runtime-images.py --write
```

`--check` is the default and makes no tracked-file edits. The optional
`--component` accepts `core-api`, `web`, or `ai-service`; omission selects all.
Exit 0 means no actionable OS changes or a successful write, exit 1 means
package changes are available in check mode, and exit 2 means validation or
resolution failed. The command inspects the checked-out immutable pin, reports
upstream digest drift separately, and checks runtime packages even when no
digest changed. Index pins compare with the current index, while existing
amd64 manifest pins compare with the current amd64 child. Digest drift alone
returns 0. Dependabot owns FROM updates. The script updates only package
constraints and associated Debian snapshot arguments.

The resolver uses bounded, disposable amd64 containers and the native signed
package indexes. Alpine minimums preserve packages already upgraded by the
Dockerfile and add targeted minimums for remaining available upgrades. Debian
resolves both archive timestamps together against the current suite and keyring,
and freezes the exact package versions needed to reproduce the validated
transaction. Both runtime builds and probes fail on any APT index error and
disallow package removals. Package holds are reported with the reason. Missing mandatory
pins, invalid metadata and unsafe package transactions fail the run. Review the
sorted plan, including inherited packages, and rerun `--write` to confirm no
additional edits with the same repository inputs. The command neither requires
an application database nor starts an application server.

BuildKit may reuse a previous `RUN` layer even when Alpine publishes a later
revision. Use an initially empty dedicated builder for security validation, or
explicitly invalidate the affected build cache. Debian snapshot timestamps freeze
the package indexes; moving a timestamp alone is insufficient to upgrade an
installed package. The updater does not make timestamp-only edits. Review each
package change, run the container contract suite, rebuild and smoke all three
images, verify the AI runtime boundary, and scan the exact resulting images.
The existing aggregate vulnerability gate applies to the actual builds.

If an image update needs rollback, use an already verified immutable image
whose runtime, database schema, session and mail processing contracts remain
compatible. Follow the [staging rollback runbook](gcp-staging-infrastructure.md#deployment-workflow-and-rollback)
and [auth recovery rules](auth-security-rollout.md#staging-recovery).

## Container smoke suite

Build and run the complete suite once:

```bash
bash scripts/containers/run-smoke.sh --tag local
```

To reuse an already loaded set of exact images:

```bash
bash scripts/containers/run-smoke.sh --no-build --tag local
```

Normal mode supplies `APP_ENV=e2e` and
`NEXT_PUBLIC_API_URL=http://127.0.0.1:18081` to the image build. `--no-build`
does not build or pull application images: it requires all three exact local
application image references and verifies their `linux/amd64` architecture
before Compose starts. Docker may still pull the PostgreSQL image by
its committed immutable digest when that infrastructure image is absent.

The deterministic smoke endpoints are:

| Service | Container port | Loopback host endpoint |
| --- | ---: | --- |
| Web | 13001 | `http://127.0.0.1:13001` |
| Core | 18081 | `http://127.0.0.1:18081` |
| AI | 18001 | `http://127.0.0.1:18001` |
| PostgreSQL | 5432 | `127.0.0.1:55433` |

The Compose file contains fixed smoke-only database credentials, cryptographic
placeholders, URLs, CORS and cookie settings, AI limits and internal key,
rate-limit settings, and non-routable mail settings. They must never be reused as
production credentials. Application root filesystems are read-only, Linux
capabilities are dropped, `no-new-privileges` is enabled, and bounded tmpfs
mounts provide `/tmp` plus the writable Next.js cache.

The suite waits for infrastructure and application readiness, verifies Flyway,
and seeds one dedicated verified user. Before starting the application services,
it starts a fresh PostgreSQL container, confirms that Flyway history is absent,
and runs the exact Core image in migration mode twice. The first run verifies
representative schema objects and captures ordered immutable
`flyway_schema_history` fields; the second must exit successfully with byte-for-byte
identical history and schema snapshots. Migration logs are retained only as
sanitized failure diagnostics and are not parsed to establish idempotency. The
one-shot container has no published port and must be removed before the normal
smoke services start.

The full suite then performs bounded CORS, CSRF and
login, Core-to-AI SSRF, PostgreSQL create/restart/read persistence, health,
non-root, PID 1, runtime-content, and SIGTERM checks. The Core readiness view
that exposes application readiness and database components exists only in the
`container-smoke` profile.

Web production-output checks require:

- `/login` to return the expected page;
- a dynamically discovered JavaScript asset to contain the baked Core URL;
- `/offertrack-logo.png` to return a non-empty PNG;
- `/_next/image` to return a non-empty image while exercising the writable
  cache; and
- `/login` to remain healthy after the Web container restarts.

The successful Core-to-AI request shows that the PostgreSQL-backed limiter path,
internal AI authentication and networking, and SSRF rejection are operational.
It does not prove PostgreSQL counter-store fail-closed behavior during an outage; that behavior
remains covered by the existing focused tests.

Before its first Compose mutation, each script installs cleanup traps scoped to
its validated, unique Compose project and temporary directory. Cleanup removes
only that project's containers, named volumes, and orphans, plus its exact
validated temporary directory. CI repeats exact-project cleanup in an
`if: always()` step. It does not enumerate projects, prune Docker, or delete a
broader temporary tree. On smoke failure, raw bounded log tails stay only in
the temporary root; only sanitized diagnostics are written under
`test-results/container-smoke` for upload.

## Standalone E2E startup

The existing E2E flow builds the same Next.js standalone form. After `next
build`, it removes only stale copies at the two asset destinations, then copies:

```text
apps/web/public/.       -> apps/web/.next/standalone/apps/web/public/
apps/web/.next/static/. -> apps/web/.next/standalone/apps/web/.next/static/
```

It starts `server.js` from `apps/web/.next/standalone/apps/web` with
process-scoped `PORT=13000` and `HOSTNAME=127.0.0.1`. No global `PORT` is set,
and an ambient caller `PORT` is removed from the Core process, so the Core E2E
service continues to use `SERVER_PORT=18080`.

## Known limitations

- `container-smoke` is deliberately non-protected and loopback-only. It does
  not verify TLS termination, trusted ingress headers, secure cookies, or real
  domains; see [production configuration](production-configuration.md) for
  those protected-environment contracts.
- The Web image embeds its public API URL. The smoke image is therefore
  smoke-specific and is not a future staging artifact.
- No smoke request calls Google, OpenAI, or a real external job page.
- The staging Terraform root now defines Artifact Registry, Cloud Run, Cloud
  SQL, Secret Manager integration, and the deployment identity;
  production and custom-domain infrastructure remain outside this scope.
- Staging publishes immutable Git-SHA tags and deploys resolved digests. Image
  signing, generated provenance attestations, and multi-platform publishing
  remain unimplemented; output is limited to `linux/amd64`.
- Application DNS pinning and session-aware authentication are implemented under
  ADRs 0001 and 0002. Live egress and auth acceptance remain rollout gates.

## Container vulnerability policy

Core uses a digest-pinned Temurin 25 JRE on Alpine 3.23. The runtime build runs
`apk add --no-cache --upgrade` with shell-quoted `>=` constraints for the
packages below.

| Packages | Minimum version |
| --- | --- |
| `brotli-libs` | `1.2.1-r0` |
| `busybox` | `1.37.0-r34` |
| `libcrypto3`, `libssl3`, `openssl` | `3.5.10-r0` |
| `libexpat` | `2.8.5-r0` |
| `libfontenc` | `1.1.10-r0` |
| `p11-kit`, `p11-kit-trust` | `0.26.2-r0` |
| `zlib` | `1.4-r0` |

The reviewed Temurin baseline is Java 25.0.5.1+2, which contains the
[November 2026 Java security fix](https://adoptium.net/news/2026/11/temurin-november-2026-cspu-java4shell).
The BusyBox minimum also upgrades `busybox-binsh` and `ssl_client` to at least
`1.37.0-r34`. The pinned base provides `musl-utils` at `1.2.5-r24` or newer.
Runtime probes verify these installed minima independently of the explicit
constraints. Production smoke invokes the updater's local `--verify-running`
mode to verify the final containers' exact Java release
and build, Node and Python versions against their committed tags, and checks all
reviewed Alpine package minima with the native comparator using local images.

The Brotli minimum preserves the fix for `CVE-2026-111497`, which affected
the inherited `1.2.0-r0` package. See the [Alpine package](https://pkgs.alpinelinux.org/package/v3.23/main/x86_64/brotli-libs)
and [security tracker](https://security.alpinelinux.org/vuln/CVE-2026-111497).

Alpine's package repositories can replace older revisions with newer ones.
An exact pin can fail a build that needs to fetch a revision the repository
no longer serves.
The targeted install uses the base image's configured Alpine 3.23 repositories
and package signature checks. It fails if any minimum cannot be satisfied.
When the install layer runs on a fresh build of the same commit, it can resolve
newer packages even though the base digest is fixed. Scan the actual final
image with the policy below.

CI independently scans each exact local image with Trivy 0.70.0. Scans cover OS
and library vulnerabilities at HIGH and CRITICAL severity, include unfixed
findings, emit JSON, and use a five-minute scanner timeout. Each scan is allowed
to finish independently so one scanner failure cannot suppress the other two,
and the smoke suite still runs after a successful image build. A shared
evaluator applies the aggregate security result afterward.

The aggregate gate blocks when:

- a scanner fails or is skipped;
- a result is missing, malformed, or schema-invalid; or
- a CRITICAL finding has a non-empty `FixedVersion`.

Fixable HIGH findings are reported separately and do not block. HIGH and CRITICAL
findings without a `FixedVersion` are also reported separately without blocking.
These are explicit accepted residual security risks and remain visible for review.
Unfixed CRITICAL findings become blocking when Trivy reports a fixed version.
This blocking image policy is independent of the repository's
[advisory OSV source dependency scan](dependency-security.md).

The same evaluator is the local and CI policy entrypoint. After producing the
three Trivy JSON reports with the options above, run the exact `web`,
`core-api`, and `ai-service` scan set. Supply the exact reference used for each
scan; the evaluator requires the report's `ArtifactName` to match it:

```bash
python scripts/containers/evaluate-trivy-results.py \
  --scan web offertrack/web:local /validated/temp/trivy-web.json success \
  --scan core-api offertrack/core-api:local /validated/temp/trivy-core.json success \
  --scan ai-service offertrack/ai-service:local /validated/temp/trivy-ai.json success
```

Replace each outcome with the scanner's actual outcome; failed or skipped
scans must not be represented as successful.

Raw Trivy JSON and service diagnostics remain in the exact CI temporary root.
The evaluator writes only bounded, sanitized summary data, and CI uploads only
sanitized smoke diagnostics.
