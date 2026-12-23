#!/usr/bin/env bash
set -euo pipefail
cd "$HOME/esp32sense/collector"
export PYTHONPATH="$PWD/src${PYTHONPATH:+:$PYTHONPATH}"
export TOKENIZERS_PARALLELISM=false OMP_NUM_THREADS=2 OPENBLAS_NUM_THREADS=1
mkdir -p "$HOME/hdepic-abc"
"$HOME/.venvs/collector-egostream/bin/python" -u benchmarks/run-hdepic-abc.py "$@" 2>&1 | tee -a "$HOME/hdepic-abc/run.log"
