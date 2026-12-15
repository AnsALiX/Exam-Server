#!/usr/bin/env bash
# Builds the Linux image and runs pytest in it. Extra arguments go to pytest.
set -euo pipefail
cd "$(dirname "$0")/.."

# Git Bash on Windows: "pwd -W" gives the C:/ path Docker needs, and
# MSYS_NO_PATHCONV stops it rewriting /app into a Windows path.
export MSYS_NO_PATHCONV=1
REPO="$(pwd -W 2>/dev/null || pwd)"

docker build -t exam-server .
# No network: tests need only loopback, and the image contains hping3.
docker run --rm --network none -v "$REPO:/app" exam-server python -m pytest "$@"
