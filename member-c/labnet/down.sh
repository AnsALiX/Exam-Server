#!/usr/bin/env bash
# Stops the lab. The answers stay in the volume exam-lab_exam-data.
#   ./labnet/down.sh --delete-answers    also deletes them, for a fresh run
# Owner: Member C
set -euo pipefail
cd "$(dirname "$0")"

case "${1:-}" in
"") docker compose down --remove-orphans ;;
--delete-answers) docker compose down --remove-orphans --volumes ;;
*)
    echo "usage: down.sh [--delete-answers]" >&2
    exit 2
    ;;
esac
