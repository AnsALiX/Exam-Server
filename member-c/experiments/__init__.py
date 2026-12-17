"""Experiment runners for E1 to E8.

Owner: Member C maintains this package; each experiment is directed by the
member listed in OWNERSHIP.md.

Design
------
configs.py says what each experiment runs; harness.py runs it through labnet/ and
writes the unmodified output to evidence/<exp>/<config>/<seed>/. sampler.py runs inside
the containers during a run, pcap.py removes the payload from captures. Analysis is kept
separate (analysis/), so results can be re-analysed without repeating the run. See
README.md in this folder for the experiment list.
"""
