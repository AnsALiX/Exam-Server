# Sourced by host.sh and router.sh.
#
# Linux normally passes TCP data between containers in pieces of up to 64 KB (GSO), and
# splits them only on a real network card. netem would then delay and lose whole pieces,
# so 2% loss would not mean 2% of the packets. With at most one segment per piece, real
# packets of 1,500 bytes travel, and tcpdump shows them as they are. "ethtool -K ... gso off"
# would be the usual way, but macvlan interfaces refuse it.
offload_off() {
    local path
    for path in /sys/class/net/eth*; do
        ip link set dev "${path##*/}" gso_max_segs 1
    done
}
