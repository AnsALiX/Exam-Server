#!/usr/bin/env bash
# Runs the tests, then all experiments and the analysis.
# STUB: only the test step exists. The script exits non-zero after it, so an
# incomplete run cannot be mistaken for a full one.
set -euo pipefail
cd "$(dirname "$0")"

# Prefer the project venv; its layout differs between Linux and Windows.
if [ -x .venv/bin/python ]; then
    PYTHON=.venv/bin/python
elif [ -x .venv/Scripts/python.exe ]; then
    PYTHON=.venv/Scripts/python.exe
else
    PYTHON=python3
fi

echo "== Tests =="
"$PYTHON" -m pytest

echo "== Experiments E1-E8 and analysis =="
echo "NOT VERIFIED: not implemented yet" >&2
exit 2
