#!/usr/bin/env bash
set -euo pipefail
umask 077

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/../.." && pwd)"

IDF_VERSION="5.5.4"
WORK_DIR="${POWERBENCH_PM_WORK_DIR:-$REPO_ROOT/build/pm}"
IDF_DIR="${POWERBENCH_PM_IDF_DIR:-$WORK_DIR/src/idf}"
BUILD_DIR="${POWERBENCH_PM_BUILD_DIR:-$WORK_DIR/build}"
VENV_DIR="${POWERBENCH_PM_VENV_DIR:-$WORK_DIR/venv}"
STAGE_DIR="${POWERBENCH_PM_STAGE_DIR:-$WORK_DIR/stage}"
TMP_DIR="$WORK_DIR/tmp"

ARDUINO_CORE_PATH="${ARDUINO_CORE_PATH:-$HOME/.arduino15/packages/esp32/hardware/esp32/3.3.10-cn}"
TOOLCHAIN_BIN="${POWERBENCH_PM_TOOLCHAIN_BIN:-$HOME/.arduino15/packages/esp32/tools/esp-x32/2601-cn/bin}"
COMPONENT_CACHE_ROOT="${ESPRESSIF_COMPONENT_CACHE_DIR:-$HOME/.cache/Espressif/ComponentManager}"

mkdir -p "$WORK_DIR" "$TMP_DIR" "$STAGE_DIR/components"

die() {
  echo "error: $*" >&2
  exit 1
}

fetch_url() {
  local url="$1" dest="$2"
  if [[ -s "$dest" ]]; then
    return
  fi
  echo "downloading $url"
  curl -L --fail --connect-timeout 10 --retry 1 -sS -o "$dest.part" "$url"
  mv "$dest.part" "$dest"
}

find_component() {
  local pattern="$1" override="${2:-}" found
  if [[ -n "$override" ]]; then
    [[ -d "$override" ]] || die "component override not found: $override"
    printf '%s\n' "$override"
    return
  fi
  found="$(find "$COMPONENT_CACHE_ROOT" -maxdepth 3 -type d -name "$pattern" 2>/dev/null | sort | tail -n 1)"
  [[ -n "$found" ]] || die "component matching '$pattern' not found under $COMPONENT_CACHE_ROOT"
  printf '%s\n' "$found"
}

[[ -f "$ARDUINO_CORE_PATH/CMakeLists.txt" ]] || die "Arduino core not found at $ARDUINO_CORE_PATH"
[[ -x "$TOOLCHAIN_BIN/xtensa-esp32s3-elf-gcc" ]] || die "Xtensa compiler not found at $TOOLCHAIN_BIN"

# ESP-IDF 5.5.4 source (61 MB source tarball, not the 1.8 GB full release bundle).
if [[ ! -f "$IDF_DIR/tools/cmake/project.cmake" ]]; then
  mkdir -p "$IDF_DIR"
  IDF_TARBALL="$TMP_DIR/esp-idf-v$IDF_VERSION.tar.gz"
  fetch_url "https://github.com/espressif/esp-idf/archive/refs/tags/v$IDF_VERSION.tar.gz" "$IDF_TARBALL"
  tar -xzf "$IDF_TARBALL" --strip-components=1 -C "$IDF_DIR"
fi

# Only the official submodules needed by ESP32-S3 + Wi-Fi + NimBLE + Arduino.
SUBMODULES=(
  "components/bootloader/subproject/components/micro-ecc/micro-ecc|kmackay/micro-ecc|24c60e243580c7868f4334a1ba3123481fe1aa48"
  "components/mqtt/esp-mqtt|espressif/esp-mqtt|6af4446a48ea7fa54948edc4e62277ed70abb6e1"
  "components/mbedtls/mbedtls|espressif/mbedtls|ffb280bb63c78bfec1e1ab55040671768c85c923"
  "components/lwip/lwip|espressif/esp-lwip|fd432e4ee2cfb7f7f1c7eb7227e0173412e7b84e"
  "components/esp_wifi/lib|espressif/esp32-wifi-lib|b87cce81803b85c3639fb14bac6c24cff6d0fbad"
  "components/esp_phy/lib|espressif/esp-phy-lib|3d57415af6e4c92eff2c4c3463e20a51d7340aba"
  "components/esp_coex/lib|espressif/esp-coex-lib|ee5cd79583c02f23e43e62931ffb55f5a4992d0f"
  "components/bt/host/nimble/nimble|espressif/esp-nimble|5c1a43ca3d205c3d5183e57dedce335fb6a81155"
  "components/bt/controller/lib_esp32c3_family|espressif/esp32c3-bt-lib|ebd6043a8e3c3bbde45ee483895303b9c1229ab5"
  "components/heap/tlsf|espressif/tlsf|2867f6883a12920b1969ff9624c0ab0e4185c2ce"
  "components/spiffs/spiffs|pellepl/spiffs|0dbb3f71c5f6fae3747a9d935372773762baf852"
)

for entry in "${SUBMODULES[@]}"; do
  IFS='|' read -r rel repo sha <<<"$entry"
  dest="$IDF_DIR/$rel"
  if [[ ! -d "$dest" ]] || [[ -z "$(ls -A "$dest" 2>/dev/null)" ]]; then
    tarball="$TMP_DIR/$(basename "$rel")-$sha.tar.gz"
    fetch_url "https://github.com/$repo/archive/$sha.tar.gz" "$tarball"
    mkdir -p "$dest"
    tar -xzf "$tarball" --strip-components=1 -C "$dest"
  fi
done

# Private Python environment for CMake/Kconfig/esptool (no global environment changes).
if [[ ! -x "$VENV_DIR/bin/python" ]]; then
  python3 -m venv "$VENV_DIR"
fi
if ! "$VENV_DIR/bin/python" -c 'import click, serial, cryptography, pyparsing, elftools, kconfiglib, esptool, construct, rich, psutil, future, bitarray, intelhex, packaging, ninja' >/dev/null 2>&1; then
  PIP_CACHE_DIR="$WORK_DIR/pip-cache" "$VENV_DIR/bin/python" -m pip install --quiet --disable-pip-version-check --no-input \
    click pyserial cryptography pyparsing pyelftools esp-idf-kconfig esptool construct rich psutil future bitarray intelhex packaging setuptools ninja
fi

# Stage the local Arduino 3.3.10-cn component using symlinks. The manifest is omitted
# so the component manager never downloads unrelated Arduino dependencies.
ARDUINO_STAGE="$STAGE_DIR/components/arduino"
mkdir -p "$ARDUINO_STAGE"
ln -sfn "$ARDUINO_CORE_PATH/cores" "$ARDUINO_STAGE/cores"
ln -sfn "$ARDUINO_CORE_PATH/libraries" "$ARDUINO_STAGE/libraries"
ln -sfn "$ARDUINO_CORE_PATH/variants" "$ARDUINO_STAGE/variants"
ln -sfn "$ARDUINO_CORE_PATH/Kconfig.projbuild" "$ARDUINO_STAGE/Kconfig.projbuild"
"$VENV_DIR/bin/python" - "$ARDUINO_CORE_PATH/CMakeLists.txt" "$ARDUINO_STAGE/CMakeLists.txt" <<'PY'
import sys

src, dst = sys.argv[1:3]
text = open(src, encoding="utf-8").read()
marker = "idf_component_register("
if marker not in text:
    raise SystemExit(f"unexpected Arduino CMakeLists: missing {marker}")
text = text.replace(marker, "list(APPEND requires mdns esp_pm)\n" + marker, 1)
open(dst, "w", encoding="utf-8").write(text)
PY

# Stage esp32-camera and esp_jpeg from the local component cache. The camera
# component manifest contributes esp_jpeg as a public dependency; reproduce
# that explicitly because the component manager is disabled.
CAMERA_SRC="$(find_component 'espressif__esp32-camera_*' "${POWERBENCH_CAMERA_DIR:-}")"
CAMERA_STAGE="$STAGE_DIR/components/esp32-camera"
if [[ ! -d "$CAMERA_STAGE" ]]; then
  mkdir -p "$CAMERA_STAGE"
  cp -a "$CAMERA_SRC/." "$CAMERA_STAGE/"
fi
"$VENV_DIR/bin/python" - "$CAMERA_SRC/CMakeLists.txt" "$CAMERA_STAGE/CMakeLists.txt" <<'PY'
import sys

src, dst = sys.argv[1:3]
text = open(src, encoding="utf-8").read()
marker = "idf_component_register("
if marker not in text:
    raise SystemExit(f"unexpected camera CMakeLists: missing {marker}")
text = text.replace(marker, "list(APPEND req esp_jpeg)\n" + marker, 1)
open(dst, "w", encoding="utf-8").write(text)
PY

JPEG_SRC="$(find_component 'espressif__esp_jpeg_*' "${POWERBENCH_ESP_JPEG_DIR:-}")"
JPEG_STAGE="$STAGE_DIR/components/esp_jpeg"
if [[ ! -d "$JPEG_STAGE" ]]; then
  mkdir -p "$JPEG_STAGE"
  cp -a "$JPEG_SRC/." "$JPEG_STAGE/"
fi

# ArduinoOTA selects ESPmDNS, which requires the official espressif/mdns component.
MDNS_VERSION="1.16.0"
MDNS_STAGE="$STAGE_DIR/components/mdns"
if [[ ! -f "$MDNS_STAGE/CMakeLists.txt" ]]; then
  mkdir -p "$MDNS_STAGE"
  MDNS_ZIP="$TMP_DIR/espressif__mdns-v$MDNS_VERSION.zip"
  fetch_url "https://components-file.espressif.com/components/espressif/mdns/$MDNS_VERSION/espressif__mdns-v$MDNS_VERSION.zip" "$MDNS_ZIP"
  "$VENV_DIR/bin/python" -m zipfile -e "$MDNS_ZIP" "$MDNS_STAGE"
fi

export IDF_PATH="$IDF_DIR"
export IDF_TARGET="esp32s3"
export IDF_COMPONENT_MANAGER="0"
export PYTHON="$VENV_DIR/bin/python"
export TMPDIR="$TMP_DIR"
export PATH="$VENV_DIR/bin:$TOOLCHAIN_BIN:$PATH"

# IDF only applies sdkconfig.defaults to unset options. Regenerate the
# disposable build config when these project defaults have changed.
if [[ -f "$BUILD_DIR/sdkconfig" && "$SCRIPT_DIR/sdkconfig.defaults" -nt "$BUILD_DIR/sdkconfig" ]]; then
  mv "$BUILD_DIR/sdkconfig" "$BUILD_DIR/sdkconfig.previous"
fi

cmake -S "$SCRIPT_DIR" -B "$BUILD_DIR" -G Ninja \
  -DIDF_TARGET=esp32s3 \
  -DPYTHON="$VENV_DIR/bin/python" \
  -DPYTHON_DEPS_CHECKED=1 \
  -DSDKCONFIG="$BUILD_DIR/sdkconfig" \
  -DSDKCONFIG_DEFAULTS="$SCRIPT_DIR/sdkconfig.defaults" \
  -DPOWERBENCH_IDF_COMPONENTS_DIR="$STAGE_DIR/components" \
  -DPOWERBENCH_SRC_DIR="$REPO_ROOT/firmware/PowerBench" \
  -DCMAKE_EXPORT_COMPILE_COMMANDS=ON

cmake --build "$BUILD_DIR" --parallel 8

SDKCONFIG="$BUILD_DIR/sdkconfig"
required_config=(
  "CONFIG_BOOTLOADER_APP_ROLLBACK_ENABLE=y"
  "CONFIG_PM_ENABLE=y"
  "CONFIG_FREERTOS_USE_TICKLESS_IDLE=y"
  "CONFIG_PM_SLP_IRAM_OPT=y"
  "CONFIG_FREERTOS_IDLE_TIME_BEFORE_SLEEP=3"
  "CONFIG_PM_LIGHT_SLEEP_CALLBACKS=y"
  "CONFIG_ESP_SLEEP_DEBUG=y"
  "CONFIG_LWIP_TCP_SND_BUF_DEFAULT=23040"
  "CONFIG_SPIRAM=y"
  "CONFIG_SPIRAM_MODE_OCT=y"
  "CONFIG_ESPTOOLPY_FLASHMODE_DIO=y"
  "CONFIG_ESPTOOLPY_FLASHSIZE_8MB=y"
  "CONFIG_ARDUINO_VARIANT=\"XIAO_ESP32S3\""
  "CONFIG_ARDUINO_SELECTIVE_COMPILATION=y"
  "CONFIG_FREERTOS_HZ=1000"
  "CONFIG_AUTOSTART_ARDUINO=y"
  "CONFIG_BT_NIMBLE_ENABLED=y"
  "CONFIG_LOG_DEFAULT_LEVEL_ERROR=y"
  "CONFIG_BT_NIMBLE_LOG_LEVEL_ERROR=y"
  "CONFIG_BT_CTRL_MODEM_SLEEP=y"
  "CONFIG_BT_CTRL_MAIN_XTAL_PU_DURING_LIGHT_SLEEP=y"
)
for needle in "${required_config[@]}"; do
  grep -qxF "$needle" "$SDKCONFIG" || die "sdkconfig check failed: $needle"
done

APP_BIN="$BUILD_DIR/PowerBench.bin"
APP_ELF="$BUILD_DIR/PowerBench.elf"
[[ -f "$APP_BIN" ]] || die "missing $APP_BIN"
app_size="$(stat -c%s "$APP_BIN")"
app_limit=3342336
(( app_size <= app_limit )) || die "app image $app_size exceeds default_8MB app partition $app_limit"

NM="$TOOLCHAIN_BIN/xtensa-esp32s3-elf-nm"
"$NM" "$APP_ELF" > "$BUILD_DIR/symbols.txt"
for sym in esp_pm_configure esp_pm_light_sleep_register_cbs esp_pm_impl_waiti esp_wifi_set_sleep_min_active_time; do
  grep -qE " [Tt] $sym$" "$BUILD_DIR/symbols.txt" || die "$sym not linked"
done

echo
echo "PowerBench PM build complete:"
echo "  app:       $APP_BIN ($app_size / $app_limit bytes)"
echo "  elf:       $APP_ELF"
echo "  bootloader: $BUILD_DIR/bootloader/bootloader.bin"
echo "  partitions: $BUILD_DIR/partition_table/partition-table.bin"
echo "  sdkconfig: $SDKCONFIG"
echo "  PM:        CONFIG_PM_ENABLE=y, CONFIG_FREERTOS_USE_TICKLESS_IDLE=y, CONFIG_PM_LIGHT_SLEEP_CALLBACKS=y"
