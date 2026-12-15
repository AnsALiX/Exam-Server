# exam-server

A TCP exam server for 2,000 concurrent students that must never lose an
acknowledged answer. It is built in three concurrency models (asyncio,
thread-per-connection, thread pool), then load tested and hardened in an
isolated Docker lab.

**Status: scaffold only.** The modules are documented stubs; no server runs yet.

## Setup

Requires Python 3.10+. Docker will be needed for the lab.

```bash
python -m venv .venv
source .venv/bin/activate        # Windows PowerShell: .venv\Scripts\Activate.ps1
pip install -r requirements.txt
pytest
```

`./run_all.sh` will run the tests, experiments and analysis. For now it runs the
tests and then exits with an error, because the rest is not implemented.

## Layout

| Path | Purpose | Owner |
|------|---------|-------|
| `protocol.py`, `session.py`, `store.py` | Message format, exam rules, durable storage | A |
| `server_async.py` | Asyncio server | A |
| `server_threaded.py`, `server_pool.py` | Threaded and pool servers | B |
| `limits.py`, `metrics.py` | Connection limits, measurements | B |
| `loadgen/`, `labnet/` | Simulated students, Docker lab | C |
| `experiments/`, `analysis/` | Experiment runners, tables and figures | C |
| `tests/`, `docs/`, `evidence/`, `report/` | Tests, design notes, run output, report | Shared |

## Project documents

- [OWNERSHIP.md](OWNERSHIP.md): who owns which files, experiments and sections
- [AI_DECLARATION.md](AI_DECLARATION.md): how AI was used, task by task
- [CLAUDE.md](CLAUDE.md): rules Claude Code follows in this repo

## Safety

The attack tools are for the isolated lab network only. Never point them at a
real host or IP. See [labnet/README.md](labnet/README.md).
