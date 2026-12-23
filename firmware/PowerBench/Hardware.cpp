#include "Hardware.h"
#include <driver/i2s_pdm.h>
#include <img_converters.h>
#include <driver/pulse_cnt.h>
#include <driver/gpio.h>
#include <soc/gpio_struct.h>
#include <soc/gpio_sig_map.h>
#include <atomic>

static bool running;
static i2s_chan_handle_t mic;

bool cameraOn(int size, int quality, bool continuous, int xclk, int pllDiv, bool gray) {
  if (!psramFound() || running) return false;
  camera_config_t c{};
  // XIAO ESP32-S3 Sense, OV3660 expansion board.
  c.pin_pwdn = c.pin_reset = -1;
  c.pin_xclk = 10;
  c.pin_sccb_sda = 40;
  c.pin_sccb_scl = 39;
  c.pin_d0 = 15; c.pin_d1 = 17; c.pin_d2 = 18; c.pin_d3 = 16;
  c.pin_d4 = 14; c.pin_d5 = 12; c.pin_d6 = 11; c.pin_d7 = 48;
  c.pin_vsync = 38; c.pin_href = 47; c.pin_pclk = 13;
  c.xclk_freq_hz = xclk * 1000000;
  c.ledc_timer = LEDC_TIMER_0;
  c.ledc_channel = LEDC_CHANNEL_0;
  c.pixel_format = gray ? PIXFORMAT_GRAYSCALE : PIXFORMAT_JPEG;
  // Reserve a VGA-sized DMA buffer for the custom 384 square crop.
  c.frame_size = size == 2 ? FRAMESIZE_128X128 : size ? FRAMESIZE_VGA : FRAMESIZE_QVGA;
  c.jpeg_quality = quality;
  c.fb_location = CAMERA_FB_IN_PSRAM;
  c.fb_count = continuous ? 2 : 1;
  c.grab_mode = continuous ? CAMERA_GRAB_LATEST : CAMERA_GRAB_WHEN_EMPTY;
  if (esp_camera_init(&c) != ESP_OK) return false;
  running = true;
  auto s = esp_camera_sensor_get();
  if (!s || s->id.PID != OV3660_PID || s->set_vflip(s, 1) != 0 ||
      (size == 3 && (s->set_framesize(s, FRAMESIZE_320X320) ||
       s->set_reg(s, 0x3808, 0xffff, 384) || s->set_reg(s, 0x380a, 0xffff, 384) ||
       s->get_reg(s, 0x3808, 0xffff) != 384 || s->get_reg(s, 0x380a, 0xffff) != 384)) ||
      (pllDiv != 1 && (!s->set_pll ||
       s->set_pll(s, 0, xclk == 16 ? 24 : 30, pllDiv, 0, 3, 0, 1, xclk == 16 ? 8 : 10)))) {
    cameraOff();
    return false;
  }
  return true;
}

// S3: gate only the XCLK output to the sensor while SCCB standby is asserted.
// Preserve the camera driver's GPIO matrix routing, including output enable.
static uint32_t clockRoute;
bool cameraClock(bool enable) {
  auto &route = GPIO.func_out_sel_cfg[10];
  if (!enable && !clockRoute) {
    if (route.func_sel != CAM_CLK_IDX || gpio_set_level(GPIO_NUM_10, 0) != ESP_OK) return false;
    clockRoute = route.val;
    route.func_sel = SIG_GPIO_OUT_IDX;
    return route.func_sel == SIG_GPIO_OUT_IDX;
  }
  if (enable && clockRoute) {
    route.val = clockRoute;
    clockRoute = 0;
    delayMicroseconds(500);
    return route.func_sel == CAM_CLK_IDX;
  }
  return true;
}

bool cameraStandby(bool standby) {
  sensor_t *s = esp_camera_sensor_get();
  int bit = standby ? 0x40 : 0;
  return running && s && s->set_reg(s, 0x3008, 0x40, bit) == 0 &&
         s->get_reg(s, 0x3008, 0x40) == bit;
}

// Modes 1..3 use identical pre-roll outside the measurement gate. Freeze
// the sensor's own AGC value to avoid rounding it to whole gain steps.
bool prepareExposure(int mode, int &hts, int &vts, int &lines, int &gain16) {
  sensor_t *s = esp_camera_sensor_get();
  if (!s || s->id.PID != OV3660_PID) return false;
  if (mode) {
    for (int i = 0; i < 10; ++i) {
      camera_fb_t *fb = esp_camera_fb_get();
      if (!fb) return false;
      esp_camera_fb_return(fb);
    }
  }
  if (mode >= 2 && s->set_reg(s, 0x3503, 3, 3)) return false;
  if (s->get_reg(s, 0x3503, 3) != (mode >= 2 ? 3 : 0)) return false;
  hts = s->get_reg(s, 0x380c, 0x0fff);
  vts = s->get_reg(s, 0x380e, 0xffff);
  int exposure = s->get_reg(s, 0x3500, 0x0fffff);
  gain16 = s->get_reg(s, 0x350a, 0x03ff);
  if (hts <= 0 || vts <= 0 || exposure < 0 || gain16 < 0) return false;
  lines = exposure >> 4;
  if (mode >= 2 && (!lines || !gain16)) return false;
  if (mode == 3) {
    lines = min(vts, max(1, lines / 2));
    if (s->set_aec_value(s, lines) ||
        s->get_reg(s, 0x3500, 0x0fffff) != (lines << 4)) return false;
  }
  return true;
}

bool cameraOff(bool standby) {
  if (!running) return true;
  bool ok = cameraClock(true) && (!standby || cameraStandby(true));
  running = false;
  if (esp_camera_deinit() != ESP_OK) ok = false;
  // No dedicated PWDN pin. Stop the sensor clock, do not claim rail isolation.
  pinMode(10, OUTPUT);
  digitalWrite(10, LOW);
  return ok;
}

// PM experiments consume mono PCM in 20 ms blocks. Nothing is sent or retained.
// The counters are sampled at the gate edges, excluding radio setup and teardown.
static std::atomic<uint32_t> samples, readErrors, overflows, changing;
static std::atomic<bool> stopReader;
static SemaphoreHandle_t readerDone;

static bool IRAM_ATTR micOverflow(i2s_chan_handle_t, i2s_event_data_t *, void *) {
  overflows.fetch_add(1, std::memory_order_relaxed);
  return false;
}

static void drainMic(void *) {
  int16_t block[320];
  while (!stopReader.load()) {
    size_t bytes = 0;
    esp_err_t err = i2s_channel_read(mic, block, sizeof(block), &bytes, 100);
    if (err != ESP_OK || bytes != sizeof(block)) ++readErrors;
    for (size_t i = 1; i < bytes / sizeof(block[0]); ++i) {
      if (block[i] != block[0]) { ++changing; break; }
    }
    samples += bytes / sizeof(block[0]);
  }
  xSemaphoreGive(readerDone);
  vTaskDelete(nullptr);
}

MicCounts micCounts() {
  return {samples.load(), readErrors.load(), overflows.load(), changing.load()};
}

bool micOn(bool drain) {
  i2s_chan_config_t channel = I2S_CHANNEL_DEFAULT_CONFIG(I2S_NUM_0, I2S_ROLE_MASTER);
  if (drain) channel.dma_frame_num = 320;
  if (i2s_new_channel(&channel, nullptr, &mic) != ESP_OK) return false;
  i2s_pdm_rx_config_t pdm{};
  pdm.clk_cfg = I2S_PDM_RX_CLK_DEFAULT_CONFIG(16000);
  pdm.slot_cfg = I2S_PDM_RX_SLOT_DEFAULT_CONFIG(I2S_DATA_BIT_WIDTH_16BIT, I2S_SLOT_MODE_MONO);
  pdm.gpio_cfg.clk = GPIO_NUM_42;
  pdm.gpio_cfg.din = GPIO_NUM_41;
  if (i2s_channel_init_pdm_rx_mode(mic, &pdm) != ESP_OK) return false;
  if (drain) {
    i2s_event_callbacks_t callbacks{};
    callbacks.on_recv_q_ovf = micOverflow;
    if (i2s_channel_register_event_callback(mic, &callbacks, nullptr) != ESP_OK) return false;
  }
  if (i2s_channel_enable(mic) != ESP_OK) return false;
  if (!drain) return true;
  stopReader = false;
  readerDone = xSemaphoreCreateBinary();
  if (!readerDone) return false;
  if (xTaskCreate(drainMic, "mic_rx", 3072, nullptr, 4, nullptr) != pdPASS) {
    vSemaphoreDelete(readerDone);
    readerDone = nullptr;
    return false;
  }
  return true;
}

void micOff() {
  if (readerDone) {
    stopReader = true;
    xSemaphoreTake(readerDone, portMAX_DELAY);
    vSemaphoreDelete(readerDone);
    readerDone = nullptr;
  }
  if (mic) {
    i2s_channel_disable(mic);
    i2s_del_channel(mic);
    mic = nullptr;
  }
}

// B11 compares a 1/8-scale luminance thumbnail against the last selected frame.
static uint16_t *thumb;
static uint8_t *reference;
static bool haveReference;

bool prepareSelector(bool vga) {
  size_t n = vga ? 80 * 60 : 40 * 30;
  thumb = (uint16_t *)ps_malloc(n * 2);
  reference = (uint8_t *)ps_malloc(n);
  return thumb && reference;
}

int frameChange(camera_fb_t *frame, int threshold) {
  if (frame->width > 640 || frame->height > 480 ||
      !jpg2rgb565(frame->buf, frame->len, (uint8_t *)thumb, JPG_SCALE_8X)) return -1;
  size_t n = frame->width * frame->height / 64;
  auto gray = [](uint16_t p) {
    return (uint8_t)((((p >> 11) * 8) * 2 + ((p >> 5) & 63) * 20 + (p & 31) * 8) / 8);
  };
  uint32_t diff = 0;
  if (haveReference) {
    for (size_t i = 0; i < n; ++i) diff += abs((int)gray(thumb[i]) - reference[i]);
    if (diff < threshold * n) return 0;
  }
  for (size_t i = 0; i < n; ++i) reference[i] = gray(thumb[i]);
  haveReference = true;
  return 1;
}

// One continuous run per boot. PCNT observes VSYNC even when BLE/TCP stalls
// the consumer. Count hardware pulses separately from buffers read and sent.
static pcnt_unit_handle_t vsyncUnit;
bool prepareTiming(int milliFps, int xclk, int pllDiv, int &hts, int &vts) {
  sensor_t *s = esp_camera_sensor_get();
  if (!s || s->id.PID != OV3660_PID) return false;
  hts = s->get_reg(s, 0x380c, 0x0fff);
  vts = s->get_reg(s, 0x380e, 0xffff);
  if (hts <= 0 || vts <= 0) return false;
  if (milliFps) {
    int64_t divisor = (int64_t)hts * milliFps;
    // Match esp32-camera's OV3660 JPEG PLL, including its 16 MHz special case.
    int64_t sysMilliHz = (int64_t)xclk * 1000000000 * (xclk == 16 ? 24 : 30) / (12 * pllDiv);
    int target = (sysMilliHz + divisor / 2) / divisor;
    if (target < vts || target > 65535 ||
        s->set_reg(s, 0x380e, 0xffff, target) != 0 ||
        s->get_reg(s, 0x380e, 0xffff) != target) return false;
    vts = target;
  }
  pcnt_unit_config_t unit{};
  unit.low_limit = -30000;
  unit.high_limit = 30000;
  unit.flags.accum_count = 1;
  pcnt_chan_config_t input{};
  input.edge_gpio_num = 38;
  input.level_gpio_num = -1;
  pcnt_channel_handle_t chan;
  return pcnt_new_unit(&unit, &vsyncUnit) == ESP_OK &&
         pcnt_new_channel(vsyncUnit, &input, &chan) == ESP_OK &&
         pcnt_channel_set_edge_action(chan, PCNT_CHANNEL_EDGE_ACTION_INCREASE,
                                      PCNT_CHANNEL_EDGE_ACTION_HOLD) == ESP_OK &&
         pcnt_unit_add_watch_point(vsyncUnit, 30000) == ESP_OK &&
         pcnt_unit_enable(vsyncUnit) == ESP_OK;
}

bool beginCounting() {
  return pcnt_unit_clear_count(vsyncUnit) == ESP_OK && pcnt_unit_start(vsyncUnit) == ESP_OK;
}

int endCounting() {
  int count = 0;
  if (pcnt_unit_stop(vsyncUnit) != ESP_OK ||
      pcnt_unit_get_count(vsyncUnit, &count) != ESP_OK) return -1;
  return count;
}
