if(NOT DEFINED POWERBENCH_SRC_DIR)
  get_filename_component(POWERBENCH_SRC_DIR "${CMAKE_CURRENT_LIST_DIR}/../../PowerBench" ABSOLUTE)
endif()

idf_component_register(
  SRCS
    "${POWERBENCH_SRC_DIR}/Bench.cpp"
    "${POWERBENCH_SRC_DIR}/BenchBle.cpp"
    "${POWERBENCH_SRC_DIR}/SparseFlow.cpp"
    "${POWERBENCH_SRC_DIR}/Hardware.cpp"
  PRIV_INCLUDE_DIRS "${POWERBENCH_SRC_DIR}"
  REQUIRES arduino esp32-camera esp_jpeg
  PRIV_REQUIRES bt esp_pm esp_wifi esp_timer app_update lwip esp_hw_support soc driver)

# NimBLE creates the controller config internally. Intercept that one call
# so the S3 experiment can select channel assessment before BLE starts.
if(CONFIG_IDF_TARGET_ESP32S3 AND CONFIG_BT_CTRL_CHAN_ASS_EN)
  target_compile_definitions(${COMPONENT_LIB} PRIVATE BENCH_BLE_ASSESS=1)
  target_link_options(${COMPONENT_LIB} INTERFACE "-Wl,--wrap=esp_bt_controller_init")
endif()
