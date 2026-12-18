# Staging auth-security rollout

This runbook applies only to `offertrack-staging` in `europe-central2`.
The cutover requires a maintenance window and reauthentication. Follow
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
- Register `https://api.staging.<domain>/login/oauth2/code/google` on the Google
  OAuth client and the Web origin where required. Keep the old callback only
  until cutover verification completes.
- Verify pinned secrets, database roles, and the narrow Google-callback log
  exclusion for every relevant Cloud Run/LB log destination. Keep ordinary
  request logs and useful PostgreSQL error diagnostics.

## Maintenance-window sequence

1. Notify staging users and apply `auth_maintenance_enabled=true` before
   switching browser traffic. Confirm application/auth routes return 503,
   including with a forged candidate selector; exact deployment probes remain
   available. Restrict old/default Web/Core entry points as configured.
2. Apply the final Terraform runtime settings: same-site public URLs, exact Web
   CORS origin, explicit Google callback, host-only Lax cookies, 15-minute access
   JWTs, seven-day inactivity, thirty-day absolute expiry, and ten sessions.
   Check the effective Cloud SQL logging settings without printing credentials.
3. Enable/run the manual **Deploy staging** workflow for the CI-approved commit
   while staging is ON. Serialize privileged Terraform and manual migration work
   with lifecycle/deployment operations; never start a migration outside their
   shared operation lock while an OFF operation could run.
   Preserve its order: verify/promote AI; execute the additive Flyway migration
   job; verify/promote the session-aware Core candidate; build Web with the final
   Core URL; verify/promote the Web candidate. A failed phase stops the sequence.
4. For Core, verify candidate readiness and authenticated dependency health
   using its pinned health key, plus the workflow's runtime URL/session checks.
   For Web, verify the candidate `/login` probe. The public
   `X-OfferTrack-Route: candidate` header only selects these probe routes; it
   grants no authentication or maintenance exemption for application routes.
5. Confirm serving revisions, immutable digests, migration success, and matching
   Web/Core configuration. Web's public API URL is compiled into its image;
   changing runtime environment alone is insufficient. Run staging smoke while
   maintenance remains active.
6. Review and apply the Terraform plan setting
   `auth_maintenance_enabled=false`. Confirm normal routes reopen, then
   immediately perform the browser acceptance checks below. Re-enable
   maintenance if a release gate fails.
7. Publish the new staging Web URL, require users to sign in again, reissue any
   old query-format recovery links, and remove the old Google callback after
   successful verification. Old-host cookies cannot be cleared from the new
   hostname; they do not provide compatibility.

## Real-browser acceptance

Use authorized disposable staging accounts. Run the opt-in deployed-service
suite (it starts no servers):

```bash
E2E_BASE_URL="https://staging.${STAGING_BASE_DOMAIN}" \
E2E_API_URL="https://api.staging.${STAGING_BASE_DOMAIN}" \
  pnpm --dir apps/web exec playwright test \
  --config playwright.auth-staging.config.ts
```

Supply `E2E_STAGING_EMAIL` and `E2E_STAGING_PASSWORD` through the local process
environment; never commit or print them. Keep traces, HAR, storage-state uploads,
videos, and credential-bearing screenshots disabled.

Verify Chromium, Firefox, and WebKit with third-party cookies blocked: password
login, reload with access removed and refresh retained, multi-tab refresh/logout,
logout-all, and failed refresh returning to login. Inspect cookies on a Core URL
under `/auth` to include the narrow refresh cookie. Manually verify the real
Google redirect/callback and account claim, including removal of the old
unverified password. Verify fragment-only recovery links.

Each staged browser project submits five policy-rejected passwords to each
verification and reset form. Request validation precedes both token and IP
quotas, so these submissions consume zero of the ten token and twenty IP
attempts per policy per hour. The five policy-valid
submissions per form run only against the isolated local stack, where each
matrix consumes five of the default ten token attempts and five of the twenty
IP attempts per hour. The same-tab and Mailpit scenarios also remain local,
adding one admitted verification attempt each using their own links.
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
Treat this shared-account quota issue as a separate acceptance constraint when
planning authorized staging runs.

Run `E2E_RATE_LIMIT_PROBE=true` separately when consuming that source IP's login
window is acceptable; forged forwarding headers must not select a different
rate-limit IP. Inspect sanitized auth outcomes, request correlation, and actual
PostgreSQL negative-path diagnostics for prohibited values. Static tests cannot
prove deployed forwarding, TLS, Google configuration, or browser cookie policy.
Record live results separately from local and CI evidence.

## Email-first registration cutover

Deploy Core and Web together under maintenance. Keep both versions of the
registration and verification endpoints behind maintenance until the matching
Web and session-aware Core revisions are serving. Verify the matched revisions
before reopening traffic. Clients with an old registration form can still
submit an email, and Core discards their password and name. An old verification
client that posts only a token gets HTTP 400 and leaves the link usable. Direct
users to reload the current Web and reopen the original email link. An expired
link can be replaced via **Resend verification link** on the registration page.

Existing pending rows enter the same completion flow. Each unexpired fragment
link remains usable until the first successful completion or a Google claim.
Completion replaces any pending password and name with the submitted values,
clears the name if omitted, and invalidates outstanding verification and reset
links. Google claims discard pending credentials and use Google's display name
when supplied. Established accounts retain their sign-in methods.

Registration returns the same HTTP 200 response for new, pending, verified,
and Google-linked addresses. Registration and resend send mail synchronously
for eligible pending users. SMTP timings and failures can still differ by
account state. On a verification delivery failure, Core returns a sanitized
503 and rolls back the new token and any newly inserted user. Earlier links
remain usable.

During acceptance, confirm that opening or reloading a verification link sends
no verification request, a valid submission sets the initial password, and a
separate sign-in succeeds. Include a pre-cutover pending row in the test. Check
that a verified account continues to sign in and receives no registration
email when its address is submitted again.

If acceptance fails, re-enable maintenance. Roll forward with a matched Core
and Web pair or use a previously tested session-aware pair that preserves the
email-first contract and rejects activation with legacy pending credentials.
The pre-cutover token-only verification endpoint is incompatible with this
contract. Preserve consumed credentials, revocations, and cleared passwords.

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
reset mail. Eligible mail delivery is synchronous, so response times can
differ. An outstanding reset link for an ineligible account returns
`INVALID_AUTH_TOKEN` and leaves the account and its sessions intact.

A successful reset invalidates all outstanding reset links and revokes all
existing sessions, including Google sessions. Users sign in again after reset.
Google-only users must recover access through Google. An older passwordless
account without a linked subject needs a valid verified Gmail address or a
valid Workspace hosted-domain claim for its first link. Access to the mailbox
alone cannot add an OfferTrack password.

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
within its 72-byte limit. New passwords in email verification and password
reset require 15–64 Unicode code points and at most 72 UTF-8 bytes. Embedded
carriage returns and line feeds are rejected because browser password inputs
strip them. Core checks the whole candidate, case-insensitively, against a
small local blocklist.
The list is independently curated from commonplace strings and predictable
patterns, including well-known compromised examples published by the
[UK NCSC](https://www.ncsc.gov.uk/news/most-hacked-passwords-revealed-as-uk-cyber-survey-exposes-gaps-in-online-security),
length-valid examples reported in [published password guessability research](https://www.usenix.org/conference/usenixsecurity15/technical-sessions/presentation/ur),
and original OfferTrack-specific examples. Individual commonplace strings and
published factual examples are freely reusable. The original selection is
OfferTrack source code. No third-party compilation or breach corpus is imported.
The list is intentionally limited and cannot establish that a password has
never appeared in a breach. No network lookups occur.

Check both current password forms, including Unicode, spaces, and a rejected
predictable password followed by successful submission of the same link.
Existing passwords need no migration or forced reset. On failure, restore
maintenance and roll forward or use a previously verified session-aware
Core/Web pair with compatible ownership, recovery and email-first contracts.
Preserve Google identities, cleared credentials, revoked sessions and
consumed tokens during rollback.

## Staging recovery

On failed rollout or acceptance, keep or restore maintenance. Preserve additive
tables, consumed refresh tokens, session revocations, and cleared passwords.
Correct the failure, create new immutable images, rerun the ordered workflow,
and verify again before reopening.

The first staging cutover may require roll-forward recovery and mandatory
reauthentication. Never move traffic to a stateless Core that ignores session
revocation. A later rollback may use only a previously verified, compatible
session-aware revision. This staging exception does not apply to production:
production needs a distinct, previously verified session-aware Core rollback
target and a tested rollback procedure before promotion.

