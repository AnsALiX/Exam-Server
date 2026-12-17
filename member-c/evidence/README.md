# Evidence

Output from real test and experiment runs. This folder is **committed**: it is
deliverable D3 (raw logs, counters, pcaps). The processing scripts are in
`analysis/`.

- `<exp>/<config>/<seed>/`: one experiment run from `experiments/harness.py`, with its
  `summary.json` (uncompressed) and gzipped raw logs and pcaps. `<exp>/<exp>_summary.csv` and
  `<exp>/figures/` are made from these by `analysis/`. Never edit a run folder.
- `raw/`: unmodified output of earlier checks (logs, CSV files, `ss` and `nstat` captures).
  Never edit it.
- `micro/`: quick checks made during development. Indicative only, never experiment
  results.

For each run, record the date, commit hash, exact command, machine, random seed,
and the member who ran it.

## Packet captures

| Kind | File name | Capture with | In git? |
|------|-----------|--------------|---------|
| Headers-only (default) | `<exp>/<config>/<seed>/server.pcapN.gz` | `tcpdump -s 128`, then `experiments/pcap.py` | Yes |
| Full payload | `full_*.pcap` or `full_*.pcapng` | `tcpdump -s 0` | No; submitted separately if needed |

`-s 128` keeps the first 128 bytes of each packet. That covers the headers, but
usually also the first few dozen bytes of payload. The harness therefore cuts each
packet after its TCP header (`experiments/pcap.py`) and keeps the original length, so
no tokens or answers end up in git. Use only made-up student data in the lab anyway.
