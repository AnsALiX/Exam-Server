# Evidence

Output from real test and experiment runs. This folder is **committed**: it is
deliverable D3 (raw logs, counters, pcaps). The processing scripts are in
`analysis/`.

- `raw/`: unmodified output (logs, CSV files, `ss` and `nstat` captures, pcaps).
  Never edit it.
- `micro/`: quick checks made during development. Indicative only, never experiment
  results.

For each run, record the date, commit hash, exact command, machine, random seed,
and the member who ran it.

## Packet captures

| Kind | File name | Capture with | In git? |
|------|-----------|--------------|---------|
| Headers-only (default) | `<exp>_<run>.pcap`, e.g. `E2_01.pcap` | `tcpdump -s 128` | Yes |
| Full payload | `full_*.pcap` or `full_*.pcapng` | `tcpdump -s 0` | No; submitted separately if needed |

`-s 128` keeps the first 128 bytes of each packet. That covers the headers, but
usually also the first few dozen bytes of payload. Use only made-up student data
in the lab, so that no real names, tokens or answers end up in git.
