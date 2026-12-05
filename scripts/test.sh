#!/usr/bin/env bash
set -euo pipefail
root="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd -P)"
PYTHONPATH="$root/app" python3 -B -m unittest discover -s "$root/tests" -v
