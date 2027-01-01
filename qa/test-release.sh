#!/usr/bin/env bash
# No network, tokens, Docker daemon or persistent data required.
set -euo pipefail
cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.."
python3 -B qa/test_release.py -v
