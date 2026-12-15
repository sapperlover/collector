#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
umask 077
cli=${ARDUINO_CLI:-$(command -v arduino-cli || echo ../openglass-native/tools/arduino-cli)}
dir=firmware/PowerBench
if [[ ! -f $dir/secrets.h ]]; then
    wifi=${WIFI_HEADER:-../OpenGlass/CameraWebServer_PDM_Audio/wifi_config.h}
    [[ -f $wifi ]] || { echo "Set WIFI_HEADER to a local wifi_config.h" >&2; exit 1; }
    python3 - "$wifi" "$dir/secrets.h" <<'PY'
from pathlib import Path
import sys, secrets
wifi=Path(sys.argv[1]).read_text()
if not all(k in wifi for k in ('OPENGLASS_WIFI_SSID', 'OPENGLASS_WIFI_PASSWORD')):
    sys.exit('Missing OPENGLASS_WIFI_SSID or OPENGLASS_WIFI_PASSWORD')
with open(sys.argv[2], 'x') as out:
    out.write(wifi+'\n')
    for key in ('BENCH_TOKEN','OTA_PASSWORD'):
        out.write(f'#define {key} "{secrets.token_hex(24)}"\n')
PY
fi
mkdir -p build/power
"$cli" compile --jobs 6 --fqbn esp32:esp32:XIAO_ESP32S3:PSRAM=opi,USBMode=hwcdc,CDCOnBoot=default,PartitionScheme=default_8MB \
    --build-path "$PWD/build/power" "$dir"
