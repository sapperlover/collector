#!/usr/bin/env bash
set -euo pipefail
cd "$HOME/esp32sense/collector"
export HF_HUB_OFFLINE=1 TOKENIZERS_PARALLELISM=false PYTORCH_CUDA_ALLOC_CONF=expandable_segments:True
mkdir -p "$HOME/hdepic-e0-e6"
log=run
if [[ "${1:-}" == "--smoke" ]]; then log=smoke; fi
"$HOME/.venvs/collector-egostream/bin/python" -u benchmarks/run-hdepic-evidence.py "$@" 2>&1 | tee -a "$HOME/hdepic-e0-e6/$log.log"
