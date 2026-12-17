# Viva notes: labnet/ (Member C)

Code: [compose.yaml](../../labnet/compose.yaml), [router.sh](../../labnet/net/router.sh),
[host.sh](../../labnet/net/host.sh), [probe.py](../../labnet/net/probe.py),
[verify.sh](../../labnet/verify.sh). Plan and settings: [labnet/README.md](../../labnet/README.md).
Results: [evidence/raw/labnet/](../../evidence/raw/labnet/).

The lab and these notes were generated with Claude Code, as recorded in
[AI_DECLARATION.md](../../AI_DECLARATION.md). Say so if asked. Run the lab yourself before the
viva, and practise the answers in your own words.

## The idea in one minute

The brief wants three kinds of students: a campus lab behind NAT, hostels and mobile phones. Each
group gets a small network and a router container. The router forwards packets to the server and
uses `tc netem` to make the link slow, distant and lossy, as in the brief's table. The lab router
also translates addresses, so the whole lab appears as one IP to the server. Every network is
internal, so nothing in the lab, the attacker included, can reach the internet.

## Measured (verify.sh, default settings)

| Group | Round trip, expected | Measured | Ping loss, expected | Measured | UDP rate | TCP |
|-------|---------------------|----------|---------------------|----------|----------|-----|
| Lab, 2 x 100 Mbit/s | 4 ms | 4.6 ms | 0% | 0% | 194 Mbit/s | 190 to 191 Mbit/s |
| Hostel, 10 Mbit/s | 30 ms | 30.7 ms | 0.2% | 0.175% | 9.7 Mbit/s | 9.4 Mbit/s |
| Mobile, 2 Mbit/s | 120 ms, jitter | 120.8 ms (84 to 160) | 3.96% | 3.5% | 1.9 Mbit/s | 0.5 to 1.3 Mbit/s (several runs) |

The link rates are those for the default client containers: two lab students, one hostel, one
mobile. UDP shows the rate of the link: it sends more than fits, and the link passes about 97%
(headers count too). TCP on the mobile link reaches less than half, because it slows down after every loss.
The Mathis formula, rate ≈ 1.22 x MSS / (RTT x sqrt(loss)), predicts about 0.8 Mbit/s. That is
the number the timeouts in PROTOCOL.md section 11 were based on.

## Design decisions

| Decision | Why |
|----------|-----|
| A router per group, shaping on the router | netem on the sending machine disturbs its own TCP. A router in between behaves like a real link. |
| Shape both interfaces of the router | tc controls only what leaves an interface. One interface carries the upload, the other the download. |
| netem does rate, delay and loss together | With jitter, netem alone lets packets overtake each other, and TCP mistakes that for loss. With a rate in the same netem, packets stay in order. |
| `gso_max_segs 1` | Otherwise TCP passes 64 KB pieces between containers, and one "lost packet" would be 45 packets |
| macvlan networks | Docker drops routed traffic on internal bridge networks; see below |
| NAT with `MASQUERADE`, forwarding only outwards | That is how a campus NAT behaves. It also lets us test that limits per IP do not lock out a lab. |
| The attacker without `NET_ADMIN` | It needs raw sockets for hping3, nothing else. It cannot change its routes. |
| Group rate = students x rate of one student | Each group shares one link, which must be as wide as the students together |
| The server on its own CPUs (cpuset) | Load generators and routers would otherwise take CPU time from the server |
| Kernel settings from environment variables | E2 varies `somaxconn` and `tcp_max_syn_backlog`, E7 switches SYN cookies off, without editing files |

## Likely questions

**1. How do you know the lab cannot reach the internet?**
`verify.sh` tries 1.1.1.1, 8.8.8.8, the Docker host, DNS and ping from every container. All fail.
The same test in an ordinary container succeeds, so the failure comes from the lab and not from
a missing internet connection. We even force a default route into the attacker through each router
and the server, and it still reaches nothing.

**2. Why macvlan and not Docker's normal bridge?**
On an internal bridge network, Docker drops every packet whose destination is outside that network.
Our routers must send packets to another network, so nothing arrived; the first run of verify.sh
shows it. An internal macvlan network has no bridge and hangs on a dummy interface, so it has no way
out at all.

**3. What does NAT change for the server?**
All lab students arrive from 172.30.1.2. A limit of a few connections per IP would lock out the
whole lab. That is why `limits.py` limits per session token after login, and is generous per IP
before it.

**4. Why is the ping loss on the mobile link about 4%, when you set 2%?**
The loss applies in each direction. A ping is lost if the request or the reply is lost:
1 - 0.98 x 0.98 ≈ 3.96%.

**5. Why is TCP on the mobile link so much slower than 2 Mbit/s?**
Every loss halves TCP's congestion window, and with 120 ms round trips it takes long to grow again.
That fits the Mathis formula. UDP does not slow down, so it shows the link's real rate.

**6. Is 2 Mbit/s per student or per group?**
The group shares one link of 2 Mbit/s times its students: 800 Mbit/s for 400 mobile students.
Delay and loss apply to every packet, so they are right for each student. What we do not model
is a limit for each student: one student can use more than 2 Mbit/s while others are quiet. For
downloads that matters, so E8 uses `up.sh --e8`: one student alone on a true 2 Mbit/s link.

**7. What is the queue limit for?**
It is the router's buffer. A large buffer adds delay when the link is full (bufferbloat); a small one
drops packets. 300 full packets on the mobile link are about 1.8 s of delay, on the hostel link
500 are about 0.6 s, on the lab link 1,000 are about 0.12 s. Mobile networks are known for large
buffers. E8 can vary the limits.

**8. Why is the server not behind a slow link too?**
The brief's picture has one switch next to the server. The paths of the groups differ, and that is
what the routers model. An uplink limit for the server could be added on the same principle.

## Known weaknesses

- Everything runs on one machine with four CPU cores and one kernel.
- netem's loss is random and independent. Real mobile loss comes in bursts.
- No rate limit for each student, only for the group (see question 6).
- The server has two CPUs of its own, but the clients share the other two. A large load
  generator may be short of CPU before the server is.
- The attacker has a direct, fast path to the server. That is the worst case for E7, and deliberate.

## Practise before the viva

- Run `up.sh` and `verify.sh`, and explain every line of the output.
- `docker compose exec mobile-router tc -s qdisc`: find the drops and the queue.
- Capture on the server with `tcpdump -i eth0 -w /tmp/x.pcap` while a mobile client downloads,
  and find the retransmissions in Wireshark.
- Set `MOBILE_LOSS=0%` and compare the TCP rate.
