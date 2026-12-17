#!/usr/bin/env bash
# Builds the image and starts the lab. Settings are environment variables, see README.md:
#   TCP_SYNCOOKIES=0 SERVER=server_threaded bash labnet/up.sh
#   bash labnet/up.sh --e8      one student on a true 2 Mbit/s mobile link
# Owner: Member C
set -euo pipefail
cd "$(dirname "$0")"
export MSYS_NO_PATHCONV=1 # Git Bash would change /app into a Windows path

case "${1:-}" in
"") ;;
--e8)
    # E8 measures one paper download on a mobile link, so nothing may share that link.
    export MOBILE_CLIENTS=1 MOBILE_STUDENTS=1
    ;;
*)
    echo "usage: up.sh [--e8]" >&2
    exit 2
    ;;
esac

# Each group shares one link. Its rate is the rate of one student times the students of
# the group. Without a number of students, each client container counts as one.
group_rate() { # group_rate PREFIX default_clients default_student_mbit
    local clients students student_rate
    clients=$(printenv "${1}_CLIENTS" || echo "$2")
    students=$(printenv "${1}_STUDENTS" || echo "$clients")
    student_rate=$(printenv "${1}_STUDENT_RATE" || echo "$3")
    # kbit, because the product may not be a whole number of Mbit/s.
    awk -v r="$student_rate" -v n="$students" 'BEGIN { printf "%dkbit", r * n * 1000 }'
}
{
    echo "# Written by up.sh at $(date -u +%FT%TZ). Read by docker compose; do not edit."
    echo "LAB_RATE=${LAB_RATE:-$(group_rate LAB 2 100)}"
    echo "HOSTEL_RATE=${HOSTEL_RATE:-$(group_rate HOSTEL 1 10)}"
    echo "MOBILE_RATE=${MOBILE_RATE:-$(group_rate MOBILE 1 2)}"
    # The rest only so that .env records every setting of this run.
    for name in LAB_CLIENTS HOSTEL_CLIENTS MOBILE_CLIENTS SERVER SERVER_ARGS SERVER_CPUS \
        LAB_CPUS SOMAXCONN TCP_MAX_SYN_BACKLOG TCP_SYNCOOKIES LAB_DELAY LAB_LOSS LAB_LIMIT \
        HOSTEL_DELAY HOSTEL_LOSS HOSTEL_LIMIT MOBILE_DELAY MOBILE_LOSS MOBILE_LIMIT; do
        if [ -n "${!name+set}" ]; then printf '%s=%q\n' "$name" "${!name}"; fi
    done
} >.env
grep -v '^#' .env

docker build -q -t exam-server .. >/dev/null

# Test data for invented students; git ignores it. Only this step may write to the
# project folder.
repo=$(cd .. && { pwd -W 2>/dev/null || pwd; })
generate() {
    docker run --rm --network none -v "$repo:/app" exam-server python "$@"
}
[ -f ../data/credentials.db.json ] || generate scripts/gen_credentials.py
[ -f ../data/paper_small.json ] || generate scripts/gen_paper.py

mkdir -p ../evidence # mounted as /evidence
docker compose up -d --wait --remove-orphans
docker compose ps --format 'table {{.Name}}\t{{.Status}}'
