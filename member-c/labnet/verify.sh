#!/usr/bin/env bash
# Measures the running lab and proves that it is isolated. Takes about three minutes.
# Run it before the first attack of a session. It expects the default delay and loss; the
# rates are read from the routers.
# The output is also saved in evidence/raw/labnet/. Exit code 1 if anything fails.
# Owner: Member C
set -euo pipefail
cd "$(dirname "$0")"
export MSYS_NO_PATHCONV=1

mkdir -p ../evidence/raw/labnet
log=../evidence/raw/labnet/verify_$(date -u +%Y%m%dT%H%M%SZ).txt
exec > >(tee "$log") 2>&1

failures=0
unverified=0
check() { # check "text" command...: PASS if the command succeeds
    local text=$1
    shift
    if "$@" >/dev/null 2>&1; then echo "PASS $text"; else fail "$text"; fi
}
fail() {
    echo "FAIL $*"
    failures=$((failures + 1))
}
in_container() { docker compose exec -T "$@"; }
probe() { # probe service arguments...
    local service=$1
    shift
    in_container "$service" python labnet/net/probe.py "$@" || failures=$((failures + 1))
}

echo "== Environment, $(date -u +%FT%TZ)"
docker version --format 'Docker {{.Server.Version}}, kernel {{.Server.KernelVersion}}'
docker info --format '{{.OperatingSystem}}, {{.NCPU}} CPUs, {{.MemTotal}} bytes of memory'

echo
echo "== CPUs (docker cpuset, and what the container really may use)"
cpus_of() { # one CPU number per line, from a list such as 0-1,3
    docker exec "$1" cat /sys/fs/cgroup/cpuset.cpus.effective | tr , '\n' |
        awk -F- '{ for (i = $1; i <= ($2 == "" ? $1 : $2); i++) print i }'
}
server_id=$(docker compose ps -q server)
others=""
for id in $(docker compose ps -q); do
    name=$(docker inspect "$id" --format '{{.Name}}')
    printf '%-28s cpuset %-6s effective %-6s nproc %s\n' "${name#/}" \
        "$(docker inspect "$id" --format '{{.HostConfig.CpusetCpus}}')" \
        "$(cpus_of "$id" | paste -sd, -)" "$(docker exec "$id" nproc)"
    [ "$id" = "$server_id" ] || others+=$(cpus_of "$id")$'\n'
done
shared=$(comm -12 <(cpus_of "$server_id" | sort -u) <(sort -u <<<"$others" | grep .))
check "no other container uses the server's CPUs" test -z "$shared"

echo
echo "== Server settings"
for setting in net.core.somaxconn net.ipv4.tcp_max_syn_backlog net.ipv4.tcp_syncookies; do
    wanted=$(docker inspect "$(docker compose ps -q server)" \
        --format "{{index .HostConfig.Sysctls \"$setting\"}}")
    actual=$(in_container server sysctl -n "$setting")
    check "$setting = $actual (wanted $wanted)" test "$actual" = "$wanted"
done
volume=$(docker inspect "$(docker compose ps -q server)" \
    --format '{{range .Mounts}}{{if eq .Destination "/data"}}{{.Type}} {{.Name}}{{end}}{{end}}')
check "/data is on: $volume" test "$volume" = "volume exam-lab_exam-data"
check "the database is there" in_container server test -s /data/exam.db

echo
echo "== Links, as configured on the routers"
for router in nat-router hostel-router mobile-router; do
    in_container "$router" tc qdisc show | grep netem | sed "s/^/$router: /; s/ seed .*//"
done

echo
echo "== Addresses that the server sees"
holders=()
for number in 1 2; do
    in_container --index "$number" lab-client python labnet/net/probe.py hold 6 &
    holders+=($!)
done
for service in hostel-client mobile-client; do
    in_container "$service" python labnet/net/probe.py hold 6 &
    holders+=($!)
done
sleep 4
seen=$(in_container server ss -Htn state established 'sport = :9000' |
    awk '{ sub(/:[0-9]+$/, "", $4); print $4 }' | sort | uniq -c)
wait "${holders[@]}" || fail "a client could not connect"
echo "$seen"
check "both lab clients share 172.30.1.2" grep -Eq '^ *2 172\.30\.1\.2$' <<<"$seen"
check "the hostel client has its own address" grep -q ' 172\.30\.20\.' <<<"$seen"
check "the mobile client has its own address" grep -q ' 172\.30\.30\.' <<<"$seen"

echo
echo "== Round trip time and loss (one-way values count twice)"
rtt() { # at the same time, because the groups have separate links
    in_container "$1" python labnet/net/probe.py rtt "${@:2}" | sed "s/^\(....\)/\1 $1:/"
}
rtt lab-client 1000 0.02 4 0 &
jobs=($!)
rtt hostel-client 4000 0.01 30 0.2 &
jobs+=($!)
rtt mobile-client 800 0.05 120 3.96 &
jobs+=($!)
for job in "${jobs[@]}"; do wait "$job" || failures=$((failures + 1)); done

echo
echo "== Speed with iperf3"
in_container server iperf3 -s -D
trap 'in_container server pkill iperf3' EXIT
for group in "nat-router lab-client" "hostel-router hostel-client" "mobile-router mobile-client"; do
    router=${group% *}
    # The rate as tc reports it, for example 2Mbit or 200Mbit, in Mbit/s.
    rate=$(in_container "$router" tc qdisc show dev eth0 |
        awk '{ for (i = 1; i < NF; i++) if ($i == "rate") print $(i + 1) }' |
        awk '/Gbit/ { print $0 * 1000; next } /Mbit/ { print $0 + 0; next } /Kbit/ { print $0 / 1000 }')
    echo "-- ${group#* } $rate Mbit/s"
    probe "${group#* }" speed "$rate"
done

echo
echo "== Isolation"
for network in campus lab hostel mobile; do
    check "network $network is internal" test \
        "$(docker network inspect "exam-lab_$network" --format '{{.Internal}}')" = true
done
published=$(docker compose ps -q | xargs docker inspect --format '{{.HostConfig.PortBindings}}' |
    grep -v '^map\[\]$' || true)
check "no container publishes a port" test -z "$published"

echo "-- control: the same probe in an ordinary container must reach the internet"
control=$(docker run --rm -v "$(cd .. && { pwd -W 2>/dev/null || pwd; }):/app:ro" exam-server \
    python labnet/net/probe.py internet | sed 's/^PASS/     blocked:/; s/^FAIL/     open:/' || true)
echo "$control"
if grep -q 'open: 1.1.1.1:443' <<<"$control"; then
    echo "PASS the control has internet, so a failure in the lab means isolation"
else
    echo "NOT VERIFIED: this machine has no internet, so the next checks prove nothing"
    unverified=$((unverified + 1))
fi

echo "-- attacker"
check "the attacker reaches the exam server" in_container attacker \
    python labnet/net/probe.py hold 0
echo "     routes: $(in_container attacker ip route)"
check "it has no default route" test -z "$(in_container attacker ip route show default)"
if in_container attacker ip route add default via 172.30.1.2 2>/dev/null; then
    fail "the attacker can change its routes"
else
    echo "PASS it may not add a route"
fi
probe attacker internet

echo "-- attacker, after we force a default route through each possible exit"
for exit in 172.30.1.1 172.30.1.2 172.30.1.10; do
    echo "   via $exit"
    docker compose exec -T --privileged attacker ip route replace default via "$exit"
    probe attacker internet
done
docker compose exec -T --privileged attacker ip route del default

echo "-- all other containers"
for service in server nat-router hostel-router mobile-router lab-client hostel-client mobile-client; do
    if out=$(in_container "$service" python labnet/net/probe.py internet); then
        echo "PASS $service reaches nothing outside"
    else
        echo "$out"
        fail "$service reaches something outside"
    fi
done

echo
echo "== Result: $failures failed, $unverified not verified. Saved as ${log#../}"
[ "$failures" -eq 0 ] && [ "$unverified" -eq 0 ]
