# exam-server

## Project goal

A TCP exam server for 2,000 concurrent students with **zero lost acknowledged
answers**, plus load testing and hardening in an isolated Docker lab.
University networking assignment: Python 3.10+, asyncio and threading, Docker.

## Commands

- Setup: `python -m venv .venv`, activate it, `pip install -r requirements.txt`
- Tests: `python -m pytest`
- Everything: `./run_all.sh`

## Ownership

| Member | Owns |
|--------|------|
| A | `protocol.py`, `session.py`, `store.py`, `server_async.py` |
| B | `server_threaded.py`, `server_pool.py`, `limits.py`, `metrics.py` |
| C | `loadgen/`, `labnet/`, `experiments/`, `analysis/` |

The owner directs, tests and reviews their part. Experiments and report sections
are in `OWNERSHIP.md`.

## AI declaration rule

Implementation is generated with Claude Code. After **every** task, append a row
to `AI_DECLARATION.md`: date, files, owning member, what Claude Code generated,
and what the member tested/reviewed/changed. Never omit an entry.

Never invent the member's part. Write `PENDING` until the member says what they
did.

## Explainability rule

Owners must be able to defend their code in a viva.

- Every core file starts with a header comment explaining its design.
- Non-obvious lines get a short comment saying **why**, not what.

## Security rule

Attack tooling (SYN flood, slowloris) may only target containers on the isolated
lab network. Never a real host or IP.

## Commit rule

Never run `git add`, `git commit`, `git push`, `git reset`, `git stash` or any
other git command that changes the index, history or remote. Read-only git
commands (`status`, `diff`, `log`) are allowed.

At the end of every task, list in the report:

- (a) every file created or modified, each labeled Member A, B or C per
  `OWNERSHIP.md`;
- (b) the output of `git status --short`.

The user commits manually.

## Engineering rules

- Inspect existing code before editing.
- Reuse existing patterns.
- Make the smallest correct change.
- No bare `except`, and no `except ...: pass`.
- Never claim a test or experiment ran unless it actually ran. Write
  `NOT VERIFIED` otherwise.
- Never weaken a test to make it pass.
- No destructive git commands without asking.

## End of every task

Finish with these headings:

- **Summary**
- **Files Changed**
- **Tests**
- **Verification**
- **Not Verified**
- **Risks**
- **Status**: `READY FOR REVIEW`, `NOT READY` or `BLOCKED`
