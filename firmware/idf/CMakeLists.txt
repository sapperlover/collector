cmake_minimum_required(VERSION 3.16)

set(POWERBENCH_IDF_COMPONENTS_DIR "" CACHE PATH "Directory containing staged Arduino/camera components")
if(POWERBENCH_IDF_COMPONENTS_DIR)
  list(APPEND EXTRA_COMPONENT_DIRS "${POWERBENCH_IDF_COMPONENTS_DIR}")
endif()

include($ENV{IDF_PATH}/tools/cmake/project.cmake)
idf_build_set_property(MINIMAL_BUILD ON)
project(PowerBench)

# Match the Arduino IDE XIAO_ESP32S3 board options (8 MB flash, OPI PSRAM, HWCDC).
if(TARGET __idf_arduino)
  target_compile_definitions(__idf_arduino PUBLIC
    F_CPU=240000000L
    ARDUINO_XIAO_ESP32S3
    BOARD_HAS_PSRAM
    ARDUINO_USB_MODE=1
    ARDUINO_USB_CDC_ON_BOOT=1
    ARDUINO_USB_MSC_ON_BOOT=0
    ARDUINO_USB_DFU_ON_BOOT=0
    ARDUINO_RUNNING_CORE=1
    ARDUINO_EVENT_RUNNING_CORE=1
    ARDUINO_PARTITION_default_8MB
    CORE_DEBUG_LEVEL=0
    ARDUINO_HOST_OS="linux"
    ESP32=ESP32)
endif()
