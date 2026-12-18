#!/usr/bin/env bash

set -euo pipefail

REPO_ROOT="$(git rev-parse --show-toplevel)"
. "$REPO_ROOT/scripts/lib/maven-wrapper.sh"
MAVEN_WRAPPER="$(resolve_maven_wrapper "$REPO_ROOT")"

if [[ -f "$REPO_ROOT/.env" ]]; then
  set -a
  source "$REPO_ROOT/.env"
  set +a
fi

cd "$REPO_ROOT/apps/core-api"
"$MAVEN_WRAPPER" -DskipTests package

JAR="$REPO_ROOT/apps/core-api/target/core-api-0.0.1-SNAPSHOT.jar"
API_PID=""
MAIL_PID=""
cleanup() {
  for pid in "$MAIL_PID" "$API_PID"; do
    if [[ -n "$pid" ]]; then
      kill "$pid" 2>/dev/null || true
      wait "$pid" 2>/dev/null || true
    fi
  done
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

OFFERTRACK_RUN_MODE=server java -jar "$JAR" &
API_PID=$!
bash "$REPO_ROOT/scripts/auth-mail-loop.sh" "$JAR" &
MAIL_PID=$!

wait -n "$API_PID" "$MAIL_PID"
