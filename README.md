# OfferTrack

OfferTrack is a job application tracker for managing applications, interview stages, follow-ups and job-search progress

## Stack

- **Web:** Next.js, React, TypeScript, Tailwind CSS, TanStack Query, Zod
- **Core API:** Java 25, Spring Boot 4.0, Spring Security 7, jOOQ, Flyway
- **AI service:** Python 3.11, FastAPI, Pydantic, OpenAI API
- **Data:** PostgreSQL
- **Local infrastructure:** Docker Compose, Mailpit, MinIO

## Repository structure

```text
apps/
  web/          Next.js frontend
  core-api/     Spring Boot API
  ai-service/   FastAPI AI service

scripts/        Development, testing, E2E, and container tooling
infra/          Infrastructure configuration
docs/           Production, security, deployment, and architecture documentation
```

## Prerequisites

- Docker with Docker Compose
- Node.js 24
- pnpm 12.29.0
- Java 25
- Python 3.11
- Git Bash when running repository scripts on Windows

Maven is provided through the repository Maven Wrapper.

## Local development

If no local environment file exists, create it:

```bash
cp .env.example .env
```

Install JavaScript dependencies:

```bash
pnpm install --frozen-lockfile
```

Start local infrastructure:

```bash
pnpm run dev:infra
```

Prepare the database and generate jOOQ sources:

```bash
./scripts/backend-codegen.sh
```

Start the Core API:

```bash
pnpm run dev:api
```

Start the Web application in another terminal:

```bash
pnpm run dev:web
```

For delivery to local Mailpit, both `pnpm run dev` and `pnpm run dev:api`
start the packaged auth-mail worker alongside Core using the same local
database and mail environment. The loop invokes the bounded one-shot process
independently of HTTP traffic, and terminates with Core's development shell.

Local services:

- Web: http://localhost:3000
- Core API: http://localhost:8080
- AI service: http://localhost:8000
- Mailpit: http://localhost:8025
- MinIO console: http://localhost:9001

The defaults in `.env.example` are intended for local development. Real Google OAuth requires `GOOGLE_CLIENT_ID` and `GOOGLE_CLIENT_SECRET`; AI extraction requires `OPENAI_API_KEY`.

## Commands

| Command                    | Purpose                                              |
| -------------------------- | ---------------------------------------------------- |
| `pnpm run dev:infra`       | Start local infrastructure                           |
| `pnpm run dev:api`         | Start the Core API                                   |
| `pnpm run dev:web`         | Start the Web application                            |
| `pnpm run format`          | Format project code                                  |
| `pnpm run lint`            | Run linting, type checks, and backend compile checks |
| `pnpm run test`            | Run the main project test suites                     |
| `pnpm run test:web`        | Run frontend checks and unit tests                   |
| `pnpm run test:api`        | Run Core API tests                                   |
| `pnpm run test:ai-service` | Run AI service checks and tests                      |
| `pnpm run e2e`             | Run the isolated Playwright E2E suite                |
| `pnpm run db:up`           | Start local Docker Compose services                  |
| `pnpm run db:down`         | Stop local Docker Compose services                   |
| `pnpm run db:reset`        | Recreate local Docker Compose volumes and services   |

Run backend code generation after changing Flyway migrations:

```bash
./scripts/backend-codegen.sh
```

Maven also regenerates jOOQ during compilation and tests. Use the same migrated
database for both steps: an unmigrated database can overwrite generated classes
and cause missing-table-class compilation errors. When overriding `DATABASE_URL`,
also supply `DB_USER` and `DB_PASSWORD` consistently for codegen and Maven.

## Testing

Use the [validation guide](docs/validation.md) to choose checks by change area,
prepare isolated local infrastructure, and understand hook and CI coverage.

Run the main local validation:

```bash
pnpm run test
```

For browser E2E tests, install Chromium once:

```bash
pnpm --dir apps/web exec playwright install chromium
pnpm run e2e
```

The E2E runner uses `.env.e2e.example` and isolated Docker Compose services.
