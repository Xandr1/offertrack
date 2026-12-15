#!/usr/bin/env bash

set -euo pipefail

REPO_ROOT="$(git rev-parse --show-toplevel)"
cd "$REPO_ROOT"
. "$REPO_ROOT/scripts/lib/maven-wrapper.sh"
MAVEN_WRAPPER="$(resolve_maven_wrapper "$REPO_ROOT")"

echo "Starting local infrastructure..."
docker compose up -d

echo "Running backend tests..."
(
  cd apps/core-api
  "$MAVEN_WRAPPER" test
)

echo "Running frontend lint..."
pnpm --filter web run lint

echo "Running frontend typecheck..."
pnpm --filter web run typecheck

echo "Running frontend unit tests..."
pnpm --filter web run test

echo "Running AI service lint and tests..."
bash scripts/test-ai-service.sh

echo "All tests/checks passed."
