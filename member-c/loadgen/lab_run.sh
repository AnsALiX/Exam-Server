#!/usr/bin/env bash
# One load test through labnet/. Starts the lab for this run, one load generator in every
# client container, then the zero-loss check and the summary. Results go to
# evidence/raw/loadgen/RUN/. Extra arguments are settings for every load generator:
#   STUDENTS=50 TIME_SCALE=60 bash loadgen/lab_run.sh --set arrival.spread_s=10
# Owner: Member C
#
# The exam lasts DURATION_S exam seconds, so DURATION_S / TIME_SCALE real seconds. The
# students are split over the groups as in the brief (50, 30 and 20%), and labnet/up.sh gets
# the group sizes, so each link has the rate of its students together. Within a group, the
# students are split over its containers, which run on the client CPUs (labnet/README.md).
set -euo pipefail
cd "$(dirname "$0")/.."
export MSYS_NO_PATHCONV=1

STUDENTS=${STUDENTS:-50}
DURATION_S=${DURATION_S:-3600}
TIME_SCALE=${TIME_SCALE:-60}
LEAD_S=${LEAD_S:-20} # from now to the exam start: the lab restarts the server meanwhile
CONFIG=${CONFIG:-loadgen/config.example.yaml}
LAB_SHARE=${LAB_SHARE:-50}
HOSTEL_SHARE=${HOSTEL_SHARE:-30}

lab=$((STUDENTS * LAB_SHARE / 100))
hostel=$((STUDENTS * HOSTEL_SHARE / 100))
mobile=$((STUDENTS - lab - hostel))
run=$(date -u +%Y%m%dT%H%M%SZ)
out=evidence/raw/loadgen/$run
mkdir -p "$out"

# The clock of the Docker machine, which all containers share; Windows' may differ.
now_ms=$(docker run --rm --network none exam-server date +%s%3N)
start_ms=$((now_ms + LEAD_S * 1000))
end_ms=$((start_ms + DURATION_S * 1000 / TIME_SCALE))

export LAB_STUDENTS=$lab HOSTEL_STUDENTS=$hostel MOBILE_STUDENTS=$mobile
# A database and a metrics file for each run, so that runs never mix.
export SERVER_ARGS="--exam.exam-start $start_ms --exam.exam-end $end_ms \
--store.path /data/$run.db --metrics.path /evidence/raw/loadgen/$run/server.metrics.jsonl ${SERVER_ARGS:-}"
bash labnet/up.sh
cp labnet/.env "$out/lab.env"

compose() { (cd labnet && docker compose "$@"); }
echo "run $run: $lab lab, $hostel hostel, $mobile mobile students; exam from $start_ms to $end_ms"

# Seconds with three decimals: the milliseconds need their leading zeros.
start_at=$(printf '%d.%03d' $((start_ms / 1000)) $((start_ms % 1000)))
pids=()
first=1
for group in lab hostel mobile; do
    count=${group}
    count=${!count}
    containers=$(compose ps -q "$group-client" | wc -l)
    for index in $(seq 1 "$containers"); do
        # The first containers take one more student if they do not divide evenly.
        n=$((count / containers + (index <= count % containers)))
        [ "$n" -gt 0 ] || continue
        last=$((first + n - 1))
        compose exec -T --index "$index" "$group-client" python -m loadgen --config "$CONFIG" \
            --name "$group-$index" --group "$group" --students "$first-$last" \
            --start-at "$start_at" --out "/evidence/raw/loadgen/$run" \
            --set "time_scale=$TIME_SCALE" "$@" &
        pids+=($!)
        first=$((last + 1))
    done
done
failed=0
for pid in "${pids[@]}"; do wait "$pid" || failed=$((failed + 1)); done

compose logs --no-log-prefix server >"$out/server.log"
status=0
compose exec -T server python -m loadgen.check --db "/data/$run.db" "/evidence/raw/loadgen/$run" || status=1
compose exec -T server python -m loadgen.report "/evidence/raw/loadgen/$run"
if [ "$failed" -gt 0 ]; then
    echo "$failed load generator process(es) failed" >&2
    status=1
fi
echo "results: $out"
exit "$status"
