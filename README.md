# exam-server

A TCP exam server for 2,000 concurrent students that must never lose an
acknowledged answer. It is built in three concurrency models (asyncio,
thread-per-connection, thread pool), then load tested and hardened in an
isolated Docker lab.

**Status: in progress.** The asyncio server (V3, `server_async.py`) and the threaded server
(V1, `server_threaded.py`) run and are tested, with everything they use. The pool server is
still a documented stub. The Docker lab (`labnet/`) runs and is verified, the load generator
(`loadgen/`) runs through it, and the experiment harness and analysis run end to end, E1 to E8
included. The security experiment E7 attacks the lab server only (`experiments/attack.py`). So
far only quick single-seed runs have been made; the full 5-seed plan has not been run.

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

The servers import `limits.py` and `metrics.py`, which are Member B's files, and
`tests/test_server_async.py` also starts Member B's `server_threaded.py`. These tests therefore pass only once Member B's files are
committed. The same applies to `tests/test_server_common.py`, because `server_common.py`
imports `limits.py`.

## Trying out the server

Build the image and generate the test data first (see above). Then, in Git Bash or on Linux:

```bash
export MSYS_NO_PATHCONV=1    # only needed in Git Bash
docker run --rm -d --name exam --network none -v "$(pwd -W 2>/dev/null || pwd):/app:ro" \
    -v exam-data:/data exam-server python -m server_async --config config/server.example.yaml
docker exec -it exam python tools/smoke_client.py
docker logs exam    # JSON, one line per event
docker stop exam    # shuts down in order
```

Student IDs and passwords are in `data/credentials.csv`. Commands of the client: `login`,
`paper`, `save`, `resend`, `heartbeat`, `submit`, `drop`, `resume`, `quit`. The answers stay in
the volume `exam-data`.

## Running everything

`./run_all.sh` runs the tests, starts the lab, runs E1 to E8 (E7 attacks the lab server only), writes one
CSV and the figures per experiment, and stops the lab. The full plan takes many hours;
`./run_all.sh --quick` is the demo (1 seed, 30 students, compressed exams). A finished run is
skipped, so after an interruption just start it again. Results go to `evidence/<exp>/`.

## Layout

| Path | Purpose | Owner |
|------|---------|-------|
| `protocol.py`, `session.py`, `store.py` | Message format, exam rules, durable storage | A |
| `server_async.py` | Asyncio server | A |
| `server_common.py`, `config/` | Settings, socket options and logs for all servers | A |
| `tools/smoke_client.py` | Small client for manual tests and the demo | A |
| `server_threaded.py`, `server_pool.py` | Threaded and pool servers | B |
| `limits.py`, `metrics.py` | Connection limits, measurements | B |
| `loadgen/`, `labnet/` | Simulated students, Docker lab | C |
| `experiments/`, `analysis/` | Experiment runners, tables and figures | C |
| `Dockerfile`, `scripts/` | Linux image for tests and the lab | Shared |
| `tests/`, `docs/`, `evidence/`, `report/` | Tests, design notes, run output, report | Shared |

## Project documents

- [OWNERSHIP.md](OWNERSHIP.md): who owns which files, experiments and sections
- [AI_DECLARATION.md](AI_DECLARATION.md): how AI was used, task by task
- [CLAUDE.md](CLAUDE.md): rules Claude Code follows in this repo

## Safety

The attack tools are for the isolated lab network only. Never point them at a
real host or IP. See [labnet/README.md](labnet/README.md).
