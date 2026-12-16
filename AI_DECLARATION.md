# AI Declaration

The implementation code in this project was generated with Claude Code
(Anthropic) under the direction of the group. Each member directs, tests and
reviews the parts they own, as listed in [OWNERSHIP.md](OWNERSHIP.md).

One row is added after every task. Claude Code fills in what it generated. The
last column is completed by the member and records only what they actually did;
it stays PENDING until then.

## Instructor approval

The assignment brief (section 2.4) says that core server logic must be written by
the group. The group reports that the instructor approved the use of AI-generated
code. **This record is incomplete until every TODO is filled in.**

- **Approved by:** TODO
- **Date:** TODO
- **Via** (email, in person, LMS): TODO
- **Scope** (what was allowed, in the instructor's words): TODO

## Log

| Date | Files | Owning member | What Claude Code generated | What the member tested / reviewed / changed |
|------|-------|---------------|----------------------------|---------------------------------------------|
| 2026-12-15 | All files in the initial "scaffold" commit | A, B, C (shared) | Project structure, documented stubs (no working implementation), project documents, git and pytest setup, import tests | Muhammad Ans Ali (directed); reviewed |
| 2026-12-15 | `CLAUDE.md` | Shared | Commit rule: only Member A's files are committed from this machine | Muhammad Ans Ali (directed); reviewed |
| 2026-12-15 | `CLAUDE.md` | Shared | Replaced the commit rule: Claude Code runs only read-only git commands; the user commits manually | Muhammad Ans Ali (directed); reviewed |
| 2026-12-15 | `OWNERSHIP.md`, `experiments/README.md`, `.gitignore`, `evidence/README.md`, `Dockerfile`, `scripts/test.sh`, `scripts/test.ps1`, `README.md`, `AI_DECLARATION.md` | Shared; `experiments/` is C | Ownership and experiment details from the brief, evidence rules, Docker test environment and its instructions | Muhammad Ans Ali (directed); reviewed |
| 2026-12-15 | `docs/PROTOCOL.md`, `docs/README.md` | A (protocol design) | Draft application protocol specification, including proposed default values and sequence diagrams; no code | Muhammad Ans Ali (directed); reviewed |
| 2026-12-15 | `docs/PROTOCOL.md` | A (protocol design) | Revised the protocol specification: `BAD_REQUEST`, keep-alive limits, database location, and the group's decisions on the open questions; no code | Muhammad Ans Ali (directed); reviewed |
| 2026-12-15 | `docs/PROTOCOL.md`, `experiments/README.md`, `AI_DECLARATION.md` | A (protocol design); `experiments/` is C | Configurable paper size in the specification, paper sizes for E2 and E8, virtual-disk limitation for E3, member name corrected; no code | Muhammad Ans Ali (directed); reviewed |
| 2026-12-15 | `protocol.py`, `tests/test_protocol.py`, `docs/viva/member-a-protocol.md`; status lines in `README.md`, `docs/README.md`, `docs/PROTOCOL.md` | A | Full implementation of framing, request validation, reply builders and write buffer; its tests; viva notes | Muhammad Ans Ali (directed); reviewed |
| 2026-12-15 | `protocol.py`, `tests/test_protocol.py`, `docs/PROTOCOL.md`, `docs/viva/member-a-protocol.md`, `AI_DECLARATION.md` | A | `WriteBuffer` size limit and its tests; specification rules for lone surrogates and for messages before a bad frame; approval section (details still TODO) | PENDING |
| 2026-12-15 | `store.py`, `tests/test_store.py`, `scripts/bench_store.py`, `docs/viva/member-a-store.md`; status lines in `README.md`, `docs/README.md`, `docs/PROTOCOL.md` | A | Full implementation of durable storage with two flush policies; its tests, including crash tests; indicative benchmark script; viva notes | Muhammad Ans Ali (directed); reviewed |
| 2026-12-15 | `store.py`, `tests/test_store.py`, `docs/viva/member-a-store.md`, `evidence/micro/store/`, `evidence/README.md` | A | Group commit no longer delays a lone call; tests adapted and added; benchmark and flush trace run by Claude Code and saved as indicative evidence | PENDING |
| 2026-12-15 | `session.py`, `tests/test_session.py`, `scripts/gen_credentials.py`, `scripts/gen_paper.py`, `docs/viva/member-a-session.md`; `find_duplicate()` in `store.py`; `.gitignore`, `README.md`, `docs/README.md`, `docs/PROTOCOL.md` (status line) | A | Full implementation of sessions, exam timer and request handler; generators for test data; tests; viva notes | PENDING |
| 2026-12-15 | `session.py`, `protocol.py`, `tests/test_session.py`, `tests/test_protocol.py`, `docs/PROTOCOL.md`, `docs/viva/member-a-session.md`, `docs/viva/member-a-protocol.md` | A | Finalization waits for requests that arrived in time; exam paper encoded once; tests; new rules and clock limitation in the specification | PENDING |
| 2026-12-16 | `metrics.py`, `analysis/metrics_to_csv.py`, `tests/test_metrics.py`, `scripts/bench_metrics.py`, `docs/viva/member-b-metrics.md`; status lines in `README.md`, `docs/README.md` | B; `analysis/` is C | Member B part, generated with Claude Code, directed by Muhammad Ans Ali on Member B's behalf, per the instructor approval (details above still TODO). Full implementation of counters, gauges, latency histograms, process values and the sampler; JSON lines to CSV converter; tests; indicative benchmark script; viva notes | PENDING |
| 2026-12-16 | `limits.py`, `tests/test_limits.py`, `scripts/bench_limits.py`, `docs/viva/member-b-limits.md`; refusal counters in `metrics.py`; `OWNERSHIP.md` (zip note); status lines in `README.md`, `docs/README.md` | B; `OWNERSHIP.md` is shared | Member B part, generated with Claude Code, directed by Muhammad Ans Ali on Member B's behalf, per the instructor approval (details above still TODO). Full implementation of connection, request and rate limits and the timeout policy; tests; indicative benchmark script; viva notes | PENDING |
| 2026-12-16 | `limits.py`, `tests/test_limits.py`, `scripts/bench_limits.py`, `docs/viva/member-b-limits.md` | B | Member B part, generated with Claude Code, directed by Muhammad Ans Ali on Member B's behalf, per the instructor approval (details above still TODO). Successful logins return the per-IP token; waiting times of at most 1 s near the deadline; tests and viva notes | PENDING |
| 2026-12-16 | `session.py`, `tests/test_session.py`, `docs/PROTOCOL.md`, `docs/viva/member-a-session.md` | A | Connection closes after 20 `BAD_REQUEST` replies; its tests; specification rules for waiting requests, waiting times, returned tokens and invalid requests | PENDING |
| 2026-12-16 | `server_async.py`, `server_common.py`, `config/server.example.yaml`, `tools/smoke_client.py`, `tests/test_server_async.py`, `tests/test_server_common.py`, `docs/viva/member-a-server-async.md`; login limit in `session.py`, `mid_frame` in `protocol.py`, and their tests; `docs/PROTOCOL.md`, `docs/viva/member-a-session.md`, `requirements.txt` (PyYAML), `OWNERSHIP.md`, `README.md`, `docs/README.md` | A; `OWNERSHIP.md`, `README.md`, `requirements.txt` are shared | Full implementation of the asyncio server, shared settings and socket setup, smoke client; integration tests with real sockets, including a crash test; limit on logins per student; viva notes | PENDING |
| 2026-12-16 | `limits.py` (header), `tests/test_limits.py`, `docs/viva/member-b-limits.md`, `docs/viva/member-b-metrics.md` | B | Member B part, generated with Claude Code, directed by Muhammad Ans Ali on Member B's behalf, per the instructor approval (details above still TODO). One test and text changes for the login limit and the first server | PENDING |
| 2026-12-16 | `session.py`, `server_async.py` (comment), `tests/test_session.py`, `tests/test_protocol.py`, `config/server.example.yaml`, `docs/PROTOCOL.md`, `docs/viva/member-a-session.md`, `docs/viva/member-a-server-async.md`; `limits.py` (setting moved to `session.py`); `README.md`, `requirements.txt` | A; `limits.py` is B; `README.md`, `requirements.txt` are shared | Shorter wait after too many logins near the deadline, with tests; protocol tests fixed for Windows; PyYAML version pinned; notes on commit order and socket options | PENDING |
| 2026-12-16 | `server_threaded.py`, `tests/test_server_threaded.py`, `docs/viva/member-b-server-threaded.md`, `docs/viva/member-b-limits.md`, `docs/viva/member-b-metrics.md` | B | Member B part, generated with Claude Code, directed by Muhammad Ans Ali on Member B's behalf, per the instructor approval (details above still TODO). Full implementation of the threaded server, tests for its threads, viva notes | PENDING |
| 2026-12-16 | `server_common.py`, `config/server.example.yaml`, `server_async.py`, `tests/test_server_async.py`, `tests/server_helpers.py`, `tests/conftest.py`, `docs/PROTOCOL.md`, `docs/viva/member-a-server-async.md`; `README.md`, `docs/README.md` | A; `README.md` and `docs/README.md` are shared | Setting for the stack size of threads; server tests run against both servers, with new tests; idle timeout of the asyncio server no longer counts the time the server needed; status texts | PENDING |
