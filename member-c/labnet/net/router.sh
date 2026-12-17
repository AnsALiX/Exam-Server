#!/usr/bin/env bash
# Runs in the three routers: forwards packets and makes the link slow, distant and lossy.
# Owner: Member C
#
# Design
# ------
# INSIDE and OUTSIDE are the router's addresses on the side of the clients and of the
# campus. tc shapes what leaves an interface, so each direction has its own queue:
# OUTSIDE carries the upload, INSIDE the download. RATE, DELAY and LOSS apply to each
# direction. A round trip therefore has twice the delay, and almost twice the loss.
#
# Why on the router and not on the clients: netem on the sending machine disturbs its TCP,
# which then sees the queue as its own. A router in between behaves like a real link, and
# all clients of the group share it.
#
# Why netem does the rate too, without a tbf behind it: with jitter, netem alone lets packets
# overtake each other, and TCP mistakes that for loss. With a rate in the same netem, it
# keeps them in order, as a mobile network does.
set -euo pipefail
source "$(dirname "$0")/offload.sh"

interface_of() {
    ip -o -4 addr show | awk -v ip="$1" '{ split($4, a, "/"); if (a[1] == ip) print $2 }'
}

inside=$(interface_of "$INSIDE")
outside=$(interface_of "$OUTSIDE")
offload_off

for interface in "$inside" "$outside"; do
    # LIMIT is the queue in packets, including those that are only being delayed.
    # DELAY without quotes, because it may hold the jitter as a second value.
    # shellcheck disable=SC2086
    tc qdisc replace dev "$interface" root netem \
        rate "$RATE" delay $DELAY loss "$LOSS" limit "$LIMIT"
done

if [ "${NAT:-no}" = yes ]; then
    # All clients leave with the one address of this router.
    iptables -t nat -A POSTROUTING -o "$outside" -j MASQUERADE
    # As behind a real NAT, nobody can open a connection to the clients.
    iptables -P FORWARD DROP
    iptables -A FORWARD -i "$inside" -o "$outside" -j ACCEPT
    iptables -A FORWARD -m conntrack --ctstate ESTABLISHED,RELATED -j ACCEPT
fi

tc qdisc show
touch /tmp/ready # for the health check
exec sleep infinity
