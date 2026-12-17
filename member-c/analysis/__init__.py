"""Analysis: turns raw experiment output into tables and figures.

Owner: Member C

Design
------
summarize.py turns the runs of each experiment into one CSV (mean and 95% CI across
seeds), plots.py turns the CSVs into figures, metrics_to_csv.py converts one server
metrics log. They read evidence/ and never modify it, so every figure in the report can be
regenerated from the original measurements. Missing data is an error; it is
never filled in or estimated.
"""
