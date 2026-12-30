# Staging auth-security rollout

This runbook applies only to `offertrack-staging` in `europe-central2`.
Routine releases use [automated deployment maintenance](gcp-staging-infrastructure.md#deployment-workflow-and-rollback).
Activate staging, deploy, confirm normal traffic, test and turn it OFF or let
the lease expire. Deployment checks the sender release and Scheduler. Real
inbox acceptance requires separate authorization.
After a cancellation or an uncertain URL map update, follow
[deployment window recovery](gcp-staging-infrastructure.md#recover-a-deployment-window)
before activating staging or changing a manual window. OFF remains available.

The security cutover below requires a **manual** window and reauthentication. Follow
[ADR 0002](adr/0002-refresh-token-session-lifecycle.md) and
[ADR 0003](adr/0003-same-site-browser-auth.md); do not restore stateless auth.

## Prerequisites

- Activate staging through **Staging ON or OFF**, operation `on`, with enough
  lease time for the cutover. Use explicit `renew=true` if extending an existing
  lease. Require **ON verified after health checks** in the lifecycle summary
  and check its UTC expiry. Deployment requires 70 minutes remaining at lock
  acquisition and 20 minutes at its later check. The lifecycle workflow only
  reports observed maintenance. The cutover below controls `auth_maintenance_enabled`
  through Terraform.
  See [lifecycle setup and recovery](gcp-staging-infrastructure.md#on-demand-lifecycle).
  For first adoption reserve maintenance before ON. The legacy serving schema
  can pass health while the auth-mail schedule stays paused. Complete the
  [schedule adoption](gcp-staging-infrastructure.md#auth-mail-schedule-adoption-and-replacement)
  and approved initial OFF (only when metadata is confirmed missing), or
  ordinary OFF for existing metadata, before the first activation.
- Keep `staging` protection rules on the manual authorization jobs. Actual
  lifecycle/deployment workers require that authorization before entering shared
  concurrency; scheduled expiration has no environment or approval dependency.
  An approval wait therefore cannot block automatic OFF. If OFF occurs while
  deployment awaits approval, its subsequent activation check fails until staging
  is explicitly activated again.
- Require a successful `ci.yml` push run on trusted `main` for the exact
  deployment SHA. The immutable deployment images must pass the blocking
  [Trivy policy](container-images.md#container-vulnerability-policy).
- Select a commit with passing backend, Web, Terraform/staging, container-smoke,
  and Playwright checks. Keep immutable image digests and revision names.
- Set Terraform `staging_base_domain` and GitHub `STAGING_BASE_DOMAIN` to the
  same owned registrable domain. Web is `https://staging.<domain>`; Core is
  `https://api.staging.<domain>`. Keep the existing DNS provider.
- Provision the shared HTTPS edge. Point both DNS A records at
  `browser_ipv4_address`, remove conflicting records, check CAA, and wait for
  the managed certificate covering both hosts to become ACTIVE.
- Follow the [Google OAuth client procedure](gcp-staging-infrastructure.md#google-oauth-client)
  for the exact Core callback. Keep the old callback only until cutover verification completes.
- Verify pinned secrets, database roles, and the narrow Google-callback log
  exclusion for every relevant Cloud Run/LB log destination. Keep ordinary
  request logs and useful PostgreSQL error diagnostics.

## Maintenance-window sequence

Use this sequence for a security cutover or any release that must stay closed
after deployment. The automation verifies the operator's gates and leaves them in place.

1. Notify staging users and use the [staging guard](gcp-staging-infrastructure.md#guarded-staging-applies)
   for a separate `auth_maintenance_enabled=true` apply before
   switching browser traffic. Confirm application/auth routes return 503,
   including with a forged candidate selector; exact deployment probes remain
   available. Restrict old/default Web/Core entry points as configured.
2. Follow the [ordered change window](gcp-staging-infrastructure.md#ordered-change-window).
   Keep SQL ON and healthy serving revisions pinned for Core changes, including
   SMTP and shared secrets. Apply same-site public URLs, exact Web CORS origin,
   the Google callback, host-only Lax cookies, 15-minute access JWTs, seven-day
   inactivity, 30-day absolute expiry and ten sessions. Check effective SQL
   logging without printing credentials.
3. After the guard unlocks, check aggregate outbox backlog and the approved
   delivery window. Run [Deploy staging](gcp-staging-infrastructure.md#deployment-workflow-and-rollback)
   for the CI-approved commit under maintenance. Require the three image scans,
   mail drain, Flyway through V15, candidate checks, smoke and verified sender
   release in workflow order. Never run a parallel migration or apply.
4. For Core, verify candidate readiness and authenticated dependency health
   using its pinned health key, plus the workflow's runtime URL/session checks.
   For Web, verify the candidate `/login` probe, which can pass while maintenance
   is enabled. The public `X-OfferTrack-Route: candidate` header only selects these probe routes; it
   grants no authentication or maintenance exemption for application routes.
5. Confirm serving revisions, immutable digests, migration success, and matching
   Web/Core/sender configuration. Before reopening, the
   [separate mail trigger](#auth-mail-delivery-and-rollout-gate)
   must be operational under an approved rollout, with backlog checks and
   controlled end-to-end delivery. Web's public API URL is compiled into its image,
   so a runtime environment change alone is insufficient. Run staging smoke while
   maintenance remains active.
6. Review and apply a separate guarded maintenance plan setting
   `auth_maintenance_enabled=false`. Confirm normal routes reopen, then
   immediately perform the browser acceptance checks below. Re-enable
   maintenance if a release gate fails.
7. Publish the new staging Web URL, require users to sign in again, reissue any
   old query-format recovery links, and remove the old Google callback after
   successful verification. Old-host cookies cannot be cleared from the new
   hostname; they do not provide compatibility.

## Real-browser acceptance

With separate live acceptance authorization, use disposable staging accounts.
Run the opt-in deployed-service suite (it starts no servers), selecting one
project per invocation and supplying a different authorized account for each
project:

```bash
E2E_BASE_URL="https://staging.${STAGING_BASE_DOMAIN}" \
E2E_API_URL="https://api.staging.${STAGING_BASE_DOMAIN}" \
  pnpm --dir apps/web exec playwright test \
  --config playwright.auth-staging.config.ts --project=chromium
```

Repeat with `--project=firefox` and `--project=webkit`, setting the corresponding
account for each run. Supply `E2E_STAGING_EMAIL` and `E2E_STAGING_PASSWORD` through the local process
environment; never commit or print them. Keep traces, HAR, storage-state uploads,
videos, and credential-bearing screenshots disabled.

For each project, confirm all credential-dependent session tests in
[auth-session.spec.ts](../apps/web/e2e/auth-session.spec.ts) actually ran and passed:
cross-tab refresh/logout, reauthentication without Web Locks, and logout-all.
Any skipped, missing or failed credential-dependent session test invalidates
staging acceptance, even if Playwright exits successfully. Local-only scenarios
and the separately authorized rate-limit probe retain their existing skip rules.

Verify Chromium, Firefox, and WebKit with third-party cookies blocked: password
login, reload with access removed and refresh retained, multi-tab refresh/logout,
logout-all, and failed refresh returning to login. Inspect cookies on a Core URL
under `/auth` to include the narrow refresh cookie. Manually verify the real
Google redirect/callback and account claim, including removal of the old
unverified password. Verify fragment-only recovery links.

Each staged browser project tries seven policy-rejected passwords on each
verification and reset form. Request validation precedes both token and IP
quotas, so these submissions consume zero of the ten token and twenty IP
attempts per policy per hour. The five policy-valid
submissions per form run only against the isolated local stack, where verification uses the default ten token and twenty IP attempts per hour.
The reset-token and reset-IP limits in `application-e2e.yml` are both 10000
per hour for the synthetic suite. The same-tab and Mailpit scenarios also remain local,
adding one same-tab verification attempt and two Mailpit confirmations using their own links.
The normal staged session flow budgets one cross-tab rotation and up to two
rejected refresh attempts after logout-all and credential removal per project.
The missing-CSRF request is rejected before the refresh guard, and the
no-Web-Locks case expects zero rotations. Refresh has its own default
120-per-IP limit per 15 minutes.

The existing staged session tests budget five successful password logins per
browser project (one cross-tab, one without Web Locks, and three logout-all
logins). Across Chromium, Firefox, and WebKit, the shared staging account
would need fifteen login attempts within one window, exceeding the default
five-per-email limit per 15 minutes. Fifteen of the twenty IP attempts
would leave five in a clean IP window.
Use one project per authorized account and confirm that both the account and
shared source IP have adequate remaining quota before each invocation. Consult
the effective limits (defaults in [Core configuration](../apps/core-api/src/main/resources/application.yml))
and other traffic in the same window. If quota is
insufficient, defer the run until a new window. Treat unexpected 429 responses
as failures and preserve quota, assertions and retry behavior.

Run `E2E_RATE_LIMIT_PROBE=true` separately when consuming that source IP's login
window is acceptable; forged forwarding headers must not select a different
rate-limit IP. Inspect sanitized auth outcomes, request correlation, and actual
PostgreSQL negative-path diagnostics for prohibited values. Static tests cannot
prove deployed forwarding, TLS, Google configuration, or browser cookie policy.
Record live results separately from local and CI evidence.

## Registration and email verification cutover

Deploy matching Web, session-aware Core and auth-mail images under maintenance.
Drain the sender and migrate through V15 before starting the new Core and sender.
Verify runtime DML access to `pending_registrations`. Keep the additive schema
on rollback. An older email-only client must reload before signing up.

### Browser and API contract

All requests below require the existing masked CSRF header. Registration and
resend retain their respective quotas. Confirm and verify share the verification
token and IP quotas.

1. `POST /auth/register` accepts `{email, password}`. For all valid requests,
   including verified and Google-only addresses, Core hashes the password and
   returns HTTP 200 with `{"emailVerificationRequired":true}` and a fresh opaque
   HttpOnly registration cookie. No session is created. Only a pending account
   with a new mail intent gets a separate bcrypt hash and a digest of the random
   browser proof. The user row, pending data and credential-free intent commit
   together. A failed commit returns a sanitized 503.
2. **Check your email**, the email-only form at `/register?resend=1` and the
   unverified sign-in prompt use
   `POST /auth/email/verification/resend` with `{email}`. Missing and expired
   links offer this form. A successful request shows the same feedback for
   every address. The first resend is available immediately. Each successful
   request starts a two-minute countdown for that address in the mounted form.
   HTTP 429 follows `Retry-After`. Other failures allow immediate retry.
   Returning to registration or submitting a fresh sign-in dismisses previous
   resend messages and keeps the address's countdown.
   Server quotas still apply across reloads, tabs and flows.
   Only the matching unexpired registration cookie can associate
   a new mail intent with the pending password. Resending never extends the
   30-minute deadline or changes an already queued or in-flight intent.
   For a matching resend, the original shortcut stays active until SMTP
   accepts the replacement and the worker commits its activation. Then only
   the resent link can use the shortcut. Earlier links still work for setting
   a fresh password.
   A new registration with a new intent replaces the pending proof and clears
   the previous token binding. No earlier link can adopt a later password.
3. Opening `/verify-email#token=…` removes the fragment without submitting it.
   **Confirm email** posts `{token}` to `/auth/email/confirm`. A valid link and
   its matching browser proof within 30 minutes of registration activate the
   pending password once and return `{"verified":true}`. Reloading the scrubbed
   URL requires reopening the original email.
4. For a valid link without matching unexpired proof, including another device
   or a pre-V15 registration, `{"verified":false}` leaves the link usable.
   **Set a different password** also opens this form directly. The existing
   `POST /auth/email/verify` requires `{token, newPassword}` with optional
   `name`. It always uses the newly submitted password. Both paths reject
   invalid, expired or reused links with `400 INVALID_AUTH_TOKEN`.

Under the user lock, successful verification clears any legacy name if omitted,
discards the pending record, consumes all recovery links and cancels outstanding
link mail. Google claims also discard pending credentials. Established accounts
keep their existing sign-in methods. Expired proofs stop working immediately.
Opportunistic token cleanup removes up to 100 expired records per batch.

Test the resent link in the original browser and in a separate browser.
Check the password fallback after an email-only resend, legacy pending accounts,
repeated submissions and Google claims. Verify no login before confirmation,
no password change on established accounts and manual sign-in after verification
and reset. With an authenticated tab open, reset in a second tab. The first
tab must lose access and the second must keep its success message and **Sign in**
link after sign-out propagates. On both recovery pages, signing in or out clears
unfinished forms and their in-memory links. An in-flight request can still show
success. If it fails or needs a new password after the account changes, reopen
the email link. A new fragment starts a fresh attempt and ignores late replies.

On failure, restore maintenance. Roll forward or use a previously tested
session-aware release with a matching sender and secure password-setting flow.
Never restore a verifier that activates stored credentials from a link alone.
Preserve consumed credentials, revocations and cleared passwords.

### Abandoned registration cleanup proposal

Defer cleanup to a separately reviewed operation. Start with a read-only count
of pending accounts older than a proposed 30-day retention period. Only consider
rows with no password, name, identity, sessions, live recovery link, or
user-owned data. Exclude legacy pending rows with stored credentials and
check all user foreign keys before approving any mutation. A future cleanup
should recheck those conditions under the user lock, take bounded batches of
at most 100 candidates with `SKIP LOCKED`, and record aggregate counts without
identifiers. Leave deletion and scheduling out of this rollout.

## Password recovery

Password recovery replaces an existing local credential. Core checks for a
verified email and a stored password hash under the user lock when issuing and
consuming reset tokens. A verified account with both a password and a Google
identity can still use either sign-in method.

Forgot-password returns the same HTTP 200 response for unknown, pending, and
passwordless accounts. Only verified accounts with a local password receive
reset mail intent. The sender activates a replacement only after positive SMTP
completion of message data and a successful database commit. Earlier unexpired
reset links remain usable until replacement commits or they are consumed.
An outstanding reset link for an ineligible account returns
`INVALID_AUTH_TOKEN` and leaves the account and its sessions intact.

A successful reset invalidates all outstanding reset links and revokes all
existing sessions, including Google sessions, and enqueues a token-free password-change notice in the same transaction. Users sign in again after reset.
Google-only users must recover access through Google. An older passwordless
account without a linked subject needs a valid verified Gmail address or a
valid Workspace hosted-domain claim for its first link. Access to the mailbox
alone cannot add an OfferTrack password.

## Auth mail delivery and rollout gate

The additive V14 outbox holds the user reference, purpose, address HMAC, deadline,
attempt, due time, lease and outcome. It holds no message body, address copy,
URL or bearer. Pending and claimed verification and reset requests coalesce per
user and purpose without extending the original deadline. Each password-change
event has its own durable notice, deadline and retry budget. Workers process
outstanding notices in enqueue order per user. Verification keeps multiple accepted links. Password recovery keeps one active reset link. User locks serialize activation, completion,
Google claims and credential changes. A password change cancels obsolete link
work and commits its notice independently of SMTP success.

The Core image with `OFFERTRACK_RUN_MODE=auth-mail` claims committed due rows
with skip-locked locking, reserves shared SMTP capacity, and releases every
transaction before mail delivery. A 120-second lease fences late attempts. The
process handles up to 20 items, stops initiating work after 60 seconds, and has
a 90-second deadline including startup. Delivery retries use bounded exponential
backoff (60, 120, 240 and 480 seconds) with at most five SMTP attempts and the
original deadline. Temporary SMTP AUTH failures, such as 454, and ambiguous
outcomes are retried; a definitive 5xx AUTH rejection is terminal. Terminal rows are cleaned in batches of 100 after seven days.
Verification and reset token TTLs remain 24 hours and one hour from activation.
Token cleanup remains independent.

Positive SMTP acceptance means the server accepted message data. The recipient
may still experience an unusable briefly delivered link during activation or
after acceptance followed by a crash or rollback. The previous reset link
remains valid until it expires, is consumed, or the replacement commits.
Request a fresh link if the received link fails. An expired lease can produce
a duplicate message with a different token. A committed completion is durable
and is excluded from further claims. Exactly-once delivery is impossible.

Terraform defines an independent Cloud Run job and
[Cloud Scheduler](https://docs.cloud.google.com/run/docs/execute/jobs-on-schedule)
trigger. First creation is paused with the invoker grant ordered after pause.
The deployment uses the same compatible immutable Core digest. Healthy,
eligible mail targets SMTP acceptance in approximately one minute after commit.
The wait for the next tick is up to 60 seconds, plus job startup (using a small
non-web Spring context) and SMTP time. Cold starts, Scheduler delays, backlog
and retries can extend that time. The job runs even when Core has no HTTP
traffic. Zero Scheduler/platform retries leave mail retries to the outbox.
Attempt IDs and leases fence overlapping executions. The invoker is
restricted to that job. The dedicated sender identity uses the existing runtime
DML role (all public-schema tables, with no DDL or ownership), numeric SMTP and
shared rate-limit HMAC secret pins, and the trusted Web URL. SMTP STARTTLS
and server identity verification are required. Keep the migration job separate.

During maintenance stop incompatible producers and consumers before changing
digests. Protected reads and writes require the Web revision that sends the original
UI account in X-Expected-User-Id on every attempt. Core rejects missing or
mismatched values before a controller can access account data or make changes, including when a fresh
CSRF token belongs to a different account. Preserve the authenticated
`GET /api/me` identity bootstrap without an expected-account header. Deploy matching Core and Web
revisions in the existing order and keep maintenance until both are ready.
Preserve queued work, hashes, consumed links and session revocations.
OFF, guarded runtime applies and pre-migration checks pause the scheduler and drain executions. ON
restores delivery only when the serving Core revision and worker UID/generation
match the recorded release, after dependency health and lease checks. First ON
under maintenance allows the deployment and migration to establish readiness.

### Controlled delivery before reopening

Separately approve the following checks after deployment, with maintenance
enabled, enough remaining lease time and no concurrent deployment or Terraform.
Use the real schedule without manual job execution or Web traffic.

1. Use the approved [private DB administration procedure](gcp-staging-infrastructure.md#database-roles-and-migrations)
   to confirm V15, release pins and aggregate backlog (pending, claimed,
   failures, oldest due age).
2. With separately approved DB and recipient authority, use one eligible
   synthetic unverified account at an operator-controlled address. If needed,
   seed one credential-free verification intent under its user lock using the
   existing `AuthMailOutbox.binding` contract, numeric key pin and initial PENDING
   state with normal deadline. Keep real accounts, existing work and budgets
   intact. Keep keys, identifiers and links private.
3. Observe Scheduler and the released worker for up to five minutes. Require
   an accepted/complete outcome, the expected message and committed token.
   Check its trusted Web fragment link privately and verify TLS and
   SPF/DKIM/DMARC with the authorized provider. Record aggregate timing and
   outcomes only.
4. Verify approved OFF drains mail before SQL shutdown and ON resumes the
   verified release with retained data. Inspect idle worker resource use and
   confirm OFF stops launches. Reopen only after acceptance, then perform
   browser link and account isolation checks.

On failure or missing approval, retain maintenance and use approved OFF if
needed. Follow [staging recovery](#staging-recovery) before repeating acceptance.
No destructive cleanup or backup restore is part of rollout.

Use only authorized test recipients for real-browser, Google, SMTP/TLS,
SPF/DKIM/DMARC, bounce and link-rewriting checks. Verify sanitized log sinks
including edge, Core, SQL, SMTP, AI, Web and retained CI artifacts for identifiers,
link fragments, credentials, bind values and vacancy contents. Review private
no-store responses, exact credentialed CORS, frame denial, referrer policy and
edge HSTS in real browsers. CSP changes require separate compatibility testing. Review account
deletion and database backup retention separately before destructive changes.

## Google ownership and password policy cutover

Deploy the matching session-aware Core and Web revisions together under
maintenance. Core applies the authority rule before creating or claiming a
user or linking a subject. Linked subjects continue to resolve to their stored
users even if Google changes or omits email. Before rollout, run this read-only
aggregate query with the authorized database role, using the existing secure
connection procedure.

```sql
SELECT count(*)
FROM users u
WHERE u.email_verified_at IS NOT NULL
  AND u.password_hash IS NULL
  AND NOT EXISTS (
    SELECT 1 FROM user_identities i
    WHERE i.user_id = u.id AND i.provider = 'google'
  );
```

Record only the count. These legacy accounts may be locked out if Google is
not authoritative for their email. Escalate a nonzero count to the account
owner for resolution before rollout, with no automatic backfill or email-only
password enrollment. Keep identifiers and credentials out of operator reports.

Verify the real Google callback with disposable Gmail, Workspace, and
third-party Google accounts. Confirm first linking succeeds for verified Gmail
and Workspace, including pending claims, and a third-party address without
Google authority fails with neutral sign-in guidance and no session cookies.
Verify linked-subject sign-in after an email change, separation of aliases,
and retention of existing verified passwords. Confirm rejected callbacks
clear the OAuth request cookie. Local synthetic OIDC tests do not establish
live provider acceptance.

Password login retains the existing bcrypt format and accepts legacy passwords
within its 72-byte limit. Registration, verification and reset require 8–64
Unicode code points, at most 72 UTF-8 bytes, at least one Unicode letter and
one decimal digit. Spaces and special characters are preserved. Both upper
limits report “Password is too long” without truncation. Uniqueness is guidance.
Browser password inputs strip carriage returns and line feeds, so Core rejects
them. Core checks the whole candidate, case-insensitively, against a small
local blocklist of common letter and digit combinations, keyboard sequences
and predictable OfferTrack passwords. Only new passwords are checked.
The list is independently curated from commonplace patterns, including
well-known compromised examples published by the
[UK NCSC](https://www.ncsc.gov.uk/news/most-hacked-passwords-revealed-as-uk-cyber-survey-exposes-gaps-in-online-security),
length-valid examples reported in [published password guessability research](https://www.usenix.org/conference/usenixsecurity15/technical-sessions/presentation/ur),
and original OfferTrack-specific examples. Individual commonplace strings and
published factual examples are freely reusable. The original selection is
OfferTrack source code. No third-party compilation or breach corpus is imported.
The list is intentionally limited and cannot establish that a password has
never appeared in a breach. No network lookups occur.

Check all three password forms, including Unicode, spaces, and a rejected
predictable password followed by successful submission of the same link.
Existing passwords need no migration or forced reset. On failure, restore
maintenance and roll forward or use a previously verified session-aware
Core/Web pair with compatible ownership, recovery and verification contracts.
Preserve Google identities, cleared credentials, revoked sessions and
consumed tokens during rollback.

## Staging recovery

For an interrupted routine deployment follow [deployment window recovery](gcp-staging-infrastructure.md#recover-a-deployment-window).
Only a fully successful redeployment reopens its own gates. For a manually
controlled cutover, retain the window through the acceptance steps above.

On failed rollout or acceptance, keep or restore maintenance. Preserve additive
tables, consumed refresh tokens, session revocations, and cleared passwords.
Correct the failure, create new immutable images, rerun the ordered workflow,
and verify again before reopening.

After an incompatible or partial Terraform change, preserve paused mail and
the missing release marker. Resolve a retained infra lock or stuck route using
the [operator recovery procedure](gcp-staging-infrastructure.md#local-lock-and-stuck-routing-recovery).
Only the mail-aware deployment may promote a new candidate and establish
fresh release evidence.

Preserve the V14 outbox, due times, leases, budgets and prior accepted token
state. Keep the schedule paused during incompatible rollback. A successful
mail-aware release establishes a new marker only after the ordered deployment
gates. Do not reinstall an old seed image or rewrite lifecycle metadata to
make the sender eligible. Rollback must use a previously verified compatible
session-aware Core/Web and matching sender, or roll forward.

The first staging cutover may require roll-forward recovery and mandatory
reauthentication. Never move traffic to a stateless Core that ignores session
revocation. A later rollback may use only a previously verified, compatible
session-aware revision. This staging exception does not apply to production:
production needs a distinct, previously verified session-aware Core rollback
target and a tested rollback procedure before promotion.

