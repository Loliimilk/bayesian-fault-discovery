#!/usr/bin/env bash
set -euo pipefail
umask 077
cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.."
export PYTHONPATH=apps/optimizer/src OPENBLAS_NUM_THREADS=1 OMP_NUM_THREADS=1
exec python3 -B tools/run_comparison.py "$@"
