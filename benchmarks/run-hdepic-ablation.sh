#!/usr/bin/env bash
set -euo pipefail
cd "$HOME/esp32sense/collector"
dest="$HOME/hdepic-14"
for option in "$@"; do
    if [[ "$option" == --full ]]; then dest="$HOME/hdepic-ablation"; fi
done
mkdir -p "$dest"
"$HOME/.venvs/collector-egostream/bin/python" -u benchmarks/run-hdepic-ablation.py "$@" 2>&1 | tee -a "$dest/run.log"
