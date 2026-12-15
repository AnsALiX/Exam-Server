"""Load generator: simulated exam students, up to 2,000 at once.

Owner: Member C
Status: STUB - not implemented.

Design
------
Clients reuse protocol.py so they speak exactly what the servers speak. Each
client records every answer the server acknowledged. Comparing that record
with the store after a run is how "zero lost acknowledged answers" is checked,
so the record must be kept outside the server under test.
"""
