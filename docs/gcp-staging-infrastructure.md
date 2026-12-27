# GCP staging runtime and deployment

This document is the operational contract for the Terraform root at
`infra/terraform/staging` and the `Deploy staging` GitHub Actions workflow. The
configuration defines the complete staging runtime, but this repository change
does not itself apply Terraform, create secret versions, provision database
roles, execute a migration, publish an image, or deploy to Google Cloud.

## Authoritative environment

| Setting                      | Value                             |
| ---------------------------- | --------------------------------- |
| Project ID                   | `offertrack-staging`              |
| Project number               | `765846644391`                    |
| Region                       | `europe-central2`                 |
| Zone                         | `europe-central2-a`               |
| Terraform state bucket       | `offertrack-staging-tfstate-2908` |
| State prefix                 | `staging`                         |
| Artifact Registry repository | `offertrack`                      |
| Confirmed base domain        | `myoffertrack.com`                |
| Existing browser HTTPS edge  | `offertrack-stg-browser`          |

The owner confirmed the domain and edge names. DNS/TLS, lifecycle adoption,
effective grants and actual mail operation require live verification in an
approved rollout. Use the existing domain inputs for both hosts.
The state bucket remains an external bootstrap resource. Terraform does not
create, import, grant IAM on, or delete it.

## Runtime topology

```text
Browser
  ├── HTTPS -> offertrack-stg-web  (public, Next.js)
  └── HTTPS -> offertrack-stg-core (public edge, application auth/CSRF/CORS)
                    │
                    ├── private-range Direct VPC egress
                    │     └── Cloud SQL PostgreSQL private IP
                    │
                    └── HTTPS + Google ID token + X-Internal-Api-Key
                          -> offertrack-stg-ai (IAM protected)

offertrack-stg-migrate (one-shot job)
  └── private-range Direct VPC egress -> Cloud SQL private IP

Cloud Scheduler (one-minute cadence while active)
  └── OAuth -> offertrack-stg-auth-mail (one-shot Core job)
                ├── private-range Direct VPC egress -> Cloud SQL private IP
                └── authenticated SMTP with required STARTTLS
```

The Core and Web services are browser reachable because Terraform sets
Cloud Run's `invoker_iam_disabled` service field. Public invocation does not
bypass Spring Security:
the existing JWT HttpOnly cookie, OAuth, CSRF, CORS, rate limiting, and user
isolation remain authoritative. AI has no unauthenticated binding. Only the Core
runtime, staging deployer, and dedicated lifecycle identity can invoke it.

The public liveness and readiness endpoints are intentionally lightweight. The
detail-free `/actuator/health/dependencies` check requires the separately
pinned `offertrack-stg-dependency-health-key` value in
`X-Dependency-Health-Key`. Core, deployer, and lifecycle are its only accessors. The
deployer cannot access the AI internal key. Deployment checks resolve the
dependency-health version from the exact Core revision, keep the value in the
single shell process that needs it, and never write it to `$GITHUB_ENV`, print
it, or print health response details.

Staging deployment is disabled until the GitHub repository variable
`STAGING_DEPLOY_ENABLED=true` is explicitly set. It is not an environment-level
variable. Keep it disabled until
foundation Terraform is applied, secret versions exist, database users are
provisioned, seed images are published, and the Cloud Run services and
migration job have been created successfully.

Core and the migration job use Direct VPC egress to
`offertrack-staging-subnet`. Egress mode is `PRIVATE_RANGES_ONLY`, so traffic to
Cloud SQL uses the VPC while unrelated public egress does not.
AI uses `ALL_TRAFFIC` Direct VPC egress through the same subnet, with the dedicated
`offertrack-stg-ai-egress` tag. Public Cloud NAT supplies automatic IPv4 internet
egress. AI-only firewall rules deny private/non-public ranges first (priority 900),
allow public TCP 80/443 (1000), and deny other IPv4 egress (1100). This includes
denying the private Cloud SQL allocation. Web has no VPC attachment.

Platform DNS/metadata traffic is outside ordinary VPC firewall enforcement.
Application DNS validation and pinned-IP fetching remain the authoritative metadata
protection; see [ADR 0001](adr/0001-ai-fetcher-egress-and-ssrf-defense.md).
IPv6-only public sites are unreachable through this IPv4-only subnet/NAT.
These are Terraform configuration guarantees; live enforcement requires apply and
post-apply verification, which are separate rollout actions.
After an authorized apply, verify the first real outbound AI request after the
service scales to zero: `/health` proves process readiness, not necessarily that
Direct VPC `ALL_TRAFFIC` and Public Cloud NAT are ready for the first public request.
Do not add minimum instances, OpenAI-dependent startup probes, generic retries, or
longer fetch deadlines without staging evidence that they are needed.

Cloud SQL is private-IP-only and uses `ssl_mode = "ENCRYPTED_ONLY"`. Both Core
and migration receive the shared JDBC URL with `?sslmode=require`, with credentials
in separate variables. This guarantees encryption, not certificate/hostname identity.
Future `verify-full` would require appropriate server certificates and hostname handling.

## Cloud Run resources

| Resource                      | Identity                  | Access                  | Scale and concurrency                 | Health/startup              |
| ----------------------------- | ------------------------- | ----------------------- | ------------------------------------- | --------------------------- |
| `offertrack-stg-ai` service   | `offertrack-stg-ai`       | IAM only                | min 0, max 2, concurrency 4           | `/health`                   |
| `offertrack-stg-core` service | `offertrack-stg-core`     | public edge             | min 0, max 2, concurrency 20          | actuator liveness/readiness |
| `offertrack-stg-migrate` job  | `offertrack-stg-migrator` | deployer execution only | one task, parallelism 1, zero retries | process exit status         |
| `offertrack-stg-auth-mail` job | `offertrack-stg-auth-mail` | dedicated Scheduler invoker | one task, parallelism 1, zero retries, 110s timeout | process exit and aggregate mail outcomes |
| `offertrack-stg-web` service  | `offertrack-stg-web`      | public                  | min 0, max 2, concurrency 40          | `/login`                    |

All services use second-generation execution, one CPU, conservative staging
memory, startup CPU boost, and bounded maximum instances. Scale-to-zero is
enabled. The Core Hikari pool is explicitly limited to five connections, so the
configured maximum is ten pooled application connections across two instances.
The mail job uses a two-connection Hikari pool with minimum idle zero. Its
90-second application deadline fits within the 110-second task timeout and
120-second outbox lease. One task and parallelism one constrain each execution;
minute cadence can overlap executions, which are fenced by the outbox leases.
The migration job has an independent connection and one task per execution;
the workflow concurrency group serializes deployments. Operators must not start
a second manual migration execution concurrently.

The service URLs are deterministic for the fixed service names and project
number:

```text
https://offertrack-stg-ai-765846644391.europe-central2.run.app
https://api.staging.<domain>
https://staging.<domain>
```

Terraform exposes these canonical application URLs and the Cloud Run
API-reported service URIs. The API may report a different, hash-based
`*.a.run.app` URI; both forms can be valid. Deployment uses the deterministic
URLs and verifies them with bounded HTTPS checks rather than comparing them to
the API-reported URI. The AI URL is also the Google ID-token audience. The Core
URL is compiled into the Web image, and the Web URL is the exact Core CORS
origin and redirect target.

Core and Web use the Cloud Run default of two consecutive successful readiness
checks to recover after a failure. Leave `success_threshold` unset for both.
The v2 API can omit the field on read, causing Terraform to keep planning an
update even when the latest revision is ready.

The AI startup and liveness probes send `Host` set to the canonical AI hostname.
This lets `/health` pass its explicit `TrustedHostMiddleware` allowlist when
Cloud Run otherwise uses a probe host that is not an allowed service hostname.
Cloud Run does not support a readiness probe with that header, so successful AI
startup determines readiness; the startup and liveness probe timings are
unchanged.

## Terraform and deployment ownership

Terraform owns:

- Cloud Run service/job shape, identities, resources, scaling limits, probes, ingress,
  Direct VPC egress, runtime environment, and Secret Manager references;
- Artifact Registry immutability;
- service, job, repository, secret, and service-account IAM; and
- the initial image digest used to create each resource.

The deployment workflow owns only application revisions:

- it updates the three service images and both job images by digest;
- it temporarily creates a zero-traffic `candidate` tag;
- it executes the already-defined migration job; and
- after candidate checks, it [pins 100% to the verified revision](https://docs.cloud.google.com/sdk/gcloud/reference/run/services/update-traffic#--to-revisions)
  and removes the temporary tag. LATEST on initial creation must be replaced
  by this explicit route before an existing service template can change.

Staging reuses existing immutable tags or builds each missing deployable variant
once from the CI-approved commit. It resolves all three registry digests, scans
those exact references, and applies the Trivy policy that blocks fixable CRITICAL
findings before any candidate deployment or migration. Reports must identify the exact expected
artifact; scanner failure, malformed/missing reports, identity mismatch, and fixable
CRITICAL findings block rollout. Fixable HIGH findings and unfixed HIGH/CRITICAL
findings remain visible as non-blocking residual risk. Only sanitized summaries are logged.

Terraform owns the mail schedule, invocation target, cadence and retry policy.
The lifecycle and deployment workers own its paused/enabled state. Terraform
creates it paused and ignores subsequent changes to `paused`.

Terraform ignores the five deployment-owned container images, service traffic
and gcloud's `client` and `client_version` on those services and jobs.
It also ignores exactly Cloud SQL `settings[0].activation_policy` and
Cloud Run service-level `scaling[0].scaling_mode` / `manual_instance_count`, owned
by lifecycle automation. Revision min/max instances (currently 0/2), service
min/max settings, runtime configuration, IAM, networking, probes, and resources
remain Terraform-owned. Services and SQL are initially defined disabled
(`MANUAL/0`, `NEVER`); ignores retain refreshed activation values during unrelated
applies. Normal ON/OFF needs no import, state recreation, replacement, or new
revision. A plan after OFF must retain these values. Verify the real provider
plan before applying; never approve a plan that would restore availability while
the lifecycle object says OFF. Keep `enable_cloud_run_runtime=true` for an
existing runtime; switching it off means resource deletion, not staging OFF.

## PostgreSQL rate limiting

Core uses PostgreSQL for fixed-window rate-limit counters. V10 creates the
counter table, and the existing migration-role default grants give Core the
required DML permissions. `RATE_LIMIT_KEY_SECRET` remains required and distinct
from JWT/OAuth secrets. Protected counter operations fail closed; bounded,
opportunistic expiry cleanup is best effort. See [production configuration](production-configuration.md#rate-limits).

The staging Cloud SQL default is `db-f1-micro`. PostgreSQL 16, Enterprise edition,
zonal placement, the 10 GiB SSD default, backups, PITR, private networking, and
both deletion-protection settings are retained. Review any local tier override
before applying. Monitor database load, connections, request latency, and expired
counter accumulation on this smaller tier.

Every protected SMTP runtime requires STARTTLS with both
`mail.smtp.starttls.enable=true` and `mail.smtp.starttls.required=true`, whether
SMTP authentication is used or the relay accepts anonymous clients. Username
and password validation remains conditional: both may be absent, but a partial
credential pair fails startup. Connection, read, and write timeouts are
bounded. Local development retains its unauthenticated, non-TLS
Mailpit-compatible defaults.

## Database roles and migrations

Terraform deliberately defines neither `google_sql_user` nor any password
value. The credential sources remain:

- `offertrack-stg-db-app-password` for `offertrack_app`; and
- `offertrack-stg-db-migrator-password` for `offertrack_migrator`.

`scripts/staging/provision-database-users.sh` is the deterministic privileged
bootstrap/reconciliation operation. It reads two explicitly pinned secret
versions into restrictive temporary files and process memory, never command
arguments. Its SQL transaction:

- creates or rotates both login roles;
- removes role/database creation, inheritance, and row-level-security bypass
  capability;
- verifies that neither role has superuser or replication capability and fails
  the transaction if either invariant is violated;
- makes the migrator own `public` and any existing public tables/sequences;
- gives the migrator the schema ownership needed by Flyway; and
- gives the application role only schema usage, table DML, and sequence
  read/usage, including matching migrator default privileges.

For Cloud SQL ownership transfers, the transaction temporarily grants
`offertrack_migrator` to the bootstrap administrator with `INHERIT FALSE, SET TRUE`
and grants the migrator `CREATE` on database `offertrack`. Both grants are revoked
before the final security checks and commit. Those checks verify `public`
ownership and that neither temporary privilege remains.

The application role receives no schema creation or object ownership. Core
server and auth-mail both use `offertrack_app`. The current provisioning script
grants SELECT/INSERT/UPDATE/DELETE on **all current and future public-schema
tables**, plus sequence read/usage. The sender's Google service account is
dedicated, but its actual PostgreSQL DML scope includes other application data.
Review that scope before rollout. Migration uses its independent role.

Initial role creation necessarily needs a separately authorized database
administrator. From a trusted machine that can reach the VPC, start a Cloud SQL
Auth Proxy using private IP and an approved Google identity. Configure the
bootstrap PostgreSQL administrator password through the approved Cloud SQL
administrator/password-manager procedure; do not put it in Terraform, shell
history, or a command argument. With the proxy on `127.0.0.1:5432`, run:

```bash
bash scripts/staging/provision-database-users.sh \
  --app-password-version 1 \
  --migrator-password-version 1
```

`psql` securely prompts for bootstrap authentication when required. The
operator needs access to only the two DB password secret versions plus the
separate database bootstrap authority. The staging deployer does not receive
either permission.

The migration job uses the same immutable Core production image as the server,
with only these application settings: `OFFERTRACK_RUN_MODE=migrate`, protected
profile, database URL, migration user, and the pinned migration-password secret.
It starts no HTTP server or SMTP, OAuth, JWT, security, or AI components.
Flyway success (including an already-current schema) exits zero; validation,
connection, or migration failure exits nonzero. Cloud Run retries are zero, so
one workflow invocation creates one controlled attempt.

## Secret versions and rotation

Terraform owns these Secret Manager containers and exact accessor bindings, but
never versions or values:

| Secret                                 |             Minimum application contract | Consumers                      |
| -------------------------------------- | ---------------------------------------: | ------------------------------ |
| `offertrack-stg-jwt-secret`            |                           32 UTF-8 bytes | Core                           |
| `offertrack-stg-oauth-cookie-secret`   |              32 bytes, distinct from JWT | Core                           |
| `offertrack-stg-rate-limit-key-secret` |        32 bytes, distinct from JWT/OAuth | Core and auth-mail job         |
| `offertrack-stg-dependency-health-key` | 32 bytes, distinct from application keys | Core, deployer, lifecycle       |
| `offertrack-stg-db-app-password`       |            operational policy: 32+ bytes | Core, auth-mail job and DB bootstrap |
| `offertrack-stg-db-migrator-password`  |  operational policy: 32+ bytes, distinct | migration job and DB bootstrap |
| `offertrack-stg-google-client-secret`  |                           16 UTF-8 bytes | Core                           |
| `offertrack-stg-ai-internal-key`       |                           32 UTF-8 bytes | Core and AI                    |
| `offertrack-stg-openai-api-key`        |                       valid provider key | AI                             |
| `offertrack-stg-smtp-password`         |                           12 UTF-8 bytes | Core and auth-mail job         |

Create a value without echoing it or passing it in an argument:

```bash
set +x
read -r -s -p 'Secret value: ' OFFERTRACK_SECRET_VALUE
printf '\n' >&2
printf '%s' "$OFFERTRACK_SECRET_VALUE" \
  | gcloud secrets versions add SECRET_NAME \
      --project offertrack-staging \
      --data-file=- \
      --quiet
unset OFFERTRACK_SECRET_VALUE
```

Repeat with each exact secret name. Prefer a password manager or cryptographic
generator feeding stdin directly. Never use `echo`, workflow secrets, Terraform
variables, `-var`, `.tfvars`, or command-line flags for secret data.

Cloud Run references numeric versions from Terraform variable
`secret_versions`; the variable has no hardcoded version default and `latest`
is intentionally not used. It is the single non-secret source of truth for
runtime pins. Deployment health checks read the dependency-health version from
the exact Core revision instead of duplicating a version number. Rotation is:

1. add a new Secret Manager version;
2. for either database password, run the role reconciliation script with the
   new pinned versions;
3. change only the relevant numeric `secret_versions` value in an ignored local
   variable file;
4. use the [guarded change window](#ordered-change-window) for affected revisions and jobs; and
5. verify health before disabling the old version.

JWT, OAuth cookie, rate-limit, Google OAuth, application DB, and SMTP rotation
requires a new Core revision. OpenAI rotation requires AI. The AI internal key
requires coordinated AI and Core revisions; perform it in a staging maintenance
window because the application accepts one internal key at a time. Migration DB
rotation requires the job definition to update. Secret environment
values are resolved when an instance starts, so merely adding a version does
nothing while numeric references remain unchanged.

The application DB password, SMTP password and `RATE_LIMIT_KEY_SECRET` are shared
by Core and auth-mail. Use a maintenance window, stop new auth requests and
pause the schedule and drain active mail executions before updating shared
credentials. For DB password rotation, coordinate the role reconciliation
through the [approved private DB procedure](#database-roles-and-migrations)
with SQL available and delivery paused. Apply the single numeric pin update
to both runtime definitions. Keep maintenance and delivery paused until the
ordered mail-aware deployment revalidates the Core revision and worker
UID/generation. Verify health and controlled delivery before reopening or
disabling the old secret version.

For planned `RATE_LIMIT_KEY_SECRET` rotation, first enable maintenance while
the old verified sender remains active. Allow in-flight requests to finish
and drain the outstanding outbox under the old key. Verify zero pending and
claimed intents using aggregate counts. Keep SQL and the verified baseline ON.
Use the [guard](#guarded-staging-applies) to pause and drain executions, apply
the new shared pin under maintenance and complete the mail-aware deployment
after unlocking. Existing address HMAC bindings depend
on the old key, so changing it while intents remain would make them obsolete.

Dependency-health rotation requires updating its numeric `secret_versions`
entry and applying Terraform so Core receives the new pin. The next deployment
and smoke run automatically read that same pin from the Core revision; no
workflow constant changes. Existing Core instances/revisions keep the old
version until replaced or restarted under an updated template.

Changing JWT or OAuth-cookie keys invalidates existing corresponding browser
state. Changing the rate-limit key starts a fresh logical counter namespace.

## IAM and WIF

Runtime access is narrowly scoped:

| Identity | Grants                                                                                                                                                                                       |
| -------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Core     | its eight secret containers, including the dedicated dependency-health key; invoke only AI                                                                                                   |
| AI       | OpenAI and shared internal-key containers                                                                                                                                                    |
| Migrator | migration DB password container                                                                                                                                                              |
| Auth mail | application DB password, SMTP password and shared rate-limit key containers |
| Mail invoker | `roles/run.invoker` on the auth-mail job alone |
| Web      | no secret access                                                                                                                                                                             |
| Deployer | dedicated dependency-health secret only; repository writer; developer on exactly three services and migration job; migration execution; auth-mail job get/update and execution list; Scheduler control; AI invocation; `serviceAccountUser` on the five runtime accounts; SQL/project status and lifecycle object lock access |
| Lifecycle | SQL/service activation, `serviceAccountUser` on AI, Core and Web, migration and mail job status, Scheduler control, lifecycle object, AI invocation, dedicated dependency-health secret, project/edge status |

The deployer has no project-wide Cloud Run or Secret Manager role, no access to
the AI internal key or other runtime secrets, and no Owner, Editor,
service-account administration, or Terraform/state authority. Its one Secret
Manager accessor binding is resource-level on the dependency-health container.
Terraform uses the separate privileged `offertrack-stg-infra` account and
receives `roles/run.admin` only because it owns the service/job definitions and
IAM.

Cloud Scheduler supports IAM on the project only, with no individual-job
resource policies or resource-name conditions. The custom provisioning role
has create/get/fullView/update/delete/pause/enable, and the control role shared
by the two protected workers has get/fullView/pause/enable. These permissions
apply to all Scheduler jobs in the project. **Owner review is required before
rollout**, including any other schedules in the project. The control role has
no create, update, run or delete; the separate invoker has no Scheduler role.
The infra identity receives actAs on the dedicated invoker; deployment receives
actAs on the mail runtime only. The Cloud Scheduler service agent needs its
normal Google-managed service-agent role to mint the OAuth token. Confirm its
existence and effective permissions after API enablement. See
[Scheduler IAM scope](https://docs.cloud.google.com/scheduler/docs/access-control)
and [Cloud Run scheduled execution](https://docs.cloud.google.com/run/docs/execute/jobs-on-schedule).

Before provisioning through the infra account, the privileged foundation
operator creates the new custom roles and grants, including the infra
provisioning role. Review the existing scoped bucket IAM bootstrap before the
first bucket refresh/plan. Do not authorize a plan that changes existing
resource addresses, images, numeric secret versions, edge, or database.

### Auth-mail schedule adoption and replacement

The runtime gate creates `offertrack-stg-auth-mail` and the regional schedule
of the same name, invoking the job every minute via OAuth. The 30-second
request deadline and zero retries limit late dispatches.
The pinned [Google provider 7.45.0 creation code](https://github.com/hashicorp/terraform-provider-google/blob/v7.45.0/google/services/cloudscheduler/resource_cloud_scheduler_job.go#L669-L711)
creates the schedule, then separately pauses it. Terraform orders the scoped
invoker binding after `terraform_data.mail_initial_pause` confirms PAUSED once,
including recovery from partial creation. Verify no inherited invocation grants
and confirm PAUSED before first use.

The schedule has `prevent_destroy`. For an approved replacement, complete
OFF, disable workflow dispatches, revoke the invoker binding and verify
effective revocation and execution quiescence. Replace the schedule and its
initial-pause capture before restoring the binding. If initial creation left
the schedule enabled, keep the invoker ungranted, verify pause and replace
the capture. Preserve lifecycle metadata and require a successful mail-aware
deployment before resumption.

Follow the [existing lifecycle upgrade procedure](#upgrading-an-already-working-lifecycle-deployment)
with maintenance enabled, the existing backend, image digests and numeric
secret pins. First ON can start healthy legacy services and SQL with mail
paused. Complete deployment and controlled delivery acceptance before
reopening. Serialize Terraform, lifecycle and deployment; avoid manual job
invocation or Scheduler changes.

GitHub authenticates without a key through provider:

```text
projects/765846644391/locations/global/workloadIdentityPools/offertrack-github/providers/github-actions
```

The deployer provider requires immutable repository/owner IDs, exact repository
and owner names, `refs/heads/main` as a branch, exact
`Xandr1/offertrack/.github/workflows/deploy-staging.yml@refs/heads/main`
`workflow_ref`, `event_name=workflow_dispatch`, and the environment-free
`repo:Xandr1/offertrack:ref:refs/heads/main` subject. These claims match the actual
deployment worker, which depends on the separate protected `staging` authorization
job. Other workflows, events, branches, tags, and environment subjects cannot
authenticate through this provider. See [GitHub's OIDC claims](https://docs.github.com/en/actions/reference/security/oidc).
GitHub cannot impersonate the infra identity. The mail-specific IAM grants are
listed above; the separate lifecycle provider retains its own identity.

To adopt this tightening, let existing deployments finish. Confirm that the
reviewed workflow on `main` has the environment-free worker behind the protected
`authorize` job; merge that workflow change first if main still uses an
environment-subject worker. Then review/apply the provider condition through the
existing privileged Terraform process before the next deployment. The worker in
this PR uses the required subject; live main must be checked separately. This is
an in-place restriction, not an identity/provider replacement. Do not add a temporary
wildcard, old-workflow exception, service-account key, or extra impersonation
grant. Verify actual token claims against the documented names without logging
tokens; a custom repository OIDC subject must be explicitly reconciled before
deploying. After apply, verify the approved manual main deployment can authenticate
and unrelated workflow/branch/event tokens are denied. Verify lifecycle still
authenticates through its own provider and no GitHub principal can impersonate
infra. Static tests/validation do not prove live WIF enforcement or IAM propagation.

## Image publication

Artifact Registry tag immutability is enabled. The production build script can
select components while retaining the existing all-image default:

```bash
# Core and AI do not need staging runtime values.
bash scripts/containers/build-images.sh \
  --components core-api,ai-service \
  --tag "$GIT_SHA"

# Web uses the canonical Core URL and a tag including its public build configuration hash.
CORE_PUBLIC_URL=https://api.staging.<domain>
public_config_hash="$(printf '%s\n' "staging" "$CORE_PUBLIC_URL" | sha256sum | cut -c1-16)"
bash scripts/containers/build-images.sh \
  --components web \
  --app-env staging \
  --next-public-api-url "$CORE_PUBLIC_URL" \
  --tag "${GIT_SHA}-${public_config_hash}"
```

Core/AI tags are the full 40-character Git commit SHA; Web appends its public
configuration hash. `latest` is never
published or deployed. During deployment, the workflow resolves each tag to
`LOCATION-docker.pkg.dev/PROJECT/offertrack/COMPONENT@sha256:DIGEST` and gives
the scan policy and then Cloud Run only that digest reference. A rerun reuses an existing immutable tag.
The exact image plus the commit-bearing Cloud Run revision suffix makes each
deployment traceable.

## Deployment workflow and rollback

`.github/workflows/deploy-staging.yml` is manual-only through
`workflow_dispatch`. The deploy job accepts only `refs/heads/main` and requires
the `STAGING_DEPLOY_ENABLED=true` repository-variable kill switch. Before cloud
authentication or deployment, the GitHub API must find a successful
push-triggered `CI` run on `main` for the exact selected `github.sha`; otherwise
the workflow fails closed. The workflow checks out and deploys that exact SHA.
The [source dependency OSV check](dependency-security.md) is advisory and runs
independently of staging operations.

After WIF authentication, deployment acquires the durable lifecycle lock and
checks that the state is ON, SQL is `ALWAYS/RUNNABLE` with no pending operation,
and the three services use automatic scaling. At least **70 minutes** must
remain at this check, covering the job's 60-minute timeout plus margin. Before
migration it checks again for at least **20 minutes**. OFF or an insufficient
lease fails with an instruction to activate or explicitly renew; deployment
never starts resources or extends a lease. The lock covers image preparation,
scans, candidates, migration, promotion, and smoke, and is released in an
`always()` step. Interrupted attempts require terminal-owner verification before
the next operation can take ownership.

The [deployment workflow](../.github/workflows/deploy-staging.yml) order is fixed:

1. authenticate through WIF as the deployer, acquire the lifecycle lock, verify
   ON and the remaining lease, and configure Artifact Registry;
2. reuse immutable tags, building/publishing only missing Core/AI and staging Web variants
   using [image preparation](../scripts/staging/prepare-deployment-images.sh) and
   the canonical Core URL before any candidate or migration;
3. resolve all three digests, scan each exact registry reference, and pass the aggregate gate;
4. create AI at zero traffic, call its IAM-authenticated health endpoint, then
   promote it and check health at its deterministic URL;
5. at the pre-migration lease check, pause the schedule, allow 120 seconds
   for dispatch propagation, drain mail executions and clear the release marker;
6. update the migration job to the Core digest and wait for a successful
   execution, including V14;
7. create Core at zero traffic, resolve the dedicated health-secret version
   from that revision, and require readiness plus authenticated dependency
   health without exporting the credential globally;
8. promote Core and check readiness at its deterministic URL;
9. create Web from its scanned digest at zero traffic, verify `/login`, then
   promote it;
10. run bounded staging smoke; update the paused sender to the scanned Core
    digest, verify the reconciled worker, and commit its release marker before
    enabling the schedule under a valid lease.

An AI failure stops before migration. A migration failure stops before Core and
Web. Core or Web candidates receive no traffic until ready and checked, leaving
the prior serving revision untouched on candidate failure. The workflow never
runs a reverse migration or destructive schema rollback. After promotion, a
smoke failure fails the workflow visibly but retains Cloud Run revision history
and immutable images for a manual traffic rollback. Database changes must be
forward/backward compatible with the previously serving Core because schema is
not rolled back automatically.

Manual application rollback selects an older known-good compatible service revision in
Cloud Run and moves traffic to it. For auth, use only a previously verified
session-aware Core and compatible Web/sender revisions under the
[auth recovery and rollback rules](auth-security-rollout.md#staging-recovery).
Keep maintenance until the [mail delivery gate](auth-security-rollout.md#auth-mail-delivery-and-rollout-gate)
is satisfied. Preparation or AI failure leaves the prior verified sender
running. A failed drain allows ON to recover the prior verified sender.
Failure after the pre-migration fence leaves mail paused until the next
successful rollout. If resumption fails after the marker is committed,
ordinary ON can resume the verified worker. For recovery, prefer the ordered,
CI-approved roll-forward workflow. If a previously verified session-aware
rollback is necessary, keep the schedule paused, preserve V14 and queue/session
state, verify all compatible images, and run a successful mail-aware release
before enabling the schedule again. Retain the verified explicit revision
route through subsequent template updates.

## Smoke and acceptance checks

`scripts/staging/smoke.sh` performs bounded HTTPS and control-plane checks:

- AI `/health` with a deployer Google ID token;
- Core liveness and readiness;
- the detail-free Core `dependencies` group, which checks database connectivity
  and Core-to-AI Google ID token plus `X-Internal-Api-Key` authentication;
- Web `/login`;
- latest-ready revision names and resolved revision image digests; and
- the migration job's Core image digest.

After smoke, the release controller checks successful migration, the serving
Core revision, and the worker's immutable image, identity, one-shot settings,
environment and numeric secret pins. Inbox delivery and SMTP/TLS acceptance require
the separately approved [delivery check](auth-security-rollout.md#auth-mail-delivery-and-rollout-gate).

The workflow uses the pinned `google-github-actions/auth` action to mint a
deployer ID token immediately before AI candidate verification and a fresh one
before smoke. Both include the deployer email and use
`https://offertrack-stg-ai-765846644391.europe-central2.run.app` as the audience,
including requests to the candidate tag URL. These token-only calls preserve the
existing WIF credentials used by gcloud. Each token is passed only in its
consumer step's `AI_ID_TOKEN` environment variable; smoke fails if it is absent
or blank. AI authorization headers reach curl through standard input.

It fails rather than skipping a downstream check. It reads no application
secret. Web `/login` can pass under maintenance and does not establish that
auth routes are open. Browser OAuth redirect, secure-cookie, and CSRF acceptance
is a separate [authorized real-browser staging test](auth-security-rollout.md#real-browser-acceptance)
after Google OAuth callback registration and reopening traffic.

## Guarded staging applies

Use [terraform_apply.py](../scripts/staging/terraform_apply.py) for changes to
an existing staging runtime. The controller and deploy jobs enforce the same
generation-guarded object lock. Terraform's backend lock alone cannot exclude
them. The Python entry point enforces this protocol locally. Raw `terraform apply`,
`git tf-staging apply`, Console and direct API writes bypass it. Restrict infra
impersonation to approved operators. Never invoke those paths for routine changes.

### One-time access and Git Bash setup

Use trusted merged code, Python 3.11+, Terraform 1.15.8, gcloud and the existing
GCS backend. Work from the repository root in a private, unrecorded terminal.
Keep local inputs in ignored `infra/terraform/staging/runtime.local.tfvars`,
with the **current** runtime enabled, current pins and domain. Discard old plans.
Never upload or log plan files, JSON, tfvars, access tokens or raw CLI diagnostics.

1. With workflows idle, the **foundation operator** uses approved short-lived ADC
   with backend, role administration, project and bucket IAM access. The only
   unlocked path checks and displays the operation role (only `run.operations.get`),
   its grant to the staging lifecycle account and the existing state role's
   grant to infra for exactly `lifecycle.json`. Check the project, principals,
   bucket and condition. Unknown grant inputs or extra changes block bootstrap.
   Run this in the foundation operator's shell, before using infra impersonation.

   ```bash
   set +x
   export STAGING_BASE_DOMAIN='your-owned-domain.example'  # replace with the existing base domain
   unset GOOGLE_IMPERSONATE_SERVICE_ACCOUNT GOOGLE_BACKEND_IMPERSONATE_SERVICE_ACCOUNT
   terraform -chdir=infra/terraform/staging init -reconfigure -input=false -lockfile=readonly
   python scripts/staging/terraform_apply.py --bootstrap-iam
   ```

2. Verify IAM propagation, including lifecycle operation GET access. The
   existing infra account gains only the conditioned get/create/delete grant
   on `lifecycle.json`. Its existing SQL, Run, Scheduler and edge roles supply
   live status and pause permissions. It receives no secret payload access.
   Both the active gcloud account and Terraform ADC must be authorized to
   impersonate `offertrack-stg-infra@offertrack-staging.iam.gserviceaccount.com`.
   Confirm the local alias sets both [GCS backend and provider impersonation](https://developer.hashicorp.com/terraform/language/backend/gcs#configuration-variables).
   Use this operator's shell with the same `STAGING_BASE_DOMAIN`.

   ```bash
   set +x
   git tf-staging init -reconfigure -input=false -lockfile=readonly
   python scripts/staging/terraform_apply.py --var-file runtime.local.tfvars
   ```

The Python command invokes Terraform directly with the alias's directory and
both impersonation variables. It obtains its own infra token via gcloud. No
GitHub token or deployer credentials are required. The guard records the unlocked
object generation, creates a private temporary plan and inspects `terraform show
-json` in memory. Review the configuration, local inputs and sanitized summary
before typing `apply`. Planning and approval leave expiry free to run. Any
intervening lifecycle write invalidates approval, even if its owner has already
finished. After approval the guard acquires the lock against that generation,
checks the live prerequisites and saved bytes, applies that exact file and
verifies the result before unlocking. Discard stale plans and rerun the guard.
Check for leftover private files after a hard kill.

After deployment a raw plan can show the deployed revision name changing to
null. When that is a service's only input difference, the guard replans once
with its existing name and requires a Terraform `no-op` for that service.
Leave `unchanged_service_revisions` out of local inputs. The
[pinned provider](https://github.com/hashicorp/terraform-provider-google/blob/v7.45.0/google/services/cloudrunv2/resource_cloud_run_v2_service.go#L4169-L4174)
sends a configured revision on update. For a changed template the guard leaves
the name unset so [Cloud Run generates a fresh revision](https://docs.cloud.google.com/run/docs/reference/rest/v2/projects.locations.services#RevisionTemplate).
Environment variables, secret pins and security settings remain visible.

### Ordered change window

1. Separate IAM additions/updates from all runtime work. IAM-only plans and
   closing maintenance are allowed while OFF. Keep current runtime inputs
   unchanged, set only `auth_maintenance_enabled=true`, and run the guard.
   Verify both hosts block application requests with 503 while exact probes
   work. Split mixed plans, resolve unknown inputs and review unrelated drift.
   Replacements, deletions and unrecognized resources require separate owner
   review. Never suppress drift or bypass the guard to force a rollout.
2. Run approved ON under maintenance and check the health summary and lease.
   If a service still floats on LATEST, run the updated **Deploy staging**
   on the approved baseline first. It pins the checked revisions by name.
   Confirm the permitted mail window before deployment. Allow 70 minutes
   remaining for each deployment and explicitly renew through ON if needed.
3. Change the intended Terraform runtime inputs, keeping maintenance true.
   Invoke the guard again. It requires a working ON lease with 20 minutes
   remaining, idle ALWAYS/RUNNABLE SQL, database-backed Core readiness, no
   migrations and explicit stable routing for each changed service. It pauses
   and drains mail, clears release evidence and rechecks the gates immediately
   before apply. It checks resource identity, generations, digests, readiness
   and unchanged routing afterwards. No Terraform candidate receives traffic.
4. After the guard releases its lock, run **Deploy staging** again. Never wait
   for deployment from inside an apply. Deployment alone verifies candidate
   readiness and authenticated dependencies with its pinned key, promotes the
   precise revision and verifies the sender pair. The schedule remains paused
   until this succeeds. An expired lease can trigger OFF between steps. Reconcile
   ON under maintenance and repeat the relevant gates without reviving old mail
   evidence.
5. Complete [controlled delivery](auth-security-rollout.md#controlled-delivery-before-reopening).
   Use a separate guarded maintenance-only plan to reopen. It requires a
   matching release and enabled schedule. Confirm browser acceptance.

For a new project with no lifecycle object, use the separate
[foundation bootstrap](#first-deployment-prerequisites) and
[bucket IAM bootstrap](#privileged-bucket-iam-bootstrap) with workflows disabled.
Keep SQL running through runtime creation and initialization. Use initial OFF
only for missing metadata. Never use foundation bootstrap for an existing
runtime template update.

### Local lock and stuck routing recovery

The lock records operation `terraform`, the infra identity and a random owner
ID. Record that ID with the operator and workstation. Neither a GitHub attempt
nor another local invocation may take this lock. The local guard refuses any
GitHub lock, including one needing terminal-attempt verification by a GitHub
worker. Never infer abandonment from age or lease expiry.

On partial apply, uncertain exit or interruption, expect a retained lock.
Stop and prove the exact operator process, Terraform/provider children and
backend writes terminal. Inspect the cloud operations privately. Confirm the
original operator has relinquished ownership. Preserve maintenance, paused
delivery and invalidated release evidence after runtime changes. Do not repair
by rewriting the marker or stealing the backend lock.

For a stuck Core route, first confirm the last operation is **terminal** in
the control plane. Matching generations alone do not prove this. Resolve an
abandoned apply using the owner checks below before starting a new reservation.
Close maintenance separately if needed.

Select the exact **previously verified** session-aware, schema-compatible
Core revision and immutable digest from a successful deployment and smoke
record. Verify its retained identity, ready condition, numeric pins and image.
With explicit rollback approval, restore only that prior route. Never select
a guessed suffix, a stateless revision or LATEST. For Git Bash with the
approved rollback identity and independently populated `PRIOR` and `DIGEST`:

```bash
set -euo pipefail
[[ "$PRIOR" =~ ^offertrack-stg-core-[a-z0-9-]+$ ]]
[[ "$DIGEST" =~ ^europe-central2-docker\.pkg\.dev/offertrack-staging/offertrack/core-api@sha256:[0-9a-f]{64}$ ]]
scope=(--project=offertrack-staging --region=europe-central2)
gcloud run revisions describe "$PRIOR" "${scope[@]}" --format=json |
  jq -e --arg rev "$PRIOR" --arg digest "$DIGEST" '
    .metadata.name == $rev and .metadata.labels["serving.knative.dev/service"] == "offertrack-stg-core"
    and .spec.containers[0].image == $digest
    and any(.status.conditions[]; .type == "Ready" and .status == "True")' >/dev/null
python scripts/staging/terraform_apply.py --reserve-recovery "$PRIOR"
```

Require a successful reservation and record its owner and generation. This
holds the shared lock, pauses and drains mail and invalidates the release.
For an outstanding Core PATCH it verifies the saved operation and original
template, scaling limits and routing, then allows only the selected route.
Missing acknowledgement, uncertain operation status or drift requires
investigation before any traffic change. Keep the reservation throughout.
If SQL is stopped, use the approved infra identity under the reservation to
start only `offertrack-stg-postgres`
(`gcloud sql instances patch offertrack-stg-postgres --project=offertrack-staging --activation-policy=ALWAYS`).
Verify operation success, idle ALWAYS/RUNNABLE SQL and no migrations. With the
approved rollback identity run the following command.

```bash
gcloud run services update-traffic offertrack-stg-core "${scope[@]}" --to-revisions="$PRIOR=100" --clear-tags
```

Confirm terminal success, settled generations, exact desired and observed
routing, no tags and readiness when enabled. If reconciliation remains stuck,
keep the reservation and escalate to the platform operator. For release of a
reservation or a proven abandoned local owner, read the current GCS generation
and owner privately. With those exact values run
`python scripts/staging/terraform_apply.py --recover "$OWNER_ID" "$GENERATION"`
and attest by retyping the owner ID. The command checks quiescence. For a
reserved Core write it rechecks the terminal operation, advanced and observed
generation, exact route, revision readiness and unchanged template and limits
before retiring just that write. Other writes stay pending. Unlock uses the
current generation. Any mismatch requires renewed investigation. Run ordinary
OFF (due expiry can also finish shutdown), then ON under maintenance and the
ordered deployment. No recovery command promotes a new revision.

## Terraform inputs, outputs, and validation

`enable_cloud_run_runtime` defaults to `false`, allowing an empty-project
foundation apply to create the repository, secret containers, database,
identities, and WIF without inventing image or secret values. Setting it
to `true` requires three valid `initial_images` digests. Runtime creation also
requires non-secret `google_oauth_client_id`, `smtp_host`, `smtp_username`,
`mail_from`, and numeric `secret_versions`. Keep environment-specific values in
an ignored `*.local.tfvars` file. Never put secret values there.

Useful non-secret outputs include canonical and API-reported service URLs, the
migration job name, Cloud Run resource names, deployer/runtime identities,
repository URL, WIF provider, and seed image digests. Private IP/CA outputs stay
marked sensitive to avoid routine console noise; no output is a credential.

Run the exact static checks:

```bash
terraform -chdir=infra/terraform/staging fmt -check
terraform -chdir=infra/terraform/staging init -backend=false -input=false -lockfile=readonly
terraform -chdir=infra/terraform/staging validate -no-color
python -m unittest discover \
  --start-directory scripts/staging/tests \
  --pattern 'test_*.py' \
  --verbose
```

A real plan/apply additionally needs the separately authorized infra identity
and external state-bucket access. CI and the staging deployer do not run
Terraform apply.

## Migrating an existing staging environment away from Memorystore

This is a one-time cutover; existing Redis counters are not copied. Policies and
limits stay unchanged, with fresh PostgreSQL counters at cutover.

1. Keep existing Memorystore and Core environment configuration while the normal
   deployment workflow migrates V10 and promotes the new Core/Web images. Verify
   candidate/dependency health and canonical application endpoints before
   removing infrastructure. The new Core ignores legacy cache environment values.
2. Using the authorized infra identity and existing runtime inputs/secret pins,
   review a targeted Terraform plan for the removed `google_redis_instance.staging`
   resource. Apply that removal while the Redis admin IAM grant is still present.
   Do not remove the VPC, subnet, private service access, or Cloud SQL resources.
3. Review and apply the full Terraform plan to remove obsolete environment
   values, outputs and the Redis admin grant, and change the Cloud SQL tier.
   Removing the API from Terraform management leaves it enabled because
   `disable_on_destroy = false`; no API-disable command is needed.
4. Verify readiness (application readiness plus database), authenticated
   dependency health (database plus AI), and rate-limit behavior. Monitor database
   capacity, latency, cleanup warnings, and rate-limit-store failures.

After Memorystore is removed, image rollback requires a PostgreSQL-capable Core
revision. Older Redis-dependent revisions require restoring their infrastructure
and configuration first. The additive V10 migration does not change existing
application tables or database role contracts.

## First deployment prerequisites

Before enabling the deployment workflow:

1. Confirm the external state bucket protections and infra identity access.
2. Review current GCP pricing and the Terraform plan for the exact project.
3. Apply with `enable_cloud_run_runtime = false` using the approved infra
   identity. This creates or reconciles the foundation, deployer publication
   rights, secret containers, and database without Cloud Run resources.
4. Add all ten secret versions through the non-logging process above.
5. Run the database role bootstrap through an authorized private path. New
   foundations define SQL as `NEVER`; the privileged initial bootstrap must
   explicitly start it for role/schema initialization. This is a one-time
   infrastructure/bootstrap operation before lifecycle adoption, not routine ON.
6. Build and publish seed Core/AI/Web images by full commit SHA. The Web seed
   uses the deterministic Core URL above. Record their digests.
7. Set `enable_cloud_run_runtime = true`, supply those digests and pinned secret
   version numbers, and review the full Terraform plan that creates the three
   services and migration job.
8. Execute `offertrack-stg-migrate` and require success before accepting Core or
   Web as usable. A first environment has no prior application revision to
   preserve; subsequent releases must use the workflow.
9. In Google OAuth, register the exact callback
   `https://api.staging.<domain>/login/oauth2/code/google`
   and the exact staging Web origin where the OAuth client requires it.
10. Run the workflow or equivalent candidate rollout once, then complete the
    real-browser OAuth/cookie/CSRF acceptance check.

Do not claim a deployment until Terraform apply, role bootstrap, migration job,
service rollout, and real staging checks have actually run.

## On-demand lifecycle

`scripts/staging/lifecycle.py` and `.github/workflows/staging-lifecycle.yml`
implement ON, OFF, and expiration reconciliation for the exact project/number,
region, three services, instance, migration job, mail job and schedule listed
above. They use
GitHub OIDC/WIF and bounded REST calls via the standard-library HTTP boundary
in `scripts/staging/cloud.py`. There is no permanent scheduler service, new
application endpoint, service-account key, or application database lease table.

The dedicated Terraform-managed bucket
`offertrack-staging-lifecycle-765846644391` stores `lifecycle.json`, separately
from `offertrack-staging-tfstate-2908/staging`. It contains only schema version,
project/region, `off` / `activating` / `on` / `stopping`, UTC `activated_at`,
`expires_at`, `updated_at`, a bounded phase name, and the owning GitHub run ID,
attempt, and operation. Optional `run_writes` records in-flight scaling intent,
operation names, minimum observed generations, scaling settings and a digest of
the template and routing invariants. `drain_seconds` and `drain_until` preserve
the longest timeout across retries even after tag removal. The optional
`mail_release` field records the verified
serving Core revision and sender job UID/generation. Earlier version-one
metadata remains valid. Extra AI/Web revision fields are discarded on write.
Missing or null release evidence keeps the sender paused. Deployment commits
the marker after migration, immutable-image and smoke gates. OFF retains it
for restart. OFF has no activation lease; an interrupted OFF begun
without a lease retains `stopping` with null lease timestamps and is always
eligible for OFF reconciliation. No runtime configuration, URLs with credentials, secret
values, database contents, or tokens enter this object. GCS generation-pinned
reads and `ifGenerationMatch` writes provide compare-and-swap protection. A
conflict fails; it never overwrites another operation. Terraform manages the
bucket and IAM, **not the mutable object**. Public access is prohibited and
uniform bucket-level IAM is enforced. Seven-day soft deletion aids operator
recovery; `prevent_destroy` and `force_destroy=false` protect the bucket.

The resource-changing jobs in both workflow files use `staging-operations` with
`cancel-in-progress: false`. Manual lifecycle first checks the dispatch's branch,
repository flag and domain, and input values in a validation job with empty
permissions, no checkout, and no environment or shared concurrency. Manual
lifecycle and deployment then use an `authorize` job with `environment: staging`
and no GCP/OIDC permissions. That
approval job has no concurrency group. The resource-changing job depends on its
success and has no environment; scheduled `expire` has neither an environment
nor an approval dependency. Workflow-level concurrency is deliberately absent:
an approval wait must not hold the operation group and block expiration. A
deployment approved after automatic OFF fails its activation check and must be
retried after an authorized ON; approval does not activate staging.
GitHub permits one running and, by default, one pending run; a later queued run
can replace the earlier pending run. This is not a FIFO or a guarantee that a
manual request will execute. Check that the requested run completed; redispatch
a replaced ON/OFF/renewal. Expiration checks always reread the durable lease
after obtaining the lock, so a delayed check cannot use a stale pre-renewal
expiration. An expired lease never authorizes taking a live deployment's lock.
The lock lasts across the complete deployment, including migration. On
interruption, recovery checks the exact previous GitHub **attempt** through the
Actions API and permits takeover only when it is `completed`. Missing GitHub
metadata, access failures, and active owners fail closed. There is no timed lock
stealing. Do not bypass this protocol with a parallel local operation, Terraform
apply, or manually launched migration.

### Bootstrap and GitHub configuration

PR #51 added the lifecycle controller. Operators must verify the live
prerequisites before enabling it in an environment.

- **Missing lifecycle metadata and compatible existing runtime.** Follow first
  adoption, including the scoped IAM preparation and approved OFF initialization.
- **Valid existing metadata.** Use the upgrade path for a working installation
  or the recovery path for an interrupted operation. Preserve the existing
  object and backend.
- **Unknown, invalid, inaccessible, or incompatible state.** Stop and determine
  the cause through the documented recovery or infrastructure process. Confirm
  the owner and migration state before resuming. An access error never establishes
  that metadata is missing.

#### First-time adoption on the existing staging runtime

1. Reserve a bootstrap window, keep new deployments disabled with
   `STAGING_DEPLOY_ENABLED=false`, and let existing deployments and migration
   executions finish. Leave repository variable `STAGING_LIFECYCLE_ENABLED`
   unset or `false` during separately authorized infrastructure preparation.
   Merge reviewed code to trusted `main` so `.github/workflows/staging-lifecycle.yml` and its script
   exist at the exact paths required by WIF. Merge alone does not create a
   lifecycle identity, bucket, or lease. Existing staging can still be active;
   the first OFF below performs its controlled shutdown. There is no earlier
   lifecycle OFF operation to invoke.
2. Use the existing staging Terraform backend and reviewed runtime inputs.
   Complete the **privileged bucket IAM bootstrap** below as the authorized
   bootstrap operator before the infra account's first bucket plan/refresh/apply.
   Then review/apply the full lifecycle infrastructure through the existing
   privileged foundation process: bucket, lifecycle service account, custom
   roles, resource/object IAM grants, dedicated WIF provider and impersonation
   binding, and activation/scaling ignores. Allow for IAM propagation; a
   successful static validation or IAM apply alone does not establish effective
   access. Terraform creates the bucket and IAM, **not `lifecycle.json`**.
3. Keep `enable_cloud_run_runtime=true`, current immutable images, and existing
   numeric secret pins for the existing runtime. Require all three services and
   the migration job to exist, and provision the paused mail schedule/job
   following [mail adoption](#auth-mail-schedule-adoption-and-replacement),
   with no unexpected replacement or edge/network
   change in the plan. A brand-new environment must first complete the database
   roles, schema, and runtime prerequisites above; normal ON does not run Flyway
   or repair an uninitialized schema. Do not recreate Terraform state or
   application resources to adopt lifecycle management.
4. Configure the GitHub **staging** environment to allow only `main`, preserving
   its existing approvals. Keep `main` as the default branch and enable scheduled
   Actions. Set repository variable `STAGING_BASE_DOMAIN` to the Terraform domain;
   it cannot be available only in the staging environment because the workers
   are environment-free. Confirm the applied lifecycle WIF provider/account match
   the workflow and its main-branch subject/event claims described below. Keep
   `STAGING_DEPLOY_ENABLED` disabled until deployment is separately authorized;
   that switch is independent of lifecycle operations.
5. Once separately authorized Terraform/IAM/WIF preparation is complete and
   the runtime and its serving schema have been verified compatible, set repository variable
   **`STAGING_LIFECYCLE_ENABLED=true` before dispatching initialization**. The
   flag gates manual OFF/ON as well as scheduled expiration, so initialization
   cannot run while it is false. On `main`, dispatch **Staging ON or OFF** with
   `operation=off`, `initialize=true`, and complete its staging approval:

   ```bash
   gh workflow run staging-lifecycle.yml --ref main -f operation=off -f initialize=true
   ```

   For an installation without prior metadata, this is the first lifecycle
   operation. After resource/migration checks it
   creates the missing object with generation zero in
   `gs://offertrack-staging-lifecycle-765846644391/lifecycle.json`, initially as
   `stopping` without an activation lease, then reconciles OFF. It records `off`
   with null lease timestamps only after the schedule is paused, all mail
   executions are quiescent, services are manual zero with no tags and SQL is
   owner-stopped. It never overwrites existing malformed state or
   bypasses a live operation lock. If interrupted, follow the recovery procedure
   below and rerun OFF; do not delete the object or invent a lease.
6. Require that initial OFF to finish successfully before ON or deployment.
   A scheduled check can start between enabling the flag and creating the object
   (including while initial OFF awaits approval). Missing metadata fails visibly
   without changing application resources; it is not initialized automatically.
   Require **OFF verified**, then verify a successful scheduled read of OFF
   without approval. A disabled schedule is skipped and establishes no resource
   state. An enabled flag alone also provides no evidence of automatic shutdown.
7. Run the first ON with `initialize=false` (the default) and a bounded duration:

   ```bash
   gh workflow run staging-lifecycle.yml --ref main -f operation=on -f hours=8
   ```

   Keep maintenance in place for the first mail-aware rollout. Complete its
   approval and require ON health checks and the durable UTC
   expiration to succeed. Prove repeat ON and explicit renewal, let a scheduled
   worker perform real automatic OFF, restart and verify retained data, then
   perform explicit final OFF. Maintenance remains Terraform-controlled. Leave
   `STAGING_LIFECYCLE_ENABLED=true` for normal ON/OFF and automatic expiration;
   setting it false disables automation and does **not** shut down resources.
   The first activation can report infrastructure healthy with mail paused
   before V14 exists. Enable deployment separately when authorized, and
   explicitly activate staging before deployment. Require the mail-aware
   release and separately approved delivery acceptance before reopening.

#### Upgrading an already-working lifecycle deployment

Use this path only when a lifecycle workflow already works on `main` and valid
durable state already exists. If no previous workflow exists, use first-time
adoption above instead.

1. Complete OFF using the existing working workflow while its current WIF trust
   still matches. Confirm OFF and let all operations finish, then temporarily
   set `STAGING_LIFECYCLE_ENABLED=false` for the workflow/provider cutover. Do not
   disable automation as a substitute for OFF while an active lease remains.
2. Merge the reviewed upgrade to `main`. While OFF, apply only the required
   IAM/WIF bootstrap and isolated maintenance changes. Defer existing service
   template changes to the [ON change window](#ordered-change-window).
   Preserve the bucket, `lifecycle.json`, runtime inputs, and state
   backend. Do not delete or reinitialize a valid lifecycle object, or add
   permissive trust rules to bridge old and new subjects.
3. Keep maintenance enabled for initial mail adoption. Once the updated worker
   claims and effective grants match, restore
   `STAGING_LIFECYCLE_ENABLED=true`. Run ordinary OFF (`initialize=false`) to
   reconcile/verify the retained state, verify scheduled checks, then run ON
   with the desired duration. Complete the separately approved mail-aware
   deployment and delivery acceptance.

Both paths retain contents/actions read and id-token write on resource-changing
jobs, while authorization jobs have `permissions: {}`. No new GitHub/GCP secret
values or separate environment are required. Do not disable staging/production
approvals for cost control.

The workflow uses provider
`projects/765846644391/locations/global/workloadIdentityPools/offertrack-github/providers/github-staging-lifecycle`
and account `offertrack-stg-lifecycle@offertrack-staging.iam.gserviceaccount.com`.
The separate provider checks immutable repository/owner IDs, exact repository,
`main`, exact lifecycle `workflow_ref`, the environment-free
`repo:Xandr1/offertrack:ref:refs/heads/main` subject, and only `workflow_dispatch`
or `schedule` events. Both actual workers are environment-free; the manual one
depends on the protected `authorize` job. This dependency in the trusted main
workflow enforces manual approval; WIF does not independently attest that a
previous job was approved. Protect changes to that workflow and the trusted
branch. An unrelated workflow, other branch/event, or environment subject is
not accepted. The approval job cannot mint an OIDC token.
For first-time adoption, install this WIF policy before enabling initialization;
there is no previous lifecycle subject or workflow to migrate. For an existing
deployment changing from environment-subject to branch-subject workers, follow
the upgrade path and keep staging OFF during that cutover. Do not introduce a
permissive transition rule. Verify actual OIDC claims and an autonomous expiration
run before relying on unattended shutdown. Default subject formatting is assumed;
a repository-wide custom OIDC subject must be explicitly reconciled with this
exact policy, never accepted through a wildcard.
Its unique mapped principal attribute prevents the broader existing deployment
provider from impersonating lifecycle. The deployer and infra identities retain
their distinct roles.

GitHub plan/visibility limits still apply to the existing manual gate. GitHub
documents required reviewers and wait timers as public-repository features on
Free, Pro, and Team; private repositories need a plan supporting those rules.
Environment branch rules and variables in private repositories require Pro,
Team, or Enterprise. Expiration does not rely on any environment protection
feature. See [GitHub environment protection availability](https://docs.github.com/en/actions/reference/workflows-and-actions/deployments-and-environments)
and [OIDC subjects and event claims](https://docs.github.com/en/actions/reference/security/oidc).

### Privileged bucket IAM bootstrap

This is an operator procedure, **not executed by local validation**. Use the
existing staging GCS backend and reviewed ignored runtime inputs (`staging.local.tfvars`
in these examples); never initialize new state or replace the existing bucket.
The bootstrap operator must already have approved custom-role/project-IAM
administration and access to the existing Terraform backend. Use that separate
operator's short-lived credentials, not the infra account whose grants are being
bootstrapped. A gcloud active account alone does not establish Terraform's ADC
identity; check the approved impersonation configuration before applying.

The pinned Google provider **7.45.0** calls `Buckets.Insert`, then immediately
`Buckets.Get` after creation; refresh uses GET and configuration updates use
PATCH followed by GET. Bucket IAM members use GET/PUT of the bucket IAM policy.
Therefore creation alone is insufficient. The required permission contract is:

| Permission | Scope and purpose |
| --- | --- |
| `storage.buckets.create` | Project; bucket creation is authorized on the project and cannot be restricted to a future bucket name. Existing dedicated create-only role is retained. |
| `storage.buckets.get`, `storage.buckets.update` | Exact lifecycle bucket; provider create/read/refresh/update. |
| `storage.buckets.getIamPolicy`, `storage.buckets.setIamPolicy` | Exact lifecycle bucket for lifecycle, deployer and infra object-access bindings. |

The latter four are in `offertrackStgLifecycleBucketManage`, bound at project
level with **both** exact `projects/_/buckets/offertrack-staging-lifecycle-765846644391`
resource name and `storage.googleapis.com/Bucket` type. The condition can be
installed before the bucket exists. It references no bucket resource in its
Terraform expression, so there is no dependency cycle. The bucket explicitly
depends on both infra grants. Neither role gives bucket listing/deletion,
object access, or access to the separate Terraform-state bucket. Bucket deletion
is intentionally excluded because `prevent_destroy=true` remains in force.

1. As the **bootstrap operator**, initialize the actual backend and prepare this
   narrowly targeted, saved IAM plan. Targets are only for this one-time
   permission prerequisite; routine plans/applies remain full-root operations.

   ```bash
   terraform -chdir=infra/terraform/staging init -input=false -lockfile=readonly
   terraform -chdir=infra/terraform/staging plan -input=false -var-file=staging.local.tfvars \
     -target=google_project_iam_member.infra_lifecycle_bucket_create \
     -target=google_project_iam_member.infra_lifecycle_bucket_manage \
     -out=lifecycle-bucket-bootstrap.tfplan
   terraform -chdir=infra/terraform/staging show -no-color lifecycle-bucket-bootstrap.tfplan
   terraform -chdir=infra/terraform/staging apply -input=false lifecycle-bucket-bootstrap.tfplan
   ```

   Review that only the two scoped roles/grants and their existing identity/API
   prerequisites are involved. This creates/updates the custom roles and installs
   the infra grants **using the operator's existing authority**, before the infra
   executor needs them. This also handles refresh of an already-existing bucket;
   `depends_on` alone does not order refresh before permission changes.
2. Account for **IAM propagation**. A successful IAM apply/readback is not proof
   of effective access. Using the existing approved short-lived infra
   impersonation path, verify metadata and IAM reads before a full infra plan if
   the bucket exists:

   ```bash
   gcloud storage buckets describe gs://offertrack-staging-lifecycle-765846644391 \
     --impersonate-service-account=offertrack-stg-infra@offertrack-staging.iam.gserviceaccount.com \
     --format='value(name)'
   gcloud storage buckets get-iam-policy gs://offertrack-staging-lifecycle-765846644391 \
     --impersonate-service-account=offertrack-stg-infra@offertrack-staging.iam.gserviceaccount.com \
     --format='value(version)'
   ```

   If the bucket does not exist yet, 404 is expected and does **not** prove
   permission sufficiency. Initial creation and immediate refresh remain a live
   acceptance check. On permission-denied or propagation failure, stop the full
   apply, confirm executor/condition/grants, and retry the reviewed operation
   only within a bounded operator window (for example ten minutes). If access
   still fails, investigate instead of granting Storage Admin or retrying
   indefinitely. Do not assume a fixed sleep makes IAM effective.
3. Through the existing foundation process, apply any remaining new roles/grants
   as the bootstrap operator if they exceed the infra account's existing custom
   role administration. Then use the infra identity for a reviewed full plan and
   apply, including the bucket. A partially created bucket is retained in GCP;
   after propagation, refresh/reconcile it through the existing state rather
   than delete/recreate it. Require metadata reads, configuration update, and
   bucket IAM reconciliation to work under the intended infra identity.
4. For an existing installation, the full plan intentionally removes the old
   bucket-local `roles/storage.admin` grant for infra. Establish/verify the new
   conditional grant first. The bucket's resource address, name, location,
   protections, object contents, and lifecycle/deployer object grants are
   unchanged. Require no bucket/SQL/Run replacement or unrelated changes.
5. No ad-hoc project Storage Admin grant is required or should remain. The two
   narrow infra bindings are permanent Terraform-owned prerequisites; removing
   them would break refresh/update. Remove only any separately recorded temporary
   bootstrap-operator IAM grants through the existing access process after
   acceptance, preserving the operator's pre-existing grants and the infra
   bindings. Retire the reviewed local plan files according to existing state/
   plan handling rules; no plans or credential files belong in Git.

Static contracts and `terraform validate` verify shape only. Live creation,
refresh, update, IAM reconciliation, propagation, and denied access to unrelated
buckets must still be tested. References: [provider bucket implementation](https://github.com/hashicorp/terraform-provider-google/blob/v7.45.0/google/services/storage/resource_storage_bucket.go),
[provider bucket IAM implementation](https://github.com/hashicorp/terraform-provider-google/blob/v7.45.0/google/services/storage/iam_storage_bucket.go),
[Storage permissions](https://docs.cloud.google.com/storage/docs/access-control/iam-permissions),
and [IAM propagation](https://docs.cloud.google.com/iam/docs/access-change-propagation).

Lifecycle IAM is deliberately limited:

| Scope | Permissions/use |
| --- | --- |
| Exact SQL instance, conditional project binding | `cloudsql.instances.get`, `cloudsql.instances.update`; read/poll operations and patch activation only |
| Three service IAM policies | `run.services.get`, `run.services.update`, `run.revisions.get`; scaling/tag cleanup and effective Core revision verification |
| Staging project, lifecycle only | `run.operations.get` to poll the exact returned Cloud Run operation |
| AI, Core and Web service accounts | `roles/iam.serviceAccountUser` on each identity for the `iam.serviceAccounts.actAs` check during Cloud Run scaling updates |
| Migration job IAM policy | `run.jobs.get`, `run.executions.list`; status only, no execute/cancel/update |
| Lifecycle object only | `storage.objects.get/create/delete`; overwrite requires delete, generation preconditions fence updates |
| Exact dependency-health secret | `roles/secretmanager.secretAccessor`, numeric serving-revision pin only |
| AI service only | `roles/run.invoker`; fresh health ID token |
| Project / exact URL map | `resourcemanager.projects.get` for identity; conditional `compute.urlMaps.get` for maintenance status |

The deployer additionally gets SQL **get only**, project identity read, and
read/write on this same metadata object to hold/release its lock. IAM cannot
restrict a JSON object's individual fields, or SQL/Run update permissions to
specific patch fields: the reviewed script uses precise SQL settings and Run
update masks. Cloud Run checks the existing service identity even on scaling
updates. Terraform grants lifecycle `actAs` only when the runtime is enabled,
excluding the migrator, deployer and infra accounts. Combined with service
update access, this permits changes beyond scaling. Protect the trusted workflow
and review its update masks. The grant does not allow direct token creation for
the runtime identities. Lifecycle has no direct Artifact Registry, migration
execution or IAM administration grants.
No broad project SQL/Run administrator role is added. The initial live
IAM acceptance must verify all these REST calls, especially conditional SQL
operation reads and scaling-only service updates, without broadening access on
an error. Permission references: [Cloud SQL methods](https://docs.cloud.google.com/sql/docs/postgres/iam-permissions),
[Cloud SQL conditions](https://docs.cloud.google.com/sql/docs/postgres/iam-conditions),
[Run permissions](https://docs.cloud.google.com/run/docs/reference/iam/permissions),
and [GCS object replacement](https://docs.cloud.google.com/storage/docs/json_api/v1/objects/insert).

Before the first updated ON/OFF or expiry, the privileged role administrator
creates `google_project_iam_custom_role.lifecycle_operation`, then binds
`google_project_iam_member.lifecycle_operation` to the lifecycle account.
Wait for propagation and verify a GET of a known staging operation under
that identity. [GetOperation](https://docs.cloud.google.com/run/docs/audit-logging#google.longrunning.Operations)
checks `run.operations.get`. Its [resource path](https://docs.cloud.google.com/run/docs/reference/rest/v2/projects.locations.operations/get)
is under the location, outside service IAM policies. The project binding permits
reading other known Run operations in staging. It grants no list, delete or
service update permissions. A 403 leaves reconciliation incomplete.

### Manual ON, renewal, and OFF

Use Actions → **Staging ON or OFF** → Run workflow on **main**, or:

```bash
gh workflow run staging-lifecycle.yml --ref main -f operation=on -f hours=8
# Explicit renewal starts a new bounded lease from now; verify this run completes.
gh workflow run staging-lifecycle.yml --ref main -f operation=on -f hours=8 -f renew=true
gh workflow run staging-lifecycle.yml --ref main -f operation=off
```

ON accepts integer **1–20 hours**, default **8**. With an existing unexpired
lease, repeated ON keeps the original expiration, even if `hours` differs.
An expired lease requires explicit renewal or OFF. A failed ON retains its
bounded lease and phase, allowing ON to resume or OFF to close the environment.
Manual validation checks the same integer bounds for either operation. Use
`renew=true` only with ON and `initialize=true` only with approved OFF
bootstrap or documented recovery. `STAGING_DEPLOY_ENABLED` is independent of
ON and OFF.

ON validates exact resource identities, immutable image locations, the existing
0/2 revision scaling limits, request timeouts, runtime service accounts, private
Core/AI networking mode, browser ingress/default URL settings, and Core auth,
URL, rate-limit, and numeric dependency-health configuration. It rejects
remaining tags with an instruction to clean them through OFF. It persists the
lease **before** enabling anything, waits for pending SQL operations, patches
only `activationPolicy=ALWAYS` with `settingsVersion`, and bounds SQL polling.
It restores **AI → Core → Web** to service-level `AUTOMATIC`, preserving existing
revisions, revision limits, template/image, and traffic distribution. The
REST PATCH sends
`scalingMode: AUTOMATIC` and `manualInstanceCount: null` with exactly
`updateMask=scaling.scalingMode,scaling.manualInstanceCount`; shutdown keeps
`MANUAL/0`. Reconciliation accepts a cleared count returned as null or omitted,
and requires it to be cleared before reporting success. The PATCH retains ETag
validation and does not set a template, image, `forceNewRevision`, or launch stage.
Google's example also changes launch stage; lifecycle intentionally limits the
mask to the two fields it owns, per the [PATCH API schema](https://docs.cloud.google.com/run/docs/reference/rest/v2/projects.locations.services/patch)
and [manual-to-automatic example](https://docs.cloud.google.com/run/docs/configuring/services/manual-scaling#rest_api).

Staging configures revision limits of 0–2 and leaves service min/max unset.
The API can omit the automatic service maximum in `MANUAL/0`. Only during a
switch between those modes may a service maximum appear on the automatic
side alone. It must be an integer at least as large as the revision maximum.
Two reported maxima must match. Changes to the minimum, other scaling fields,
or the revision template still fail reconciliation. Neither request writes
min/max. The controller does not persist service maxima across separate runs.
Compare the automatic maxima before OFF and after ON during live acceptance.
If an explicit service limit is introduced, revise this check before rollout.

Before activating SQL or services, ON checks maintenance, the schedule and the
mail release against the serving Core revision and reconciled sender UID/generation.
An absent or incompatible release outside maintenance fails before activation.
Under maintenance, ON may activate infrastructure with delivery paused for
first adoption or recovery.

ON verifies AI
`/health` with IAM, Core readiness, authenticated Core dependency health using
the **serving** revision's pinned dedicated key, and Web `/login`. Dependency
health proves the private DB/Core-to-AI path; the GitHub runner never connects
to the private SQL address. ON rechecks mail compatibility before resuming the
schedule under a valid lease, and rechecks maintenance before allowing recovery
with mail paused. The summary distinguishes the enabled trigger from actual
delivery. If maintenance remains enabled, follow the existing Terraform rollout
before reopening auth/application traffic.

OFF and due expiry verify project, instance, service and job identities, check
for active, pending, cancelling or uncertain migrations before runtime writes,
record `stopping` and pause and reread the exact mail schedule. They check its
target and retry policy. They skip reconciling services and continue independent
shutdown work, reporting the blocked phases and retaining SQL. Activation-only
checks such as browser ingress, image and environment drift still block ON
and deployment. They do not prevent shutdown of identified resources.
It allows 120 seconds for in-flight dispatches to appear, overlapping that
wait with disabling **Web → Core → AI** using service-level `MANUAL/0`.
Cloud Run explicitly leaves tag-only revisions active when scaling a service
to zero, so each disabling patch also removes **all** tags (including abandoned
`candidate` and unexpected names), dropping zero-percent tag-only entries and
preserving each positive-percent revision target. Tags are not restored by ON;
the next deployment validates and recreates its candidate. This necessary tag
cleanup is the only lifecycle traffic edit. See [Cloud Run disabling semantics](https://docs.cloud.google.com/run/docs/configuring/services/manual-scaling#disable_a_service).
The script waits for matching observed generations and no tags in either
desired or observed traffic. It permits cleanup even when the previous
candidate left a terminal failure condition. It then verifies the zero/tag
state while waiting the longest effective serving/tagged revision request
deadline (currently at most 60 seconds) plus the platform's 10-second termination
grace. After pending SQL operations finish, it checks migrations, the paused
schedule, and all retained mail executions (including older ones) for
quiescence, with a six-minute drain bound. Only then does it set SQL
`activationPolicy=NEVER`. It verifies operation completion, the NEVER
policy, and SQL Admin state `RUNNABLE`, which means either running **or
owner-stopped** in this API; `SUSPENDED` indicates another problem, not successful
OFF. Finally it records `off` with no lease. See [SQL state semantics](https://docs.cloud.google.com/sql/docs/postgres/admin-api/rest/v1/instances#sqlinstancestate).

OFF retains SQL data/backups, databases, service accounts, secrets, images,
revisions, job/service definitions, IAM, Terraform state, NAT/firewall/network,
load balancer, forwarding rule, reserved public IP, certificate, and DNS. A
repeated OFF reconciles any mismatch without deleting resources. Once OFF is
consistent, scheduled checks make only reads, including no metadata write.
If any mail check is uncertain, report incomplete shutdown and leave running
SQL available. A pause acknowledgement alone is insufficient. Verify the
dispatch grace and drain behavior with the actual control plane before
relying on it. Manual invocation and parallel changes invalidate that boundary.

### Automatic expiration and interrupted-operation recovery

The same workflow runs at **:13 and :43 UTC every hour**. It checks durable state
under the same lock as manual operations/deployment. Unexpired ON makes no
runtime changes when the trigger matches the release. A confirmed schedule or
release mismatch pauses delivery and reports failure. Transient Scheduler or
mail-job read failures are retried up to three attempts, with five seconds
between attempts. If the read remains inconclusive, the check fails visibly
with the schedule unchanged. An expired
ON/activation or an incomplete OFF reconciles OFF.
An unexpired but interrupted activation fails visibly and asks for ON/OFF
recovery; its expired lease can subsequently close it. Missing, malformed, or
inconsistent metadata/state fails visibly. A busy migration prevents shutdown;
the next scheduled or manual OFF retries without cancelling that execution.

The expiration job cannot wait for an environment reviewer: it has no environment
or approval dependency, and approval jobs do not own shared concurrency. GitHub
schedules can still be delayed, skipped, or disabled; active operations, pending
run replacement, queues, and GCP operation times add delay. This is **best-effort cost
control, not a strict shutdown deadline**. Monitor Actions and the actual lease
and resource state. Run manual OFF if an expired lease has not shut staging down. A renewal
is effective only when its workflow has written the durable new expiration.
Neither pending renewal nor ON execution implicitly extends it.

Use the GitHub job summary to verify the operation's outcome. ON requires
successful health checks and a lease that is still valid after lock release.
An unexpired scheduled result requires the same final deadline check. OFF
requires verification of Cloud Run, mail schedule/executions and SQL. The summary shows the UTC lease
expiry if present and maintenance only when the controller observed it.
Failed results label any lease timestamp as last confirmed. A runner outage can
leave the summary unavailable.

Errors report the bounded phase without API bodies, credentials, or protected
configuration. Calls have a 30-second network timeout; reconciliation
polls normally every five seconds, or 15 seconds for mail drain, with explicit deadlines.
After an uncertain metadata write, cleanup attempts to clear the lock using
the last acknowledged state and generation. If storage committed the write
without returning an acknowledgement, the newer generation blocks cleanup.
The next attempt verifies the previous owner is terminal before recovering its
lock. It waits for outstanding SQL/Run reconciliation and compares actual state
before issuing a new field-masked write. Every service PATCH requires a matching
regional operation, successful completion and independent verification of
generation, scaling, routing and template. A lost acknowledgement or terminal
error requires a settled reread and a fresh etag-guarded operation on retry.
An outstanding operation ID is polled first. Use the logged phase, service,
operation ID and error code to inspect the control plane privately.

Pending SQL work and the individual activation operation each have a 1,200-second
ceiling in either direction. SQL readiness retains its own 300-second ceiling.
All controller waits share the remaining job budget, reserving three minutes
for cleanup in the 40-minute lifecycle and 60-minute deployment jobs.

| Situation | Recovery |
| --- | --- |
| SQL startup failure/timeout | Lease remains `activating`; services stay disabled until SQL is ready. Rerun ON under the same lease, explicitly renew if expired, or OFF. |
| Partial Run shutdown/tag propagation failure | Phase remains `stopping`; SQL stays running. Rerun OFF; it reconciles already-disabled services and waits for pending operations. |
| Mail schedule drift, missing permission or drain timeout | Keep SQL available; reconcile the exact schedule and scoped grants with the approved infrastructure operator. Rerun OFF, confirm paused and idle, and verify OFF. |
| Incomplete mail-aware deployment or stale sender | Keep maintenance; normal ON may restore infrastructure under maintenance with mail paused. Reconcile abandoned candidate tags through OFF, activate again, and rerun the ordered release. Do not edit the release marker to authorize old images. |
| Cloud Run UpdateService denies `iam.serviceAccounts.actAs` during OFF | Verify the affected runtime identity in Audit Logs. Reconcile its service-account binding through Terraform while workflows are idle. After IAM propagation, check for scheduled recovery. If still stopping, run ordinary OFF without initialization and require **OFF verified**. |
| Workflow/runner interruption | Wait for/cancel the previous GitHub attempt and confirm it is terminal; the next workflow verifies that status before taking its lock. Do not manually clear a live lock. |
| `publish-result` failure | The observed deadline passed before the worker could report ON or an unexpired lease. Check the latest lifecycle outcome because another attempt may have renewed the lease. Verify OFF from a subsequent scheduled reconciliation, or use approved manual OFF on `main` and verify its outcome if shutdown is needed. |
| Expired lease during deployment | Running deployment keeps the lock; scheduled OFF waits. After completion it shuts down, unless an explicit renewal actually completed first. |
| Failed candidate left tags | OFF clears them while preserving stable traffic; then ON and deployment can proceed. |
| Wrong Terraform-managed configuration | Use the [guarded apply](#guarded-staging-applies) and retain maintenance. Never patch secrets/security through lifecycle. |
| Stuck route or interrupted local apply | Follow [operator recovery](#local-lock-and-stuck-routing-recovery) with the exact owner and prior verified revision. |
| Missing/corrupt metadata | Stop conflicting workflows and inspect SQL/services/migrations. Missing object: explicit OFF with `initialize=true`. Existing corrupt object: authorized bucket/infra operator restores a verified soft-deleted generation or, after proving all owners terminal, removes **only** `lifecycle.json` with a generation precondition and bootstraps OFF. No normal operation guesses a lease. |

For an actual SQL outage, billing suspension, failed migration, or application
health failure, repair the cause through existing authorized procedures. Never
recover by deleting SQL/state, rolling back the auth session schema, granting
broad admin to lifecycle, or clearing maintenance automatically.

### Live verification and cost comparison

These are post-apply acceptance steps, **not results established by unit tests**:

1. Inspect the effective dedicated IAM/WIF restrictions; confirm feature-branch,
   wrong-workflow, wrong-event, and unexpected environment-subject tokens cannot
   impersonate lifecycle. Verify manual workers start only after `authorize`.
2. Verify OFF and a successful scheduled read. Run a bounded ON and check its UTC
   expiry and health summary. Repeat ON and verify the deadline is preserved.
   Explicitly renew and verify the new deadline, then let that lease expire and
   verify a scheduled worker completes automatic OFF. Restart ON, verify retained
   data, then run explicit OFF and confirm final shutdown. Exercise interrupted
   and candidate-tag recovery with approved staging data. Coordinate migration
   tests separately. Confirm immutable image references, traffic percentages,
   security, and max instances throughout.
3. On OFF, independently check service-level manual zero and absence of desired
   and observed tags. Verify canonical, formerly tagged AI URLs with an IAM token
   and stable/candidate edge probes cannot reach the applications. Confirm SQL
   NEVER plus completed operations and stopped status in Console. After ON,
   verify readiness, authenticated dependencies, persisted data, and the first
   real AI outbound fetch after cold start through NAT/firewall boundaries.
   Verify the Scheduler state, execution quiescence before SQL stops, and
   retention of queued rows, leases, active/consumed reset links and sessions.
   After an approved mail-aware release, ON should restore scheduled delivery
   while services scale to zero. Observe trigger and execution history without
   generating Web traffic, and follow the controlled delivery gate.
4. Run a refreshed Terraform plan after OFF and after ON with the real runtime
   inputs. Require no activation/scaling drift, unchanged immutable images, no
   replacement, and no availability restoration or resumed mail schedule in
   unrelated changes. Apply only
   through the authorized infra process while workflows are idle.
5. Leave a manual ON or deployment waiting for `staging` approval while an expired
   lease's scheduled job runs. Confirm the scheduled worker runs without review,
   and the waiting approval owns neither GitHub operation concurrency nor the GCS
   lock. Verify schedule runs from default `main` and a delayed check after renewal
   reads the new lease. During separately authorized deployment acceptance,
   verify deployment rejects OFF and a lease below 70 minutes before preparing
   images, and requires at least 20 minutes remaining at its later check before
   migration.

OFF reduces running Cloud SQL compute and application serving usage. It does
**not** cost zero. No measured savings or fixed price estimate is claimed here.
The load balancer, forwarding rule, public IP, managed certificate, and DNS stay
attached so initial provisioning and TLS renewal remain possible; see
[Google-managed certificate requirements](https://docs.cloud.google.com/load-balancing/docs/ssl-certificates/google-managed-certs).

| Component retained during OFF | Expected billable component; verify by SKU |
| --- | --- |
| Cloud SQL | Persistent SSD storage, backups/PITR logs, applicable IP charges; compute stops after NEVER completes. Stopped time does not establish new successful backup/PITR coverage; verify retention and recovery objectives. |
| HTTPS edge | Global load-balancing/forwarding-rule hourly charges, applicable public IPv4 and processing usage. |
| Cloud NAT | Existing PUBLIC/AUTO_ONLY NAT on the primary subnet remains. Gateway usage is based on assigned resources; allocated NAT IP hours and processed traffic can still be billable. |
| Artifact Registry | Retained immutable images/storage and any transfer/scan usage. |
| Lifecycle bucket | Small object/soft-deleted-generation storage and read/write operation charges. |
| Scheduler/mail job | Scheduler job charges and retained logs; measure job/task CPU, memory, startup and empty-queue DB use during ON. Verify no dispatch/execution accrues after OFF drainage. |
| Other | Logging, Secret Manager access, network transfer, build/scan/workflow usage, and other usage-dependent services. |

NAT architecture is unchanged: regional router, auto-allocated IPs,
`LIST_OF_SUBNETWORKS` / primary IPv4 range, minimum 64 ports per VM, and the
AI-only firewall tag/rules. Public NAT pricing includes gateway assignment
hours, external IP hours, processed GiB, and transfer. Direct VPC assignments and
automatic IP release can lag service shutdown, so measure actual NAT/IP SKUs
instead of assuming zero. A permanent egress redesign is not justified by this
milestone. See [Cloud NAT pricing](https://cloud.google.com/nat/pricing).

For a straightforward comparison, use **Cloud Billing → Reports / Cost table**
in the existing billing account. Filter project `offertrack-staging`, choose
equal-duration baseline and post-rollout periods with comparable builds/tests,
group first by **Service**, then by **SKU**, and export CSV. Keep currency,
credits/discount treatment, timezone, and date range consistent. Record actual
ON hours from completed workflow/state timestamps alongside SQL compute,
storage/backup, Cloud Run, load-balancer/forwarding/IP, NAT/IP, Registry, Storage,
and Logging totals. Allow billing data to settle and exclude one-time bootstrap
usage from the recurring comparison. Project SQL compute hours should trend
toward the chosen 10–20 weekly ON hours rather than 168; monetary savings depend
on actual SKU rates/discounts and retained costs. No analytics stack or new
billing-export infrastructure is required.
