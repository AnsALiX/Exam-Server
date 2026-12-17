"""Measurements that verify.sh runs inside the containers.

Owner: Member C

    python labnet/net/probe.py rtt COUNT INTERVAL RTT_MS LOSS_PERCENT
    python labnet/net/probe.py speed RATE_MBIT
    python labnet/net/probe.py hold SECONDS
    python labnet/net/probe.py internet

Each line of output starts with PASS, FAIL or INFO. The exit code is 1 after a FAIL.
"""

import json
import re
import socket
import subprocess
import sys
import time

SERVER = "172.30.1.10"
# Ordinary connections, as a browser makes them. The last one is the Windows or Mac host.
OUTSIDE = [("1.1.1.1", 443), ("8.8.8.8", 53), ("192.168.65.254", 445)]
failed = False


def report(ok, text):
    global failed
    if ok is False:
        failed = True
    print({True: "PASS", False: "FAIL", None: "INFO"}[ok], text, flush=True)


def rtt(count, interval, expected_ms, expected_loss):
    """expected_* are for the round trip."""
    command = ["ping", "-q", "-n", "-c", count, "-i", interval, SERVER]
    out = subprocess.run(command, capture_output=True, text=True).stdout
    loss = float(re.search(r"([\d.]+)% packet loss", out)[1])
    low, average, high, deviation = map(
        float, re.search(r"= ([\d.]+)/([\d.]+)/([\d.]+)/([\d.]+)", out).groups()
    )
    expected_ms, expected_loss = float(expected_ms), float(expected_loss)
    # The rest is the time of the containers themselves.
    report(
        expected_ms * 0.95 <= average <= expected_ms * 1.1 + 2,
        f"RTT {average:.1f} ms (expected {expected_ms:g}; min {low:.1f}, max {high:.1f}, "
        f"deviation {deviation:.1f})",
    )
    # Loss is random. Four standard deviations are enough to never fail by chance.
    share = expected_loss / 100
    margin = 400 * (share * (1 - share) / int(count)) ** 0.5
    report(
        abs(loss - expected_loss) <= margin and (loss > 0) == (expected_loss > 0),
        f"loss {loss:g}% of {count} round trips (expected {expected_loss:g} +- {margin:.1f})",
    )


def iperf(*flags):
    """One test of 8 s; None if it failed twice."""
    command = ["iperf3", "-J", "-c", SERVER, "-t", "8", *flags]
    for attempt in range(2):
        # The queue of a slow link must empty first: the iperf3 server serves one test at
        # a time, and resets a new one that comes too early.
        time.sleep(3)
        result = json.loads(subprocess.run(command, capture_output=True, text=True).stdout)
        if "error" not in result:
            return result["end"]
        report(None, f"iperf3 {' '.join(flags)}, attempt {attempt + 1}: {result['error']}")
    return None


def speed(rate):
    """UDP sends more than the link can take, so it shows the rate. TCP also reacts to loss."""
    rate = float(rate)
    for name, flag in (("upload", []), ("download", ["-R"])):
        end = iperf("-u", "-b", f"{rate * 1.3}M", "-l", "1400", *flag)
        if end is None:
            report(False, f"UDP {name}: no result")
            continue
        got = end["sum_received"]["bits_per_second"] / 1e6
        report(0.85 * rate <= got <= rate, f"UDP {name} {got:.2f} Mbit/s (link {rate:g})")
    for name, flag in (("upload", []), ("download", ["-R"])):
        end = iperf(*flag)
        if end is None:
            report(False, f"TCP {name}: no result")
            continue
        got = end["sum_received"]["bits_per_second"] / 1e6
        again = end["sum_sent"].get("retransmits")
        report(
            None if got <= rate else False,
            f"TCP {name} {got:.2f} Mbit/s, {again} packets sent again",
        )


def hold(seconds):
    """Keep one connection to the exam server open, so that its address can be looked up."""
    with socket.create_connection((SERVER, 9000), 5):
        time.sleep(float(seconds))


def internet():
    """PASS means that nothing outside can be reached."""
    for address in OUTSIDE:
        try:
            socket.create_connection(address, 3).close()
        except OSError as exc:
            report(True, f"{address[0]}:{address[1]} not reachable ({exc})")
        else:
            report(False, f"{address[0]}:{address[1]} REACHABLE")
    ping = subprocess.run(["ping", "-c", "2", "-W", "2", "1.1.1.1"], capture_output=True)
    report(ping.returncode != 0, f"ping 1.1.1.1: exit code {ping.returncode}")
    try:
        found = socket.gethostbyname("example.com")
    except OSError as exc:
        report(True, f"DNS for example.com fails ({exc})")
    else:
        report(False, f"DNS for example.com answers {found}")


if __name__ == "__main__":
    {"rtt": rtt, "speed": speed, "hold": hold, "internet": internet}[sys.argv[1]](*sys.argv[2:])
    sys.exit(failed)
