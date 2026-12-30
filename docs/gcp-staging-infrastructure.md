# GCP staging runtime and deployment

Use the procedure for the current state of staging. Cloud changes require separate authorization.

| Task | Start here |
| --- | --- |
| New project or missing lifecycle object | [Foundation](#first-deployment-prerequisites), then [lifecycle bootstrap](#bootstrap-and-github-configuration) |
| Change IAM, maintenance or runtime settings | [Guarded staging applies](#guarded-staging-applies) |
| Start, renew, deploy or stop | [ON and OFF](#manual-on-renewal-and-off) and [deployment](#deployment-workflow-and-rollback) |
| Interrupted operation | [Terraform lock or stuck Core](#local-lock-and-stuck-routing-recovery) or [workflow recovery](#automatic-expiration-and-interrupted-operation-recovery) |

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

The deployment workflow temporarily closes the existing browser routes during
rollout. Terraform still detects changes to the entire URL map and owns manual
maintenance. For application revisions the deployment workflow:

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

For routine releases, use **Staging ON or OFF** to activate staging, run
**Deploy staging**, test the application, then run OFF or let the lease expire.
Leave `auth_maintenance_enabled=false` in the normal Terraform inputs.
No Terraform apply is part of a routine deployment.

**One-time upgrade.** Before the first automated rollout, [bootstrap the two
edge roles](#deployment-edge-role-bootstrap), then review the separate IAM
bindings with the current manual setting. The deployer needs
[URL map get/update and backend use](https://cloud.google.com/compute/docs/reference/rest/v1/urlMaps/patch)
conditioned on the browser map and its four backends, plus project-level
[`compute.globalOperations.get`](https://cloud.google.com/compute/docs/reference/rest/v1/globalOperations/get)
to poll the exact operation. Verify those grants during authorized acceptance.
The lifecycle identity keeps read-only edge access. An existing or default
manual window stays closed until an operator completes the
[ordered change window](#ordered-change-window).

`.github/workflows/deploy-staging.yml` is manual-only through
`workflow_dispatch`. The deploy job accepts only `refs/heads/main` and requires
the `STAGING_DEPLOY_ENABLED=true` repository-variable kill switch. Before cloud
authentication or deployment, the GitHub API must find a successful
push-triggered `CI` run on `main` for the exact selected `github.sha`; otherwise
the workflow fails closed. The workflow checks out and deploys that exact SHA.
The [source dependency OSV check](dependency-security.md) is advisory and runs
independently of staging operations.

After WIF authentication, deployment acquires the durable lifecycle lock and
checks for an [outstanding URL map write](#recover-a-deployment-window).
It also checks that the state is ON, SQL is `ALWAYS/RUNNABLE` with no pending operation,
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
3. resolve all three digests, scan each exact registry reference, and pass the
   aggregate gate with existing availability unchanged. Immediately before AI,
   verify the exact host and GET probe rules and close both matchers in one
   fingerprint-checked PATCH unless already closed. Record the intent and
   [request ID](https://docs.cloud.google.com/compute/docs/reference/rest/v1/urlMaps/patch)
   before each PATCH and its operation name on acknowledgement. Wait for the operation
   and bounded routing probes. Web `/register` and Core `/auth/csrf` must
   return 503 with and without the candidate selector. Web `/login` and Core
   readiness must still work;
4. create AI at zero traffic, call its IAM-authenticated health endpoint, then
   promote it and check health at its deterministic URL;
5. at the pre-migration lease check, pause the schedule, allow 120 seconds
   for dispatch propagation, drain mail executions and clear the release marker;
6. update the migration job to the Core digest and wait for a successful
   execution, including V14 and V15;
7. create Core at zero traffic, resolve the dedicated health-secret version
   from that revision, and require readiness plus authenticated dependency
   health without exporting the credential globally;
8. promote Core and check readiness at its deterministic URL;
9. create Web from its scanned digest at zero traffic, verify `/login`, then
   promote it;
10. run bounded staging smoke; update the paused sender to the scanned Core
    digest, verify the reconciled worker, and commit its release marker before
    enabling the schedule under a valid lease;
11. recheck the active release and enabled schedule. Remove only deployment
    gates and wait for both application routes to return 200. A manual window
    instead requires verified 503s. Check the browser outcome in the summary.
    [Real inbox delivery](auth-security-rollout.md#controlled-delivery-before-reopening)
    is a separate acceptance exercise.

### Recover a deployment window

Failures before closure leave routing alone. Check the failed step and phase.
A timeout, cancellation or lost response can leave a PATCH running even while
both hosts still return 503. A late reopen can expose traffic. Treat routing
as unknown until reconciled. The runner tries to confirm the terminal result
and restore closure within its budget. Lock release and abandoned-owner
takeover preserve unresolved writes. Recovery never replays a reopen.

Before submitting a URL map PATCH, the same process can undo an unsent
intent if the exact snapshot, owner and request ID still match. It restores
any previous pending operation with a generation-conditional write. Once
submission may have started, a missing acknowledgement or empty operation
lookup cannot clear that evidence.

1. Verify the prior workflow attempt is terminal. If staging is ON with enough
   lease, **Deploy staging** reconciles a recorded operation under the lock
   before preparation. A failed or late reopen requires verified closure before
   a fresh rollout. Manual windows remain closed.
2. **OFF** and due expiry still pause mail and shut down safely. Use OFF to
   remove abandoned candidates or reclaim a terminated GitHub owner's lock.
   ON, renewal, runtime changes and manual routing plans cannot proceed with
   an outstanding write.
3. If the operation acknowledgement was lost, staging is OFF or the lease is
   too short, use the [normal infra shell](#one-time-access-and-git-bash-setup)
   with the correct domain and an idle lock. Run
   `python scripts/staging/terraform_apply.py --recover-edge`. This acquires the
   shared lock without running Terraform. Only the existing infra identity
   uses [filtered operation lookup](https://docs.cloud.google.com/compute/docs/reference/rest/v1/globalOperations/list)
   for a missing name. The guard checks the exact request ID, operation name,
   target and [terminal result](https://docs.cloud.google.com/compute/docs/reference/rest/v1/globalOperations/get).
   It may restore closure. It verifies the map and both hosts with and without
   the candidate header before clearing the write. While verified OFF the
   service health checks wait for ON. Mail release evidence is unchanged.
4. If the operation is still running, wait and retry. Missing, expired,
   mismatched or ambiguous operation evidence requires operator investigation.
   Keep staging OFF if uncertain. Never erase the pending write or use the
   current HTTP status alone as proof. Once reconciled, activate or renew ON
   if needed, fix the failed phase and rerun **Deploy staging**.

Both exact catch-all rules must have priority **1001** for automatic recovery.
Terraform reserves **1000** for operator control. The
[pinned provider](https://github.com/hashicorp/terraform-provider-google/blob/v7.45.0/google/services/compute/resource_compute_url_map.go#L6214-L6238)
tracks rule priority but omits rule descriptions. For a security cutover,
use the guarded `true` plan before deploying. It can also take over a failed
deployment by changing only those two priorities. Do not apply a `false`
plan to clear failed deployment gates. ON reports which owner holds the window.
Mixed rules or unrelated drift require operator investigation and reconciliation
before retrying. Never edit lifecycle metadata to reopen.

AI failure stops before migration. Migration failure stops before Core and Web.
Failed candidates leave serving traffic pinned. A smoke failure after promotion
leaves revision history and immutable images available for recovery. Keep the
schema compatible with the previous Core. Never reverse migrations.

Before the mail drain succeeds, ON can resume the prior verified sender.
After release invalidation, mail stays paused until a successful mail-aware
deployment. If only resumption failed after the marker committed, rerun ON.
Prefer a CI-approved roll-forward. For rollback, follow the
[Core reservation procedure](#local-lock-and-stuck-routing-recovery) and
[auth rollback rules](auth-security-rollout.md#staging-recovery).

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

[Plan validation](../scripts/staging/terraform_plan.py) ties the executor,
targets and lock requirement to a single mode. Use only one mode per command.

| Mode | Terraform credentials | Targets | Lifecycle lock |
|---|---|---|---|
| Normal | Infra impersonation | Full plan | Required for apply |
| `--bootstrap-iam` | Foundation operator | Operation role, lifecycle and infra grants | Unlocked, workflows idle |
| `--bootstrap-edge-roles` | Foundation operator | Two edge roles only | Required for apply, via infra |

Recovery commands run separately. If apply, verification or a Core reservation
write is interrupted, follow [lock recovery](#local-lock-and-stuck-routing-recovery)
before making another change.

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
   Use this operator's shell with the same `STAGING_BASE_DOMAIN`. For the first
   automated rollout complete the [edge role bootstrap](#deployment-edge-role-bootstrap)
   before the normal plan.

   ```bash
   set +x
   git tf-staging init -reconfigure -input=false -lockfile=readonly
   python scripts/staging/terraform_apply.py --var-file runtime.local.tfvars
   ```

For each normal apply, use the Python command above with the current local
inputs. It impersonates infra for the backend and provider. Review the
configuration and sanitized summary before typing `apply`. For IAM, check the
principal, scope, role and permission changes. Resolve unknown inputs first.
The guard accepts conditional grants only for the protected bootstrap and
the exact [deployer browser resources](#deployment-workflow-and-rollback).
Planning and approval leave expiry free to run. Any intervening lifecycle
write invalidates approval. The guard checks and applies the same saved plan
under the shared lock, verifies the result, then unlocks. Rerun after stale
approval. Check for private temporary files after a hard kill.

Deployment metadata alone requires no apply. Leave `unchanged_service_revisions`
out of tfvars. The guard preserves a deployed name only for an unchanged
service and verifies the replan. `No changes` ends without approval. Changed
templates get a fresh revision while the prior serving route stays pinned.

### Deployment edge role bootstrap

The infra account has role viewer access. Keep it that way. With the existing
lifecycle object initialized and workflows idle, a foundation operator needs
approved short-lived ADC for the existing backend and custom role creation,
plus permission to impersonate infra for the lifecycle lock. Use the same
staging domain, current inputs and state as [above](#one-time-access-and-git-bash-setup).
Do not initialize a new state or rerun the unlocked lifecycle bootstrap.

```bash
set +x
unset GOOGLE_IMPERSONATE_SERVICE_ACCOUNT GOOGLE_BACKEND_IMPERSONATE_SERVICE_ACCOUNT
terraform -chdir=infra/terraform/staging init -reconfigure -input=false -lockfile=readonly
python scripts/staging/terraform_apply.py --bootstrap-edge-roles --var-file runtime.local.tfvars
```

Approve creation only in `offertrack-staging`. Check the displayed permissions
for `offertrackStgDeploymentEdge` (`compute.urlMaps.get`, `compute.urlMaps.update`,
`compute.backendServices.use`) and `offertrackStgEdgeOperation`
(`compute.globalOperations.get`). The guard targets these two roles, accepts
unchanged matching roles on retry and applies the reviewed plan under the
generation-checked lock. It refuses role edits, replacements and bindings.
For an interrupted apply follow [lock recovery](#local-lock-and-stuck-routing-recovery).

End the privileged session. After propagation, use the normal infra shell and
`git tf-staging init -reconfigure -input=false -lockfile=readonly`, then
`python scripts/staging/terraform_apply.py --var-file runtime.local.tfvars`.
Review the IAM-only plan for the deployer, with five exact resource conditions
and one operation-read binding. Keep maintenance and all runtime inputs unchanged.
Never grant role administration to infra or deployer.

### Ordered change window

Use this exceptional procedure for infrastructure changes, incompatible auth
releases or controlled delivery acceptance that must finish before reopening.

1. **Close maintenance.** While OFF or ON, apply IAM separately, then set
   only `auth_maintenance_enabled=true` with existing runtime inputs. Verify
   both hosts return 503 for application routes and exact probes still work.
   Split mixed plans, resolve unknowns and investigate unexpected drift.
   Replacements, deletions and unrecognized resources require owner review.
2. **Establish the baseline.** Run [ON](#manual-on-renewal-and-off). Confirm
   SQL, health and lease. If traffic follows LATEST, first run the approved
   [deployment](#deployment-workflow-and-rollback) with existing inputs to pin
   verified routes. Allow 70 minutes of lease and an approved mail window.
3. **Apply runtime changes.** Keep maintenance enabled. Allow at least 20
   minutes of lease **after** the mail drain. If the lease check stops the
   apply, renew ON to restore a still-matching sender and replan. The guard
   rechecks SQL, readiness, idle migrations and pinned traffic before
   invalidating the release. Require a verified result with traffic unchanged.
4. **Deploy after unlock.** Only deployment promotes a checked candidate and
   verifies the sender pair. If expiry intervenes, restore ON under maintenance
   and repeat the affected gates. Never recreate release evidence by hand.
5. **Reopen while ON.** Require the matching release, enabled schedule and
   [controlled delivery](auth-security-rollout.md#controlled-delivery-before-reopening).
   Apply only `auth_maintenance_enabled=false` and confirm browser acceptance.

### Local lock and stuck routing recovery

**Identify the owner first.** A failed or interrupted apply can retain the
Terraform lock. Stop and verify the exact operator process, provider children
and backend writes. Obtain explicit handover and confirm all cloud operations
are terminal in the control plane. Age and matching generations alone prove
nothing. Never steal the backend lock or edit lifecycle metadata. For a GitHub
owner, use [workflow recovery](#automatic-expiration-and-interrupted-operation-recovery).

Read the current Terraform owner ID and GCS generation of
`gs://offertrack-staging-lifecycle-765846644391/lifecycle.json` privately into
`OWNER_ID` and `GENERATION`. If all services have settled and no route repair
is needed, skip to **Release**. Keep maintenance closed and mail paused after
an incompatible or partial update.

**Verify the target.** For a stuck Core, require maintenance. If unlocked,
close it with a separate guarded apply first. Select `PRIOR` and `DIGEST` from
a successful deployment and smoke record. Verify numeric pins, schema and
session compatibility under the [auth rollback rules](auth-security-rollout.md#staging-recovery).
Never use LATEST or a guessed revision. With explicit rollback approval run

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
```

**Reserve exactly one route.** Use the same guard version through release.
Choose one command in the infra shell.

- For an existing Terraform lock, keep it held throughout the repair.
  `python scripts/staging/terraform_apply.py --recover "$OWNER_ID" "$GENERATION" --reserve-recovery "$PRIOR"`
- With no lock, run
  `python scripts/staging/terraform_apply.py --reserve-recovery "$PRIOR"`

Retype the owner ID when prompted. For a still-reconciling Terraform update
or a lost lifecycle PATCH acknowledgement, supply the full regional operation
name from that update. It must be terminal and match Core's current UID and
generation. The guard always uses a saved operation ID when present. Investigate
missing or conflicting evidence. After reservation succeeds, record the returned
owner and **new generation**. Mail must be paused, drained and the release
invalidated. Keep other writers out.

**Restore traffic.** If SQL is stopped, use the approved infra identity under
the reservation to start it with
`gcloud sql instances patch offertrack-stg-postgres --project=offertrack-staging --activation-policy=ALWAYS`.
Confirm terminal success, idle ALWAYS/RUNNABLE SQL and no migrations. With the
approved rollback identity run

```bash
gcloud run services update-traffic offertrack-stg-core "${scope[@]}" --to-revisions="$PRIOR=100" --clear-tags
```

Require Core service `CONDITION_SUCCEEDED`, matching observed generation, the
exact desired and serving revision, revision readiness, no tags and unchanged
ingress and access settings. If still stuck, keep the lock and escalate to
the platform operator.

**Release.** Verify quiescence and the current owner and generation again.
Retype the owner ID to confirm

```bash
python scripts/staging/terraform_apply.py --recover "$OWNER_ID" "$GENERATION"
```

This clears only the verified Core write and unlocks conditionally. If the
reservation was abandoned before any change, the same command cancels it
once settled and preserves pending writes. To correct an untouched reservation
without unlocking, verify the new target and repeat the existing-lock command
with the current generation. Other changes block release. After repair run
ordinary OFF or confirm due expiry, then follow the [change window](#ordered-change-window).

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
9. [Register the Google callback](#google-oauth-client) on the existing staging client.
10. Run the workflow or equivalent candidate rollout once, then complete the
    real-browser OAuth/cookie/CSRF acceptance check.

Do not claim a deployment until Terraform apply, role bootstrap, migration job,
service rollout, and real staging checks have actually run.

## Google OAuth client

For `staging_base_domain` and `STAGING_BASE_DOMAIN` set to `myoffertrack.com`,
both Google buttons on `https://staging.myoffertrack.com` start at
`https://api.staging.myoffertrack.com/auth/oauth2/google/start`. Spring sends
the user to Google and handles the callback on Core. Terraform supplies
`GOOGLE_REDIRECT_URI=https://api.staging.<domain>/login/oauth2/code/google`.
Core startup, lifecycle preflight and candidate checks require this exact
callback for the configured domain.

For `redirect_uri_mismatch`, an authorized operator should:

1. Privately match the **serving Core revision's** `GOOGLE_CLIENT_ID` to
   Terraform's `google_oauth_client_id`. Verify its callback value too. Resolve
   any drift through the guarded configuration workflow. Never dump environment
   variables, authorization URLs, cookies, client secrets, codes, state or tokens.
2. Select the project that owns that ID in Google Cloud Console. Open
   [Google Auth Platform → Clients](https://console.cloud.google.com/auth/clients)
   and select the existing **Web application** with the exact client ID.
   The display name alone is insufficient.
3. Under **Authorized redirect URIs**, choose **Add URI**, enter
   `https://api.staging.myoffertrack.com/login/oauth2/code/google` and **Save**.
   [Google requires an exact match](https://developers.google.com/identity/protocols/oauth2/web-server),
   including scheme, case, path and absence of a trailing slash. The entry
   point, Web origin and Authorized JavaScript origins cannot substitute for
   the callback. Preserve other approved URIs and existing credentials.
4. After propagation and reopening, use [authorized browser acceptance](auth-security-rollout.md#real-browser-acceptance)
   to check both buttons, eligible new and returning accounts, `/dashboard`
   and the safe `/login?oauthError=google` failure path. Record outcomes only.

## On-demand lifecycle

[Staging ON or OFF](../.github/workflows/staging-lifecycle.yml) and
[deployment](../.github/workflows/deploy-staging.yml) share the
`staging-operations` concurrency group with cancellation disabled. Validation
and manual staging approval have no cloud permissions and do not hold the
group. Resource-changing jobs run after approval. Scheduled expiry needs no
review. A later queued run can replace a pending one. Verify completion and
redispatch a displaced request. Approval never starts staging or renews a lease.

The durable lock and lease live in
`gs://offertrack-staging-lifecycle-765846644391/lifecycle.json`, separate from
the Terraform backend. Terraform manages the private bucket and grants.
Only authorized workers and the infra guard update the object using GCS
generation preconditions. A conflict stops the operation. The object holds
ownership, lease timestamps, retry and drain evidence and the verified mail
release. [Lifecycle state handling](../scripts/staging/lifecycle_state.py)
validates v1 snapshots and fences lock updates by object generation.
An optional `edge_write` records the close or reopen intent, request
UUID and acknowledged operation name independently of lock ownership.
A routing reservation temporarily binds the original and approved
Core states to the lock. Never store credentials, runtime settings or database
contents here. Uniform bucket IAM, public access prevention, seven-day soft
deletion, `prevent_destroy` and `force_destroy=false` protect recovery.

Expiry rereads the lease under lock. An expired lease cannot displace an
owner. A workflow may recover a GitHub lock only after the Actions API proves
the exact previous attempt completed. Missing evidence blocks takeover.
For a local owner follow [Terraform recovery](#local-lock-and-stuck-routing-recovery).
Never start a parallel migration, apply or manual job invocation.

### Bootstrap and GitHub configuration

First establish whether the lifecycle object exists. Preserve valid metadata
and use the [upgrade procedure](#upgrading-an-already-working-lifecycle-deployment)
or [recovery](#automatic-expiration-and-interrupted-operation-recovery).
Stop on invalid state or access errors. Only confirmed absence permits initialization.

#### First-time adoption on the existing staging runtime

1. Merge reviewed code to trusted `main`. Keep `STAGING_DEPLOY_ENABLED=false`
   and `STAGING_LIFECYCLE_ENABLED=false` during authorized preparation. Let
   deployments and migrations finish. With no object, the initial OFF below
   performs the first controlled shutdown.
2. Follow [privileged bucket IAM bootstrap](#privileged-bucket-iam-bootstrap)
   before infra's first bucket refresh. Using the existing backend, apply the
   foundation grants, lifecycle identity, WIF provider, impersonation binding
   and scaling ownership. Verify IAM propagation. Keep the existing runtime
   enabled, its digests and numeric pins unchanged. Require all three services,
   migration job, [paused mail job and schedule](#auth-mail-schedule-adoption-and-replacement)
   and a compatible schema. Stop on replacement or unplanned edge/network changes.
3. Keep `main` as default, enable scheduled Actions, restrict the **staging**
   environment to `main` and preserve approvals. Set `STAGING_BASE_DOMAIN`
   at repository scope for the environment-free workers. Verify the WIF claims
   below before enabling access.
4. Set **`STAGING_LIFECYCLE_ENABLED=true` before dispatching initialization**.
   Approve this one-time manual OFF on `main`.

   ```bash
   gh workflow run staging-lifecycle.yml --ref main -f operation=off -f initialize=true
   ```

   The worker creates missing metadata conditionally as `stopping` without a
   lease. Scheduled checks cannot initialize it and can fail until it exists.
   If interrupted after creation, retry ordinary OFF. Require **OFF verified**
   and a successful autonomous read of OFF before ON or deployment.
5. Under maintenance, follow [manual ON](#manual-on-renewal-and-off) and the
   [live checks](#live-verification-and-cost-comparison). Confirm health and
   UTC expiry, repeat ON, renew, observe automatic OFF and verify retained
   data after restart. Enable deployment separately when approved. Mail stays
   paused until the first verified release. Finish with OFF. Disabling the
   flag stops automation and leaves running resources active.

#### Upgrading an already-working lifecycle deployment

1. With a working lifecycle and valid metadata, finish OFF under the existing
   trust policy and wait for all operations to finish. Only then temporarily
   set `STAGING_LIFECYCLE_ENABLED=false` for the worker/WIF cutover.
2. Merge to `main`. Preserve the bucket, lifecycle object, backend and runtime
   inputs. While OFF, apply the required IAM/WIF bootstrap and close maintenance
   separately. Never bridge subjects with a permissive trust rule.
3. Verify effective grants and worker claims, restore
   `STAGING_LIFECYCLE_ENABLED=true`, run OFF with `initialize=false` and verify
   autonomous expiry checks. Follow the [ON change window](#ordered-change-window)
   for runtime changes and mail adoption.

**Worker identity for both paths.** Verify the dedicated provider
`projects/765846644391/locations/global/workloadIdentityPools/offertrack-github/providers/github-staging-lifecycle`
and `offertrack-stg-lifecycle@offertrack-staging.iam.gserviceaccount.com`.
Match immutable repository and owner IDs, exact repository, `main`, lifecycle
`workflow_ref`, `repo:Xandr1/offertrack:ref:refs/heads/main` and only
`workflow_dispatch` or `schedule`. Reconcile custom OIDC subjects explicitly.
Keep the mapped principal distinct from deployment and infra.

Only resource-changing workers need contents/actions read and id-token write.
Protect the trusted workflow and branch. Manual approval is enforced by the
dependency on `authorize` with `permissions: {}`. WIF alone cannot establish
approval. Preserve staging and production protections.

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

**ON** validates resource identities, immutable images, scaling, timeouts,
ingress, networking, auth and secret pins. Remove leftover tags through OFF.
It checks the schedule and serving Core/sender release before activation.
Missing or incompatible evidence blocks ON outside maintenance. Under
maintenance, recovery can proceed with mail paused.

ON records the lease before starting SQL and restoring **AI → Core → Web**
to automatic scaling. It checks IAM-authenticated AI health, Core database
readiness, dependency health with the serving revision's key and Web `/login`.
Require the successful summary and UTC expiration. Mail resumes only with
matching release evidence under a valid lease. An enabled trigger alone does
not prove delivery. Follow the [deployment gates](#deployment-workflow-and-rollback)
and [mail acceptance](auth-security-rollout.md#auth-mail-delivery-and-rollout-gate)
before reopening.

**OFF and due expiry** check identities and rule out active, pending,
cancelling or uncertain migrations. They record `stopping`, pause and confirm
the mail trigger and disable **Web → Core → AI** with `MANUAL/0`. A stuck
service leaves SQL running while independent services can stop. ON-only
configuration drift does not prevent safe shutdown.

[Tagged revisions can remain active at zero](https://docs.cloud.google.com/run/docs/configuring/services/manual-scaling#disable_a_service).
OFF removes every tag while preserving positive traffic targets. Deployment
recreates its candidate. The controller checks disabled state and generations
before and after the longer of the remaining 120-second mail dispatch grace
and the actual longest serving/tagged request timeout plus 10 seconds.
Retries retain the request deadline. After pending SQL work it checks the
paused schedule, all retained mail executions (six-minute bound), service
generations and migrations before stopping SQL. Uncertainty keeps SQL available.

Require **OFF verified**, including no tags, quiescent jobs and completed SQL
activation policy `NEVER` with [SQL Admin state](https://docs.cloud.google.com/sql/docs/postgres/admin-api/rest/v1/instances#sqlinstancestate)
`RUNNABLE`. `SUSPENDED` is a failure. OFF clears the lease and preserves the
verified release, data, backups, images, revisions, secrets, IAM, edge and
network resources. Repeated verified OFF checks are read-only.

During live acceptance compare automatic service maxima before OFF and after
ON. Cloud Run may omit the automatic maximum in manual mode. Any returned
automatic limit must accommodate the revision maximum of two. Review the
scaling checks before introducing explicit service limits.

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

Schedules can be late, skipped or disabled. Monitor Actions and the durable
lease. Run manual OFF if staging stays up past expiry. A pending renewal has
no effect until committed. A failed summary shows only the last confirmed
timestamp. If the runner failed, inspect the owner and live resources before
retrying.

Use the logged phase, service, operation ID and error code to inspect the
control plane privately. On a lost acknowledgement or terminal error, the
next owner checks outstanding operations and rereads actual state before any
repair. An unacknowledged metadata write can leave a retained lock. Verify
the exact owner before recovery.

Pending SQL work and the individual activation operation each have a 1,200-second
ceiling in either direction. SQL readiness has a 300-second ceiling. Waits
share the remaining job budget, reserving three minutes for cleanup in the
40-minute lifecycle and 60-minute deployment jobs.

| Situation | Recovery |
| --- | --- |
| SQL startup failure/timeout | Lease remains `activating`; services stay disabled until SQL is ready. Rerun ON under the same lease, explicitly renew if expired, or OFF. |
| Partial Run shutdown/tag propagation failure | Phase remains `stopping`; SQL stays running. Rerun OFF; it reconciles already-disabled services and waits for pending operations. |
| Mail schedule drift, missing permission or drain timeout | Keep SQL available; reconcile the exact schedule and scoped grants with the approved infrastructure operator. Rerun OFF, confirm paused and idle, and verify OFF. |
| Incomplete mail-aware deployment or stale sender | Keep maintenance; normal ON may restore infrastructure under maintenance with mail paused. Reconcile abandoned candidate tags through OFF, activate again, and rerun the ordered release. Do not edit the release marker to authorize old images. |
| Cloud Run UpdateService denies `iam.serviceAccounts.actAs` during OFF | Verify the affected runtime identity in Audit Logs. Reconcile its service-account binding through Terraform while workflows are idle. After IAM propagation, check for scheduled recovery. If still stopping, run ordinary OFF without initialization and require **OFF verified**. |
| Workflow/runner interruption | Wait for/cancel the previous GitHub attempt and confirm it is terminal; the next workflow verifies that status before taking its lock. Do not manually clear a live lock. |
| Unresolved browser routing | Follow [deployment window recovery](#recover-a-deployment-window) before ON or changing routes. OFF remains available. |
| `publish-result` failure | The observed deadline passed before the worker could report ON or an unexpired lease. Check the latest lifecycle outcome because another attempt may have renewed the lease. Verify OFF from a subsequent scheduled reconciliation, or use approved manual OFF on `main` and verify its outcome if shutdown is needed. |
| Expired lease during deployment | Running deployment keeps the lock; scheduled OFF waits. After completion it shuts down, unless an explicit renewal actually completed first. |
| Failed candidate left tags | OFF clears them while preserving stable traffic; then ON and deployment can proceed. |
| Wrong Terraform-managed configuration | Use the [guarded apply](#guarded-staging-applies) and retain maintenance. Never patch secrets/security through lifecycle. |
| Stuck route or interrupted local apply | Follow [operator recovery](#local-lock-and-stuck-routing-recovery) with the exact owner and prior verified revision. |
| Missing/corrupt metadata | Stop conflicting workflows and inspect SQL/services/migrations. Missing object: explicit OFF with `initialize=true`. Existing corrupt object: authorized bucket/infra operator restores a verified soft-deleted generation or, after proving all owners terminal, removes **only** `lifecycle.json` with a generation precondition and bootstraps OFF. No normal operation guesses a lease. |

For an actual SQL outage, billing suspension, failed migration, or application
health failure, repair the cause through existing authorized procedures. Never
recover by deleting SQL/state, rolling back the auth session schema, granting
broad admin to lifecycle, or bypassing the verified deployment or manual gates.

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
