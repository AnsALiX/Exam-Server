# Ownership

The owner directs, tests and reviews their part, and defends it in the viva.

## Members

| Member | Name | Student ID |
|--------|------|------------|
| A | Muhammad Ans Ali | TODO |
| B | Shoaib ur Rehman | TODO |
| C | Ahmed Mustafa | TODO |

| Member | Name | GitHub username | Git author name |
|--------|------|-----------------|-----------------|
| A | Muhammad Ans Ali | AnsAliX | Muhammad Ans Ali |
| B | Shoaib ur Rehman | TODO | TODO |
| C | Ahmed Mustafa | TODO | TODO |

## Files

| File | Member | Experiments | Report sections |
|------|--------|-------------|-----------------|
| `protocol.py` | A | E3, E5, E8 | 3, 4: protocol design |
| `session.py` | A | E3, E5, E8 | 3, 4: session handling |
| `store.py` | A | E3, E5, E8 | 3, 4: storage and zero-loss guarantee |
| `server_async.py` | A | E3, E5, E8 | 3, 4: asyncio model |
| `server_common.py`, `config/` | A | E3, E5, E8 | 4: settings and socket options for all servers |
| `tools/smoke_client.py` | A | E3, E5, E8 | 4: manual testing and demo |
| `server_threaded.py` | B | E1, E4, E7 | 4: threaded model |
| `server_pool.py` | B | E1, E4, E7 | 4: thread-pool model |
| `limits.py` | B | E1, E4, E7 | 8: hardening |
| `metrics.py` | B | E1, E4, E7 | 5: measurement method |
| `loadgen/` | C | E2, E6 | 5: load testing method |
| `labnet/` | C | E2, E6 | 5: lab setup and isolation |
| `experiments/` | C | E2, E6 | 5: experiment method |
| `analysis/` | C | E2, E6 | 6, 7: data analysis |

`analysis/metrics_to_csv.py` was written together with `metrics.py` (B), but it is in
`analysis/` and goes in Member C's zip.

The experiments column lists all of a member's experiments, not a per-file
mapping.

Shared by all members: `tests/` (each member tests their own files), `docs/`,
`evidence/`, `report/`, `scripts/`, `Dockerfile`, `README.md`, `run_all.sh`,
`requirements.txt`, `AI_DECLARATION.md`, `OWNERSHIP.md`, `CLAUDE.md`.

## Report sections

From "Report Structure" in the [assignment brief](docs/assignment_statement.pdf).

| # | Section | Member |
|---|---------|--------|
| 1 | Problem analysis and stakeholder requirements | All |
| 2 | Background on the transport-layer mechanisms involved, with references | All: each covers the mechanisms behind their experiments |
| 3 | System and protocol design (architecture, message sequence and state diagrams) | A |
| 4 | Implementation and testing approach | A and B: each covers their own files |
| 5 | Experimental setup and methodology | C, with B for `metrics.py` |
| 6 | Results and analysis, including transport-layer evidence | Each writes up their own: A = E3, E5, E8; B = E1, E4, E7; C = E2, E6 |
| 7 | Analytical capacity model and comparison with measurements | C |
| 8 | Security hardening and its side effects | B |
| 9 | Trade-off discussion and recommended configuration for each stakeholder group | All |
| 10 | Ethical considerations, limitations and lessons learned | All |
| 11 | References and declaration of tools and AI assistance used | All |
