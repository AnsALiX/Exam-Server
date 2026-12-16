# exam-server

A TCP exam server for 2,000 concurrent students that must never lose an
acknowledged answer. It is built in three concurrency models (asyncio,
thread-per-connection, thread pool), then load tested and hardened in an
isolated Docker lab.

**Status: in progress.** `protocol.py`, `store.py`, `session.py`,
`limits.py` and `metrics.py` are implemented and tested. The other modules are
documented stubs, and no server runs yet.

## Setup

Requires Python 3.10+, and Docker for the Linux tests and the lab.

```bash
python -m venv .venv
source .venv/bin/activate        # Windows PowerShell: .venv\Scripts\Activate.ps1
pip install -r requirements.txt
pytest
```

## Running the tests on Linux (Docker)

The target system is Linux, so run the tests in the container before relying on
a result. On Windows:

1. Install [Docker Desktop](https://www.docker.com/products/docker-desktop/),
   start it, and keep it on Linux containers (the default).
2. From the repo folder, in PowerShell:

   ```powershell
   powershell -ExecutionPolicy Bypass -File scripts\test.ps1
   ```

On Linux, macOS or Git Bash, use `bash scripts/test.sh`.

Both scripts build the image and run pytest with the repo mounted at `/app`. The
first build needs internet access and takes longest. Extra arguments go to
pytest, for example `bash scripts/test.sh -k protocol`.

## Test data

The server needs test credentials and a paper. Generate them once:

```bash
python scripts/gen_credentials.py 2000   # data/credentials.csv and credentials.db.json
python scripts/gen_paper.py              # data/paper_small.json and paper_large.json
```

The credentials are random, made for invented students, and ignored by git.

## Running everything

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
| `Dockerfile`, `scripts/` | Linux test environment | Shared |
| `tests/`, `docs/`, `evidence/`, `report/` | Tests, design notes, run output, report | Shared |

## Project documents

- [OWNERSHIP.md](OWNERSHIP.md): who owns which files, experiments and sections
- [AI_DECLARATION.md](AI_DECLARATION.md): how AI was used, task by task
- [CLAUDE.md](CLAUDE.md): rules Claude Code follows in this repo

## Safety

The attack tools are for the isolated lab network only. Never point them at a
real host or IP. See [labnet/README.md](labnet/README.md).
