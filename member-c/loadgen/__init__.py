"""Load generator: simulated exam students, up to 2,000 at once.

Owner: Member C

Design
------
Clients reuse protocol.py, so they speak exactly what the servers speak, and follow the
client rules of docs/PROTOCOL.md (sections 6, 10 and 13). The parts:

- config.py: settings from YAML; what time_scale compresses and what it does not
- student.py: one student as a coroutine; what it does and what it logs
- guard.py: the CPU guard that marks client-bound runs INVALID
- __main__.py: one process with a range of students
- check.py: compares every acknowledged answer with the database (zero-loss proof)
- report.py: latencies and verdicts over all processes of a run
- lab_run.sh: one run through labnet/, with a process in every client container

Each client records every answer the server acknowledged. Comparing that record with
the store after a run is how "zero lost acknowledged answers" is checked, so the record
is kept outside the server under test.
"""
