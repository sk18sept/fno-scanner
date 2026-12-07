#!/usr/bin/env bash
# Runs the scanner in a Linux/cloud environment and prints the pick list.
set -euo pipefail
cd "$(dirname "$0")"
python3 -m pip install -q --disable-pip-version-check -r requirements.txt 2>/dev/null \
  || python3 -m pip install -q --disable-pip-version-check --break-system-packages -r requirements.txt
python3 fno_scanner.py "$@"
