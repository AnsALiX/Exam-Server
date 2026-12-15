# Ownership

The owner directs, tests and reviews their part, and defends it in the viva.

| File | Member | Experiments | Report sections (proposed) |
|------|--------|-------------|----------------------------|
| `protocol.py` | A | E3, E5, E8 | Protocol design |
| `session.py` | A | E3, E5, E8 | Session handling |
| `store.py` | A | E3, E5, E8 | Storage and zero-loss guarantee |
| `server_async.py` | A | E3, E5, E8 | Concurrency models: asyncio |
| `server_threaded.py` | B | E1, E4, E7 | Concurrency models: threaded |
| `server_pool.py` | B | E1, E4, E7 | Concurrency models: thread pool |
| `limits.py` | B | E1, E4, E7 | Hardening |
| `metrics.py` | B | E1, E4, E7 | Measurement method |
| `loadgen/` | C | E2, E6 | Load testing method |
| `labnet/` | C | E2, E6 | Lab setup and isolation |
| `experiments/` | C | E2, E6 | Experiment method |
| `analysis/` | C | E2, E6 | Data analysis |

Each member also writes the results section for their own experiments. The
experiments column lists all of a member's experiments, not a per-file mapping.

**To confirm:** the report sections are proposals; match them to the assignment
brief.

Shared by all members: `tests/` (each member tests their own files), `docs/`,
`evidence/`, `report/`, `README.md`, `run_all.sh`, `requirements.txt`,
`AI_DECLARATION.md`, `OWNERSHIP.md`, `CLAUDE.md`.

## Members

| Member | Name | Student ID |
|--------|------|------------|
| A | TODO | TODO |
| B | TODO | TODO |
| C | TODO | TODO |
