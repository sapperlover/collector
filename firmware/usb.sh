#!/usr/bin/env bash
# USB recovery for this particular XIAO. Never automatically select a ttyACM number.
set -euo pipefail
cd "$(dirname "$0")/.."
port=/dev/serial/by-id/usb-Espressif_USB_JTAG_serial_debug_unit_10:B4:1D:E8:0E:98-if00
tool=${ESPTOOL:-"$HOME/.arduino15/packages/esp32/tools/esptool_py/5.3.0-cn/esptool"}
esp=("$tool" --chip esp32s3 --port "$port" --baud 921600)
check_backup() {
    (cd firmware/backups && sha256sum -c original.sha256 && test "$(stat -c%s original-10b41de80e98.bin)" = 8388608)
}
case ${1:-} in
  verify) check_backup ;;
  restore)
    check_backup
    test -c "$port" || { echo "Connect the original XIAO USB port" >&2; exit 1; }
    "${esp[@]}" write-flash 0x0 firmware/backups/original-10b41de80e98.bin ;;
  install)
    test -c "$port" || { echo "Connect the original XIAO USB port" >&2; exit 1; }
    bash firmware/build.sh
    cd build/power
    "${esp[@]}" write-flash --flash-mode dio --flash-freq 80m --flash-size 8MB \
        0x0 PowerBench.ino.bootloader.bin 0x8000 PowerBench.ino.partitions.bin \
        0xe000 boot_app0.bin 0x10000 PowerBench.ino.bin ;;
  *) echo 'Usage: bash firmware/usb.sh verify|restore|install' >&2; exit 2 ;;
esac
