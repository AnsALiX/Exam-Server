"""Tests for experiments/ and analysis/: plans, captures, statistics, resuming."""

import csv
import json
import struct

import pytest

from analysis import summarize
from experiments import attack, harness, pcap
from experiments.configs import EXPERIMENTS, RunConfig, plan
from experiments.sampler import socket_states, sockstat
from loadgen.config import load
from server_common import load_config

REPO = harness.REPO


# --- Plans --------------------------------------------------------------------------


@pytest.mark.parametrize("name", sorted(EXPERIMENTS))
def test_every_configuration_is_accepted_by_the_load_generator_and_server(name):
    experiment = EXPERIMENTS[name]
    if experiment.skipped:
        assert not experiment.full and not experiment.quick
        return
    for quick in (True, False):
        configs, seeds = plan(experiment, quick)
        assert configs and seeds == (1 if quick else 5)
        assert len({c.name for c in configs}) == len(configs)
        for config in configs:
            load(None, [f"time_scale={config.time_scale}", *config.loadgen])
            load_config("test", ["--config", str(REPO / "config/server.example.yaml"), *config.server_args])
            assert sum(config.shares) == 100


def test_quick_runs_are_compressed_and_full_runs_barely():
    for experiment in EXPERIMENTS.values():
        assert all(c.time_scale == 60 for c in experiment.quick)
        # Full runs are real seconds (<= 10x), never the quick demo's heavy 60x compression.
        assert all(c.time_scale <= 10 for c in experiment.full)
    # The burst and the deadline window must be real seconds, so their experiments use no scale.
    for name in ("E2", "E3"):
        assert all(c.time_scale == 1 for c in EXPERIMENTS[name].full)


def test_pcap_is_on_only_where_a_trace_adds_something():
    on = {name for name, e in EXPERIMENTS.items() if e.pcap}
    assert on == {"E2", "E3", "E5", "E8"}


def test_e7_runs_only_lab_attacks_and_is_no_longer_skipped():
    e7 = EXPERIMENTS["E7"]
    assert e7.skipped is None and e7.full and not e7.pcap
    assert {c.attack.mode for c in e7.full} == {"synflood", "slowloris"}


@pytest.mark.parametrize("students, shares, expected", [
    (30, (50, 30, 20), {"lab": 15, "hostel": 9, "mobile": 6}),
    (31, (50, 30, 20), {"lab": 15, "hostel": 9, "mobile": 7}),
    (1, (0, 0, 100), {"lab": 0, "hostel": 0, "mobile": 1}),
])
def test_students_are_split_over_the_groups(students, shares, expected):
    assert harness.split(RunConfig("x", students, shares=shares)) == expected


# --- Captures -----------------------------------------------------------------------


def frame(payload: bytes, protocol: int = 6) -> bytes:
    ip = bytes([0x45, 0, 0, 0, 0, 0, 0, 0, 64, protocol, 0, 0]) + bytes(8)
    tcp = bytes(12) + bytes([0x80]) + bytes(19)  # data offset 8 words: 32 bytes, as with timestamps
    return bytes(12) + b"\x08\x00" + ip + (tcp if protocol == 6 else b"") + payload


def write_pcap(path, frames, linktype=1, cut_last=False):
    data = bytearray(struct.pack("<IHHiIII", 0xA1B2C3D4, 2, 4, 0, 0, 65535, linktype))
    for i, item in enumerate(frames):
        data += struct.pack("<IIII", i, 0, len(item), len(item) + 1000) + item
    path.write_bytes(bytes(data[:-5] if cut_last else data))


def test_captures_keep_headers_and_lose_every_payload_byte(tmp_path):
    secret = b'\x00\x00\x00\x30{"type": "RESUME", "token": "9f2c4e6a8b0d1f3e"}'
    arp = bytes(12) + b"\x08\x06" + bytes(28)
    write_pcap(tmp_path / "in.pcap", [frame(secret), frame(b"udp payload", protocol=17), arp, frame(secret)], cut_last=True)
    packets, removed = pcap.strip_payload(tmp_path / "in.pcap", tmp_path / "out.pcap")
    out = (tmp_path / "out.pcap").read_bytes()
    assert packets == 3  # the cut last packet is dropped, as a ring file can end mid-packet
    assert b"token" not in out and b"udp" not in out
    assert removed == len(secret) + len(b"udp payload") + 28
    first = struct.unpack("<IIII", out[24:40])
    assert first[2] == 14 + 20 + 32 and first[3] == len(frame(secret)) + 1000  # original length kept


def test_other_capture_formats_are_refused(tmp_path):
    write_pcap(tmp_path / "sll.pcap", [frame(b"x")], linktype=113)
    with pytest.raises(pcap.PcapError, match="Ethernet"):
        pcap.strip_payload(tmp_path / "sll.pcap", tmp_path / "out")
    (tmp_path / "text").write_text("hello world, not a capture")
    with pytest.raises(pcap.PcapError, match="not a pcap"):
        pcap.strip_payload(tmp_path / "text", tmp_path / "out")


def test_parsers_of_kernel_output():
    nstat = "#kernel\nIpInReceives                    1234               0.0\nTcpExtListenDrops  7  0.0\n"
    assert harness.parse_nstat(nstat) == {"IpInReceives": 1234, "TcpExtListenDrops": 7}
    ss = "ESTAB 0 0 1.2.3.4:9000 5.6.7.8:1\nTIME-WAIT 0 0 a b\nESTAB 0 0 c d\n"
    assert socket_states(ss) == {"ESTAB": 2, "TIME-WAIT": 1}
    assert sockstat("TCP: inuse 5 orphan 0 tw 3 alloc 7 mem 1\nUDP: inuse 0 mem 0\n")["TCP"]["tw"] == 3


# --- E7 attack guard ----------------------------------------------------------------


def test_attack_refuses_targets_outside_the_lab():
    # The guard that keeps the tool safe: only the lab's own 172.30.x space is a legal target.
    assert str(attack._require_lab_target("172.30.1.10")) == "172.30.1.10"
    for outside in ("1.1.1.1", "8.8.8.8", "172.31.0.1", "10.0.0.5", "nothing"):
        with pytest.raises(attack.Refused):
            attack._require_lab_target(outside)


def test_attack_main_exits_without_sending_for_a_non_lab_target(monkeypatch):
    # main() must refuse before any packet: if it tried to send, this would blow up loudly.
    def boom(*a, **k):
        raise AssertionError("an attack was attempted against a non-lab target")

    monkeypatch.setattr(attack, "syn_flood", boom)
    monkeypatch.setattr(attack, "slowloris", boom)
    code = attack.main(["--target", "8.8.8.8", "--mode", "synflood", "--duration", "1"])
    assert code == 2


def test_spoofed_sources_stay_in_the_lab():
    for _ in range(200):
        assert attack._require_lab_target(attack._lab_source()) in attack.LAB_SUBNET


# --- Statistics ---------------------------------------------------------------------


def test_jain_index():
    assert harness.jain([5, 5, 5, 5]) == 1
    assert harness.jain([1, 0, 0, 0]) == 0.25
    assert harness.jain([]) is None


def test_confidence_interval_uses_students_t():
    mean, ci = summarize.mean_ci([10, 12, 14, 16, 18])
    # sd = 3.162, t(4) = 2.776: 2.776 * 3.162 / sqrt(5) = 3.93
    assert mean == 14 and ci == pytest.approx(3.926, abs=0.001)
    assert summarize.mean_ci([7.0]) == (7.0, None)
    assert summarize.t95(25) == 2.086  # the next smaller entry: never too narrow
    assert summarize.t95(100) == 1.96


def fake_summary(verdict="VALID", p99=100.0, time_wait=4):
    spread = {"count": 10, "p50": p99 / 2, "p95": p99 * 0.9, "p99": p99, "max": p99}
    return {
        "status": "complete", "verdict": verdict, "zero_loss": "PASS", "acknowledged": 50,
        "settings": {"time_scale": 60.0},
        "clients": {
            "save_ms": spread, "setup_ms": spread, "save_ms_by_group": {"lab": spread},
            "jain_save_latency": 0.9, "jain_save_latency_by_group": {"lab": 0.95},
            "jain_saves_acked": 1.0, "error_rate": 0.0, "timeout_rate": 0.01,
        },
        "counters": {"server": {"TcpExtListenOverflows": 3}, "lab-1": {"TcpExtTCPSynRetrans": 2},
                     "lab-2": {"TcpExtTCPSynRetrans": 1}},
        "socket_states_max": {"server": {"ESTAB": 9}, "clients": {"TIME-WAIT": time_wait}},
    }


def test_summary_csv_leaves_out_invalid_runs(tmp_path, monkeypatch):
    monkeypatch.setattr(summarize, "EVIDENCE", tmp_path)
    runs = {"1": fake_summary(p99=100), "2": fake_summary(p99=200),
            "3": fake_summary(verdict="INVALID (client-bound): lab-1", p99=9999),
            "1.invalid": fake_summary(verdict="INVALID (client-bound): lab-2", p99=9999)}
    for seed, summary in runs.items():
        (tmp_path / "E9" / "cfg" / seed).mkdir(parents=True)
        (tmp_path / "E9" / "cfg" / seed / "summary.json").write_text(json.dumps(summary))
    path = summarize.write_csv("E9")
    rows = {row["metric"]: row for row in csv.DictReader(open(path))}
    assert rows["save_p99_ms"]["n"] == "2" and float(rows["save_p99_ms"]["mean"]) == 150
    assert rows["server_ListenOverflows"]["mean"] == "3"
    assert rows["clients_TCPSynRetrans"]["mean"] == "3"  # summed over the client containers
    assert rows["time_wait_max_clients"]["mean"] == "4"
    assert "seed 3: INVALID" in rows["save_p99_ms"]["left_out"]
    assert "1.invalid" in rows["save_p99_ms"]["left_out"]


def test_plots_are_written_and_labeled_with_the_time_scale(tmp_path, monkeypatch):
    pytest.importorskip("matplotlib")
    from analysis import plots

    monkeypatch.setattr(summarize, "EVIDENCE", tmp_path)
    monkeypatch.setattr(plots, "EVIDENCE", tmp_path)
    for config, p99 in (("a", 100), ("b", 300)):
        for seed in ("1", "2"):
            folder = tmp_path / "E9" / config / seed
            folder.mkdir(parents=True)
            (folder / "summary.json").write_text(json.dumps(fake_summary(p99=p99 + int(seed))))
    summarize.write_csv("E9")
    made = plots.plot("E9")
    assert {p.name for p in made} == {"E9_save_latency.png", "E9_save_p99_by_group.png",
                                     "E9_fairness.png", "E9_counters.png"}
    assert all(p.read_bytes()[:4] == b"\x89PNG" for p in made)
    assert "time scale 60x" in plots.subtitle("E9", 60.0, 2)
    assert "time scale" not in plots.subtitle("E9", 1.0, 2)


# --- Resuming and invalid runs ----------------------------------------------------------


def test_runs_are_resumed_and_an_invalid_run_is_repeated_once(tmp_path, monkeypatch):
    monkeypatch.setattr(harness, "EVIDENCE", tmp_path)
    verdicts = iter(["INVALID (client-bound): lab-1", "VALID", "VALID"])
    calls = []

    def fake_run(experiment, owner, config, seed, out, pcap):
        out.mkdir(parents=True)
        (out / "lab-1.events.jsonl").write_text('{"e": "x"}\n')
        calls.append(seed)
        return {"verdict": next(verdicts), "zero_loss": "PASS", "status": "complete"}

    monkeypatch.setattr(harness, "run_once", fake_run)
    config = RunConfig("cfg", 3)
    (tmp_path / "E9" / "cfg" / "2").mkdir(parents=True)  # left over from an interruption
    (tmp_path / "E9" / "cfg" / "2" / "half.txt").write_text("x")

    assert harness.run("E9", "C", config, 1, False)["attempt"] == 2
    assert (tmp_path / "E9" / "cfg" / "1.invalid" / "summary.json").exists()
    assert harness.run("E9", "C", config, 2, False)["verdict"] == "VALID"
    assert not (tmp_path / "E9" / "cfg" / "2" / "half.txt").exists()
    assert (tmp_path / "E9" / "cfg" / "2" / "lab-1.events.jsonl.gz").exists()
    harness.run("E9", "C", config, 1, False)  # finished: not run again
    assert calls == [1, 1, 2]


def test_a_run_invalid_twice_is_kept_but_marked(tmp_path, monkeypatch):
    monkeypatch.setattr(harness, "EVIDENCE", tmp_path)

    def fake_run(experiment, owner, config, seed, out, pcap):
        out.mkdir(parents=True)
        return {"verdict": "INVALID (client-bound): lab-1", "zero_loss": "PASS", "status": "complete"}

    monkeypatch.setattr(harness, "run_once", fake_run)
    summary = harness.run("E9", "C", RunConfig("cfg", 3), 1, False)
    assert summary["attempt"] == 2 and summary["verdict"].startswith("INVALID")
    assert harness.finished(tmp_path / "E9" / "cfg" / "1")
