#!/usr/bin/env bash
set -euo pipefail

jar="${1:?Core jar required}"
worker_pid=""
cleanup() {
  if [[ -n "$worker_pid" ]]; then
    kill "$worker_pid" 2>/dev/null || true
    wait "$worker_pid" 2>/dev/null || true
  fi
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM
while true; do
  OFFERTRACK_RUN_MODE=auth-mail java -jar "$jar" &
  worker_pid=$!
  wait "$worker_pid"
  worker_pid=""
  sleep 1
done
