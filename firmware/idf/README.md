# PowerBench automatic light-sleep build path

This is an optional, independent ESP-IDF 5.5.4 + Arduino-as-component build for
`firmware/PowerBench` on the Seeed XIAO ESP32-S3 (8 MB flash, OPI PSRAM). It does
not modify or replace the existing Arduino build under `build/power*`.

## Build

```bash
bash firmware/build.sh
bash firmware/idf/build.sh
.venv/bin/python -m power_benchmark ota --pm-build
.venv/bin/python -m power_benchmark status
```

The first command prepares the standard image and reference partition table.
The second builds the PM image under `build/pm/` by default. Only the OTA command
deploys it. It compares both partition tables and checks the new slot and
`pm_available` after reboot. Use plain `ota` for the standard Arduino image.

- ESP-IDF v5.5.4 source and the minimal official submodules needed for ESP32-S3,
  Wi-Fi, NimBLE, mbedTLS, LwIP and Arduino (the source tarball is ~61 MB; the
  1.8 GB full release archive is not downloaded).
- A private Python venv (`build/pm/venv`) with CMake/Kconfig/esptool/Ninja; no
  global environment changes are made.
- Staged symlinks to the local Arduino 3.3.10-cn core/libraries, plus the cached
  `espressif/esp32-camera` 2.1.4 and `espressif/esp_jpeg` 1.3.1 components.
- The official `espressif/mdns` 1.16.0 component, selected by ArduinoOTA/ESPmDNS.
- Build output in `build/pm/build/`.

`firmware/PowerBench/secrets.h` is never read by the script itself; the compiler
includes it from the original sketch directory during the build.

## Configuration

`sdkconfig.defaults` enables:

- `CONFIG_PM_ENABLE=y` and `CONFIG_FREERTOS_USE_TICKLESS_IDLE=y` (automatic light
  sleep), with `CONFIG_PM_LIGHT_SLEEP_CALLBACKS=y` for the optional counters in
  `Bench.cpp`.
- Revision 8 sets `CONFIG_PM_SLP_IRAM_OPT=y` and lowers the tickless idle
  threshold to 3 ticks at 1 kHz. In the pinned S3 SDK this reduces the initial
  wake overhead estimate from 8628 to 382 µs. A 15 ms BLE link can then fit
  system sleep between controller events. Check `sleep_us`, `rejected` and
  `reject_code` (258 means the remaining duration was too short).
- `CONFIG_BT_CTRL_MODEM_SLEEP=y` and
  `CONFIG_BT_CTRL_MAIN_XTAL_PU_DURING_LIGHT_SLEEP=y`. The controller can use
  modem sleep between sends. System light sleep can still be rejected during
  BLE connections. Inspect `sleep_us` and `rejected` in the device result.
- 8 MB flash (DIO, 80 MHz), 8 MB OPI PSRAM (80 MHz), 240 MHz CPU, and the
  `default_8MB` OTA partition layout from `partitions.csv`.
- Arduino `XIAO_ESP32S3` variant with only the libraries used by PowerBench
  (WiFi, Network, WebServer, BLE, ArduinoOTA, Update, Hash, ESPmDNS, FS) plus
  camera support.

Only cases requesting `--auto-sleep` call `esp_pm_configure()` with
`light_sleep_enable = true`. The callback checks the IDF 5.5.4 debug sleep
context to exclude rejected requests. The elapsed time includes entry and exit.
This build uses the private IDF sleep context API. Check it before changing IDF.

Revision 8 also uses the private `esp_wifi_set_sleep_min_active_time` setter
on this specific S3 IDF build, in microseconds as in `esp_wifi/src/wifi_init.c`.
The command takes milliseconds and is applied after PM configuration. Zero
leaves the default intact. A reboot after each case resets this setting.
There is no getter. The reported value is the request, and the actual active
period depends on traffic. Check `active_available` before using this option.

## Outputs and checks

The build script verifies the generated `sdkconfig`, confirms the app image fits
the `default_8MB` OTA slot, and checks the ELF for `esp_pm_configure`,
`esp_pm_light_sleep_register_cbs`, and `esp_pm_impl_waiti`.

The script never flashes or connects to a board.
