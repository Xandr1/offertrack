# OfferTrack Web

The Next.js frontend is part of the pnpm workspace. Use the Node and pnpm versions in the [root README](../../README.md#prerequisites) and [root package manifest](../../package.json).

From the repository root, install dependencies and start the local services using the [local development instructions](../../README.md#local-development). After Core is ready, run `pnpm run dev:web` and open <http://localhost:3000>.

## Validation

From the repository root:

```bash
pnpm run test:web
APP_ENV=test NEXT_PUBLIC_API_URL=http://127.0.0.1:18080 pnpm --dir apps/web run build
```

The first command runs ESLint, TypeScript and Jest without a backend. The second matches the CI test-mode build. For browser integration, use the isolated `pnpm run e2e` workflow from root. See the [validation guide](../../docs/validation.md) for prerequisites, targeted checks, auth/mail scenarios and database safety.

Web's public API URL is a build-time input. Staging uses the repository's [immutable image deployment workflow](../../docs/gcp-staging-infrastructure.md#deployment-workflow-and-rollback); the [auth rollout](../../docs/auth-security-rollout.md) governs coordinated Web/Core changes.
