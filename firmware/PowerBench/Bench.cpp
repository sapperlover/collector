#include <Arduino.h>
#include <ArduinoOTA.h>
#include <WebServer.h>
#include <WiFi.h>
#include <esp_sleep.h>
#include <esp_wifi.h>
#include <esp_timer.h>
#include <esp_ota_ops.h>
#include <esp_pm.h>
#if CONFIG_ESP_SLEEP_DEBUG
#include <esp_private/esp_sleep_internal.h>
#include <soc/rtc_cntl_reg.h>
#endif
#if CONFIG_PM_ENABLE && CONFIG_ESP_SLEEP_DEBUG && CONFIG_IDF_TARGET_ESP32S3 && ESP_IDF_VERSION == ESP_IDF_VERSION_VAL(5, 5, 4)
#include <esp_private/wifi.h>
#define BENCH_WIFI_TIMING 1
#else
#define BENCH_WIFI_TIMING 0
#endif
#include <sys/time.h>
#include <lwip/sockets.h>

#include "Hardware.h"
#include "JpegRing.h"
#include "BenchBle.h"
#include "SparseFlow.h"
#include "secrets.h"

namespace {
WebServer api(80);
NetworkClient sink;
bool pending, maintenance;
uint32_t maintenanceEnd;
constexpr unsigned version = 1;
enum Work { Full, Standby, Connected, BleIdle, PmIdle };
enum Payload { Jpeg, Gray, Flow, Dummy512, Dummy1024 };
constexpr int maxDepth = 16;

struct Run {
  int mode, seconds, period, mic, powerSave, tx, vga, quality, threshold, port;
  uint32_t id, peer;
  int64_t start, finish, next;
  uint32_t captured, sent, errors, cycles, missed;
  uint64_t bytes;
  bool resume;
  char failure[40];
  uint32_t cutoff, budgetSkipped, sleeps, ackErrors;
  int cpu, idle, sensor, kbps, off, hts, vts, vsync;
  uint32_t gateMs, idleMs, alignMs;
  int xclk, pllDiv, listen, gap, interval, fixed;
  BleConfig ble;
  BleStats link;
  uint32_t sendMs, maxSendMs, stale, activeMs;
  int pipe, pull, phy;
  uint32_t queueDrops, queuePeak, queueWaitMs, connections;
  int work, payload, depth, gate, autoSleep;
  uint32_t oversize, flows, validVectors, maxFlowUs, rejected;
  uint64_t flowUs, sleepUs;
  int active, batch, group, rssiStart, rssiEnd, rejectCode;
  uint32_t bursts, rejectMask, triggers;
  uint32_t minCaptureGap, maxCaptureGap;
  int waitLow, exposure, cache, stride, replay, lines, gain16;
  uint32_t lowStarts, lowEnds, waitMaxUs, longWait[3];
  uint64_t waitUs, dmaUs, captureBytes, cacheUs;
  uint32_t cached, cacheUsed, oldest, cacheMiss, replayed;
  int apb;
  MicCounts audio;
};
// All experiments return via timer wake. No experiment writes NVS.
RTC_DATA_ATTR Run run;

// Only advertise automatic sleep on SDKs which actually implement it.
#if CONFIG_PM_ENABLE && CONFIG_FREERTOS_USE_TICKLESS_IDLE && CONFIG_PM_LIGHT_SLEEP_CALLBACKS && CONFIG_ESP_SLEEP_DEBUG
constexpr bool pmAvailable = true;
esp_pm_lock_handle_t cpuLock;
esp_sleep_context_t sleepContext{};
esp_err_t IRAM_ATTR slept(int64_t us, void *) {
  // IDF also invokes exit_cb after a rejected request. Count only real wakes.
  if (us > 0) {
    if (sleepContext.sleep_request_result == ESP_OK) {
      ++run.sleeps;
      run.sleepUs += us;
    } else {
      ++run.rejected;
      run.rejectCode = sleepContext.sleep_request_result;
      run.triggers = sleepContext.wakeup_triggers;
      if (run.rejectCode == ESP_ERR_SLEEP_REJECT)
        run.rejectMask |= REG_READ(RTC_CNTL_SLP_REJECT_CAUSE_REG);
    }
    sleepContext.sleep_request_result = ESP_FAIL;
  }
  return ESP_OK;
}
bool startPm() {
  esp_pm_config_t cfg{};
  cfg.max_freq_mhz = run.cpu;
  cfg.min_freq_mhz = run.idle;
  cfg.light_sleep_enable = true;
  if (esp_pm_lock_create(ESP_PM_CPU_FREQ_MAX, 0, "capture", &cpuLock) != ESP_OK ||
      esp_pm_lock_acquire(cpuLock) != ESP_OK || esp_pm_configure(&cfg) != ESP_OK) return false;
  // Match the default PDM RX driver's lock without enabling I2S. Like
  // cpuLock this lives until the post-run reset, outside the measured gate.
  if (run.apb) {
    esp_pm_lock_handle_t ref;
    if (esp_pm_lock_create(ESP_PM_APB_FREQ_MAX, 0, "mic_ref", &ref) != ESP_OK ||
        esp_pm_lock_acquire(ref) != ESP_OK) return false;
  }
  sleepContext.sleep_request_result = ESP_FAIL;
  esp_sleep_set_sleep_context(&sleepContext);
  esp_pm_sleep_cbs_register_config_t cb{};
  cb.exit_cb = slept;
  if (esp_pm_light_sleep_register_cbs(&cb) != ESP_OK) return false;
  return true;
}
#else
constexpr bool pmAvailable = false;
bool startPm() { return false; }
#endif

bool bleMode() { return run.mode == 3 || run.mode == 10 || run.mode == 12 || run.mode == 16; }
bool framePaced() {
  return (run.mode == 7 || run.mode == 12) && run.sensor * (int64_t)run.period == 1000000LL;
}
bool wakeMode() { return run.mode == 9 || run.mode == 14; }
bool wifiData() { return (run.mode >= 6 && run.mode <= 9) || run.mode == 11 || run.mode == 14; }
bool wifiMode() { return run.mode == 2 || run.mode == 5 || wifiData(); }
bool continuous() { return (run.mode >= 4 && run.mode <= 7) || run.mode == 11 || run.mode == 12 || run.mode == 16; }
int64_t nowMs() {
  timeval t;
  gettimeofday(&t, nullptr);
  return t.tv_sec * 1000LL + t.tv_usec / 1000;
}
bool clockMHz(int mhz) {
#if CONFIG_PM_ENABLE && CONFIG_FREERTOS_USE_TICKLESS_IDLE && CONFIG_PM_LIGHT_SLEEP_CALLBACKS && CONFIG_ESP_SLEEP_DEBUG
  if (run.autoSleep && cpuLock)
    return (mhz == run.cpu ? esp_pm_lock_acquire(cpuLock) : esp_pm_lock_release(cpuLock)) == ESP_OK;
#endif
  return setCpuFrequencyMhz(mhz) && getCpuFrequencyMhz() == (uint32_t)mhz;
}
// Keep CPU_MAX held to inhibit sleep while XCLK/DMA are active. RTOS
// tasks also hold CPU_MAX when scheduled, so cap the PM policy itself.
bool waitClock(bool enter) {
#if CONFIG_PM_ENABLE && CONFIG_FREERTOS_USE_TICKLESS_IDLE && CONFIG_PM_LIGHT_SLEEP_CALLBACKS && CONFIG_ESP_SLEEP_DEBUG
  if (!enter) run.lowEnds += getCpuFrequencyMhz() == 80;
  esp_pm_config_t cfg{};
  cfg.max_freq_mhz = enter ? 80 : run.cpu;
  cfg.min_freq_mhz = run.idle;
  cfg.light_sleep_enable = true;
  if (esp_pm_configure(&cfg) != ESP_OK || getCpuFrequencyMhz() != (uint32_t)cfg.max_freq_mhz)
    return false;
  if (enter) ++run.lowStarts;
  return true;
#else
  return false;
#endif
}
void waitUntil(int64_t when) {
  while (true) {
    int64_t left = when - nowMs();
    if (left <= 0) return;
    // Let tickless idle cover the entire inter-frame gap. The WiFi and BLE
    // controllers schedule their own earlier wake-ups as needed.
    delay(run.autoSleep ? left : min<int64_t>(left, 50));
  }
}
bool wifiSettings() {
  wifi_ps_type_t ps = run.powerSave == 2 ? WIFI_PS_MAX_MODEM :
                      run.powerSave ? WIFI_PS_MIN_MODEM : WIFI_PS_NONE;
  wifi_ps_type_t actual;
  return WiFi.setSleep(ps) && esp_wifi_get_ps(&actual) == ESP_OK && actual == ps &&
         WiFi.setTxPower((wifi_power_t)run.tx);
}

// Rejoin before the gate to negotiate the listen interval. RAM-only WiFi config.
bool setListenInterval() {
  wifi_config_t cfg{};
  WiFi.setAutoReconnect(false);
  if (esp_wifi_get_config(WIFI_IF_STA, &cfg) != ESP_OK ||
      !WiFi.disconnect(false, false, 1000)) return false;
  cfg.sta.listen_interval = run.listen;
  if (esp_wifi_set_config(WIFI_IF_STA, &cfg) != ESP_OK ||
      esp_wifi_connect() != ESP_OK) return false;
  while (!WiFi.isConnected() && nowMs() < run.start) delay(25);
  return WiFi.isConnected() && esp_wifi_get_config(WIFI_IF_STA, &cfg) == ESP_OK &&
         cfg.sta.listen_interval == run.listen;
}
void connectWifi() {
  WiFi.persistent(false);
  WiFi.mode(WIFI_STA);
  WiFi.begin(OPENGLASS_WIFI_SSID, OPENGLASS_WIFI_PASSWORD);
}
bool sendBytes(const uint8_t *p, size_t n, int64_t until);

// An ordered control marker requests a receiver ACK without closing TCP.
bool confirmBurst(int64_t until) {
  uint32_t marker[] = {run.id, 0, 0};
  bool queued = sendBytes((uint8_t *)marker, sizeof(marker), until);
  while (queued && !sink.available() && nowMs() < until) delay(2);
  if (queued && sink.read() == 0x06) return true;
  ++run.ackErrors;
  return false;
}

void stopWifi() {
  if (sink.connected() && run.powerSave != 3) confirmBurst(nowMs() + 1600);
  sink.stop();
  if (WiFi.getMode() != WIFI_OFF) WiFi.mode(WIFI_OFF);
}
[[noreturn]] void sleepUntil(int64_t when) {
  int64_t left = when - nowMs();
  esp_sleep_enable_timer_wakeup((left > 10 ? left : 10) * 1000ULL);
  esp_deep_sleep_start();
}
void joinSender();
MicCounts audioStart;
bool audioGate;
[[noreturn]] void finish(const char *error = nullptr) {
  if (audioGate) {
    MicCounts end = micCounts();
    run.audio = {end.samples - audioStart.samples, end.errors - audioStart.errors,
                 end.overflows - audioStart.overflows, end.changing - audioStart.changing};
  }
  joinSender();
  if (error) strlcpy(run.failure, error, sizeof(run.failure));
  run.resume = false;
  if (!cameraOff(run.off == 3) && !error) strlcpy(run.failure, "camera_stop", sizeof(run.failure));
  micOff();
  if (bleMode()) {
    benchBleStats(run.link);
    benchBleEnd();
  }
  stopWifi();
  sleepUntil(nowMs() + 200);
}

bool sendBytes(const uint8_t *p, size_t n, int64_t until) {
  int fd = sink.fd();
  if (fd < 0) return false;
  while (n && nowMs() < until) {
    int done = send(fd, p, n, MSG_DONTWAIT);
    if (done > 0) { p += done; n -= done; }
    else if (done < 0 && (errno == EAGAIN || errno == EWOULDBLOCK)) delay(2);
    else return false;
  }
  return !n;
}
bool connectSink(int64_t until) {
  int64_t left = until - nowMs();
  if (left <= 0) return false;
  if (!sink.connected()) {
    if (run.pull) return false;
    if (!sink.connect(IPAddress(run.peer), run.port, left > 2000 ? 2000 : left)) return false;
    sink.setNoDelay(true);
    ++run.connections;
  }
  return true;
}
// In pull mode the PC establishes the stream during preparation. Accept only
// the control peer with the same run ID, and close the listener before START.
bool acceptSink() {
  NetworkServer server(run.port, 1);
  server.begin();
  while (server && nowMs() < run.start) {
    NetworkClient client = server.accept();
    if (!client) { delay(10); continue; }
    if ((uint32_t)client.remoteIP() == run.peer) {
      int64_t deadline = min(run.start, nowMs() + 500);
      while (client.available() < 4 && nowMs() < deadline) delay(2);
      uint32_t id;
      if (client.available() >= 4 && client.read((uint8_t *)&id, 4) == 4 && id == run.id) {
        sink = client;
        sink.setNoDelay(true);
        ++run.connections;
        return true;
      }
    }
    client.stop();
  }
  return false;
}
bool wifiFrame(camera_fb_t *frame, uint32_t seq, int64_t until) {
  if (!connectSink(until)) return false;
  // ESP32-S3 is little endian. One run id per frame, even across B9 reboots.
  uint32_t header[] = {run.id, seq, (uint32_t)frame->len};
  if (run.pipe) {
    // Sender slots reserve the prefix so TCP gets a single contiguous write.
    uint8_t *start = frame->buf - sizeof(header);
    memcpy(start, header, sizeof(header));
    if (sendBytes(start, frame->len + sizeof(header), until)) return true;
    sink.stop();
    return false;
  }
  if (sendBytes((uint8_t *)header, sizeof(header), until) &&
      sendBytes(frame->buf, frame->len, until)) return true;
  sink.stop();  // A partial frame must never prefix the next one.
  return false;
}

bool sendWifi(camera_fb_t *frame, uint32_t seq, int64_t until) {
  if (run.powerSave != 3) return wifiFrame(frame, seq, until + (run.pipe ? 0 : 150));
  if (!WiFi.setSleep(WIFI_PS_NONE)) return false;
  bool delivered = wifiFrame(frame, seq, until) && confirmBurst(until);
  // Drop late ACKs with this socket so the next burst cannot consume them.
  if (!delivered) sink.stop();
  return WiFi.setSleep(WIFI_PS_MIN_MODEM) && delivered;
}

// The producer owns the camera and CPU clock. Only the worker touches the
// transport and transmission counters until joinSender() completes.
constexpr size_t maxJpeg = 128 * 1024;
struct Packet {
  camera_fb_t frame;
  uint32_t seq, queued;
} slots[maxDepth];
QueueHandle_t readyQ, freeQ;
SemaphoreHandle_t returned, joined;
bool senderLive;
uint32_t workerErrors, workerCutoff;
// Only the producer accesses staged slots. They can stay in PSRAM while
// asleep. The worker sees only complete batches or the final short batch.
Packet *staged[maxDepth];
int stagedCount;
JpegRing history;
constexpr uint32_t replayFlag = 1UL << 31;

void flushBatch() {
  if (!stagedCount) return;
  ++run.bursts;
  for (int i = 0; i < stagedCount; ++i)
    xQueueSend(readyQ, &staged[i], portMAX_DELAY);
  stagedCount = 0;
}

void transmit(camera_fb_t *fb, uint32_t seq, int64_t until, uint32_t &errors, uint32_t &cutoff) {
  int64_t left = until - nowMs();
  uint32_t before = millis();
  bool ok = left > 0 && (bleMode()
      ? benchBleSend(fb->buf, fb->len, seq, millis() + (uint32_t)left)
      : sendWifi(fb, seq, until));
  uint32_t elapsed = millis() - before;
  run.sendMs += elapsed;
  run.maxSendMs = max(run.maxSendMs, elapsed);
  if (ok) { ++run.sent; run.bytes += fb->len; }
  else if (nowMs() >= until) ++cutoff;
  else ++errors;
}

void senderTask(void *) {
  Packet *packet;
  while (xQueueReceive(readyQ, &packet, portMAX_DELAY) == pdTRUE && packet) {
    run.queueWaitMs = max(run.queueWaitMs, (uint32_t)(millis() - packet->queued));
    transmit(&packet->frame, packet->seq, run.finish, workerErrors, workerCutoff);
    xQueueSend(freeQ, &packet, portMAX_DELAY);
    xSemaphoreGive(returned);
  }
  xSemaphoreGive(joined);
  vTaskDelete(nullptr);
}

bool startSender() {
  readyQ = xQueueCreate(run.depth, sizeof(Packet *));
  freeQ = xQueueCreate(run.depth, sizeof(Packet *));
  joined = xSemaphoreCreateBinary();
  returned = xSemaphoreCreateBinary();
  if (!readyQ || !freeQ || !joined || !returned) return false;
  for (int i = 0; i < run.depth; ++i) {
    auto &slot = slots[i];
    auto storage = (uint8_t *)ps_malloc((run.payload ? 1024 : maxJpeg) + 12);
    if (!storage) return false;
    slot.frame.buf = storage + 12;
    Packet *packet = &slot;
    xQueueSend(freeQ, &packet, 0);
  }
  senderLive = xTaskCreate(senderTask, "jpeg_tx", 6144, nullptr, 2, nullptr) == pdPASS;
  return senderLive;
}

void joinSender() {
  if (!senderLive) return;
  flushBatch();
  Packet *stop = nullptr;
  xQueueSend(readyQ, &stop, portMAX_DELAY);
  xSemaphoreTake(joined, portMAX_DELAY);
  senderLive = false;
  run.errors += workerErrors;
  run.cutoff += workerCutoff;
  // Each experiment terminates in timer sleep, which releases the pool.
}

void stage(Packet *packet, uint32_t seq) {
  packet->seq = seq;
  packet->queued = millis();
  run.queuePeak = max(run.queuePeak, (uint32_t)(run.depth - uxQueueMessagesWaiting(freeQ)));
  staged[stagedCount++] = packet;
  if (!run.replay && stagedCount == run.batch) flushBatch();
}

void enqueue(camera_fb_t *fb) {
  Packet *packet;
  if (!run.fixed && fb->len > (run.payload ? 1024 : maxJpeg)) { ++run.oversize; return; }
  if (xQueueReceive(freeQ, &packet, 0) != pdTRUE) {
    ++run.queueDrops;
    return;
  }
  if (run.fixed) {
    // Keep acquisition unchanged; replace only the transmitted bytes.
    packet->frame.len = run.fixed;
    memset(packet->frame.buf, run.captured & 255, run.fixed);
  } else {
    memcpy(packet->frame.buf, fb->buf, fb->len);
    packet->frame.len = fb->len;
  }
  stage(packet, run.captured);
  if (!run.replay) return;
  // Send live first, then fill the previous interval's holes, excluding
  // both already-sent keyframes. Copy before releasing to the TX worker.
  if ((run.captured / run.stride) % run.replay == 0) {
    for (uint32_t seq = run.captured - 2 * run.stride + 1; seq < run.captured - run.stride; ++seq) {
      if (xQueueReceive(freeQ, &packet, 0) != pdTRUE) { ++run.queueDrops; continue; }
      if (!history.read(seq, packet->frame.buf, maxJpeg, packet->frame.len)) {
        ++run.cacheMiss;
        xQueueSend(freeQ, &packet, 0);
        continue;
      }
      stage(packet, replayFlag | seq);
      ++run.replayed;
    }
  }
  flushBatch();
}

// A pair of successive gray frames yields one motion packet. Never fabricate
// a field for the first frame. Dummy controls use the same N-1 schedule.
uint8_t *previous;
int8_t vectorData[1024];
bool motionPacket(camera_fb_t *fb, camera_fb_t &out) {
  if (fb->format != PIXFORMAT_GRAYSCALE || fb->width != 128 || fb->height != 128 ||
      fb->len != 128 * 128) {
    esp_camera_fb_return(fb);
    finish("bad_gray_frame");
  }
  if (run.payload == Flow && run.captured > 1) {
    int64_t begin = esp_timer_get_time();
    int valid = sparseFlow128(previous, fb->buf, vectorData);
    uint32_t us = esp_timer_get_time() - begin;
    run.flowUs += us;
    run.maxFlowUs = max(run.maxFlowUs, us);
    ++run.flows;
    run.validVectors += valid;
  }
  memcpy(previous, fb->buf, fb->len);
  if (run.payload == Gray) return false;
  out.buf = (uint8_t *)vectorData;
  out.len = run.payload == Dummy1024 ? 1024 : 512;
  return run.captured > 1;
}

void grab(bool sendIt, int64_t until) {
  bool retain = run.off == 3;
  int64_t resumeUs = esp_timer_get_time();
  if (run.gate && !cameraClock(true)) finish("clock_resume");
  if (retain && !cameraStandby(false)) finish("camera_resume");
  if (run.waitLow && !waitClock(true)) finish("wait_clock");
  int64_t waitStart = esp_timer_get_time();
  camera_fb_t *fb = esp_camera_fb_get();
  // First DMA buffer timestamp is since boot. Reject stale queued images.
  while (retain && fb && fb->timestamp.tv_sec * 1000000LL + fb->timestamp.tv_usec < resumeUs) {
    ++run.stale;
    esp_camera_fb_return(fb);
    fb = nowMs() < until ? esp_camera_fb_get() : nullptr;
  }
  int64_t ready = esp_timer_get_time();
  if (run.waitLow && !waitClock(false)) finish("restore_clock");
  if (retain) {
    bool stopped = cameraStandby(true) && (!run.gate || cameraClock(false));
    run.activeMs += (esp_timer_get_time() - resumeUs) / 1000;
    if (!stopped) {
      if (fb) esp_camera_fb_return(fb);
      finish("camera_standby");
    }
  }
  if (!fb) { ++run.errors; return; }
  if (nowMs() >= until) { esp_camera_fb_return(fb); return; }
  if (retain) {
    static uint32_t lastCapture;
    uint32_t current = millis();
    if (run.captured) {
      uint32_t gap = current - lastCapture;
      if (run.captured == 1 || gap < run.minCaptureGap) run.minCaptureGap = gap;
      run.maxCaptureGap = max(run.maxCaptureGap, gap);
    }
    lastCapture = current;
  }
  ++run.captured;
  if (retain) {
    uint32_t wait = ready - waitStart;
    run.waitUs += wait;
    run.waitMaxUs = max(run.waitMaxUs, wait);
    if (wait >= 40000) ++run.longWait[(run.captured - 1) % 3];
    int64_t stamp = fb->timestamp.tv_sec * 1000000LL + fb->timestamp.tv_usec;
    run.dmaUs += ready - stamp;
    run.captureBytes += fb->len;
  }
  if (run.cache) {
    int64_t begin = esp_timer_get_time();
    if (!history.push(run.captured, fb->buf, fb->len)) {
      esp_camera_fb_return(fb);
      finish("history_overflow");
    }
    run.cacheUs += esp_timer_get_time() - begin;
    run.cached = history.count();
    run.cacheUsed = history.used();
    run.oldest = history.oldest();
  }
  if (run.stride > 1 && run.captured % run.stride) sendIt = false;
  if (run.mode == 7 || run.mode == 12) {
    // Schedule by frame availability, not by the time fb_get started waiting.
    int64_t arrival = nowMs();
    // At matching rates, a few ms of frame jitter must not drop a full slot.
    if (framePaced() && arrival < run.next && run.next < until) {
      waitUntil(run.next);
      arrival = nowMs();
    }
    sendIt = arrival >= run.next && run.next < until;
    if (sendIt) {
      while (run.next + run.period <= arrival) {
        run.next += run.period;
        ++run.missed;
      }
      run.next += run.period;
    }
  }
  if (run.mode == 11) {
    int change = frameChange(fb, run.threshold);
    if (change < 0) ++run.errors;
    sendIt = change > 0;
  }
  if (sendIt && run.kbps) {
    // Decimal kilobits/s, payload only. At most one frame of burst credit,
    // with an additional hard cap over the whole run. Never truncate a JPEG.
    uint64_t allowance = (nowMs() - run.start) * run.kbps / 8;
    uint64_t limit = (uint64_t)run.seconds * run.kbps * 125;
    if (run.bytes > allowance || run.bytes + fb->len > limit) {
      ++run.budgetSkipped;
      sendIt = false;
    }
  }
  camera_fb_t motion{};
  if (run.payload && !motionPacket(fb, motion)) sendIt = false;
  if (sendIt && run.work == Full) {
    auto *packet = run.payload ? &motion : fb;
    if (senderLive) enqueue(packet);
    else transmit(packet, run.captured, until, run.errors, run.cutoff);
  }
  esp_camera_fb_return(fb);
}

void lightUntil(int64_t when) {
  int64_t left = when - nowMs();
  if (left <= 10) { waitUntil(when); return; }
  if (WiFi.getMode() != WIFI_OFF ||
      esp_sleep_enable_timer_wakeup(left * 1000ULL) != ESP_OK ||
      esp_light_sleep_start() != ESP_OK ||
      esp_sleep_get_wakeup_cause() != ESP_SLEEP_WAKEUP_TIMER) finish("light_sleep");
  ++run.sleeps;
}

// B9 and B14 include association, sensor initialization and TCP reconnect.
// B9 re-enters here from setup after each RTC wake. B14 retains RAM.
[[noreturn]] void intermittentWake() {
  if (!clockMHz(run.cpu)) finish("cpu_clock");
  while (nowMs() < run.finish && run.next < run.finish) {
    ++run.cycles;
    int64_t until = min(run.finish, run.next + run.period);
    connectWifi();
    if (run.mic && !micOn()) finish("mic_init");
    if (!cameraOn(run.vga, run.quality, false, run.xclk, run.pllDiv)) finish("camera_init");
    while (!WiFi.isConnected() && nowMs() < until) delay(20);
    if (WiFi.isConnected() && wifiSettings() && nowMs() < until) grab(true, until);
    else ++run.errors;
    if (!cameraOff(run.off == 2)) finish("camera_stop");
    micOff();
    stopWifi();
    run.next += run.period;
    while (run.next < nowMs() && run.next < run.finish) {
      run.next += run.period;
      ++run.missed;
    }
    int64_t wake = min(run.finish, run.next);
    if (run.mode == 9) {
      ++run.sleeps;
      run.resume = true;
      sleepUntil(wake);
    }
    lightUntil(wake);
    waitUntil(wake);
  }
  finish();
}

void experiment() {
  delay(wifiMode() && !wakeMode() ? 100 : 650);  // allow a delayed ACK before disabling WiFi
  api.stop();
  if (!clockMHz(run.cpu)) finish("cpu_clock");
  if (!wifiMode() || wakeMode()) {
    stopWifi();
    if (WiFi.getMode() != WIFI_OFF) finish("wifi_stop");
  } else {
    if (run.listen && !setListenInterval()) finish("wifi_rejoin");
    if (!wifiSettings()) finish("wifi_config");
  }
  if (bleMode()) {
    char name[24];
    snprintf(name, sizeof(name), "PowerBench-%08x", (unsigned)run.id);
    if (!benchBleBegin(name, run.ble.noAssess)) finish("ble_init");
  }
  if (run.off && (run.mode < 4 || run.mode == 13)) {
    if (!cameraOn(run.vga, run.quality, false, run.xclk, run.pllDiv)) finish("camera_prime");
    if (!cameraOff(run.off == 2)) finish("camera_stop");
  }
  if (run.mic && !wakeMode() && !micOn(run.autoSleep)) finish("mic_init");
  if ((continuous() || run.off == 3) &&
      !cameraOn(run.vga, run.quality, continuous(), run.xclk, run.pllDiv, run.payload != Jpeg)) finish("camera_init");
  if (run.exposure && !prepareExposure(run.exposure, run.hts, run.vts, run.lines, run.gain16))
    finish("exposure_setup");
  if (run.off == 3 && !cameraStandby(true)) finish("camera_standby");
  if (run.gate && !cameraClock(false)) finish("clock_gate");
  if (run.payload != Jpeg) {
    previous = (uint8_t *)ps_malloc(128 * 128);
    if (!previous) finish("motion_memory");
  }
  if (continuous() && !prepareTiming(run.sensor, run.xclk, run.pllDiv, run.hts, run.vts)) finish("sensor_timing");
  // Persistent connections are established in the preparation window, just
  // like BLE. Duty-cycled B9/B14 still pay every reconnection in the window.
  if (wifiData() && !wakeMode() && !(run.pull ? acceptSink() : connectSink(run.start))) finish("tcp_setup");
  if (run.mode == 11 && !prepareSelector(run.vga)) finish("selector_init");
  if (bleMode() && run.mode != 3) {
    while (!benchBleReady(true) && nowMs() < run.start) delay(20);
    if (!benchBleReady(true)) finish("ble_not_ready");
    benchBleConfigure(run.gap, run.interval, run.phy, run.ble, run.link);
    if (run.mode == 10 && run.start - nowMs() > 6500) {
      delay(1500);
      if (run.start - nowMs() > 5000) benchBleConfirm(run.interval, run.phy, run.link);
    }
  }
  if (run.pipe && !startSender()) finish("sender_init");
  if (run.cache) {
    size_t bytes = run.cache * 1024U;
    auto memory = (uint8_t *)ps_malloc(bytes);
    if (!memory) finish("history_memory");
    history.init(memory, bytes);
  }
  if (run.autoSleep && !startPm()) finish("pm_init");
#if BENCH_WIFI_TIMING
  // Same units and setter as IDF 5.5.4 wifi_init.c. No readback API.
  if (run.active) esp_wifi_set_sleep_min_active_time(run.active * 1000U);
#endif
  if (run.mode == 8) run.rssiStart = WiFi.RSSI();
  if (bleMode() && run.mode != 3) {
    waitUntil(run.start - 500);
    benchBleSample(run.link.start);
  }
  if (nowMs() > run.start) finish("setup_overrun");
  waitUntil(run.start);
  if (run.mic && run.autoSleep) {
    audioStart = micCounts();
    audioGate = true;
  }
  if (run.mode == 0) { ++run.sleeps; sleepUntil(run.finish); }
  if (run.mode == 13) { lightUntil(run.finish); finish(); }
  if (wakeMode()) intermittentWake();
  if (bleMode() && !benchBleReady(run.mode != 3)) finish("ble_not_ready");
  if (run.work == BleIdle || run.work == PmIdle) {
    // Release the capture lock for the entire gate. No camera, poll timer
    // or periodic RSSI reads to interfere with long peripheral latency.
    if (!clockMHz(run.idle)) finish("idle_clock");
    waitUntil(run.finish);
    if (!clockMHz(run.cpu)) finish("cpu_restore");
    if (run.mode == 8) {
      run.rssiEnd = WiFi.RSSI();
      if (!WiFi.isConnected() || !sink.connected()) finish("wifi_lost");
    }
    finish(bleMode() && !benchBleReady(true) ? "ble_lost" : nullptr);
  }
  if (continuous()) {
    // Discard completed buffers left over from setup before starting the gate.
    for (int n = 0; n < 2 && esp_camera_available_frames(); ++n) {
      camera_fb_t *old = esp_camera_fb_get();
      if (!old) finish("camera_flush");
      esp_camera_fb_return(old);
    }
    // Match the window to the first newly completed frame. The camera
    // remains streaming for the entire measured period, including the tail.
    if (framePaced()) {
      while (!esp_camera_available_frames()) {
        if (nowMs() >= run.start + run.period + 200) finish("sync_timeout");
        delay(1);
      }
      run.alignMs = nowMs() - run.start;
      run.start = run.next = run.start + run.alignMs;
      run.finish += run.alignMs;
    }
    if (!beginCounting()) finish("vsync_start");
  }
  uint32_t gateStart = millis();

  while (nowMs() < run.finish) {
    if (wifiMode() && !WiFi.isConnected()) finish("wifi_lost");
    if (bleMode() && !benchBleReady(run.mode != 3)) finish("ble_lost");
    if (run.work != Full && run.mode == 8 && !sink.connected()) finish("tcp_lost");
    if (run.mode < 4 || run.work == Standby) { delay(10); continue; }
    bool cold = run.mode == 8 || run.mode == 10 || run.mode == 15;
    bool due = cold && nowMs() >= run.next;
    if (cold && !due) {
      int64_t until = min(run.next, run.finish);
      // With brel the camera is already in standby with XCLK gated.
      // The TX task owns a PSRAM copy. Let PM idle during its backoff
      // without changing the sender, its deadline or the next capture.
      if (senderLive && run.idle != run.cpu && !run.ble.release) {
        while (uxQueueMessagesWaiting(freeQ) + stagedCount != run.depth) {
          int64_t left = until - nowMs();
          if (left <= 0) break;
          xSemaphoreTake(returned, pdMS_TO_TICKS(left));
        }
      }
      if (run.idle != run.cpu && until - nowMs() > 5) {
        bool busy = run.ble.release && uxQueueMessagesWaiting(freeQ) + stagedCount != run.depth;
        if (!clockMHz(run.idle)) finish("idle_clock");
        if (run.ble.release) {
          ++run.link.releases;
          if (busy) ++run.link.busyReleases;
        }
        uint32_t before = millis();
        waitUntil(until);
        run.idleMs += millis() - before;
        if (!clockMHz(run.cpu)) finish("cpu_restore");
      } else waitUntil(until);
      continue;
    }
    if (framePaced() && run.next >= run.finish) {
      waitUntil(run.finish);
      break;
    }
    // Avoid blocking an extra long sensor period past the closing edge.
    if (continuous() && run.sensor && run.finish - nowMs() <= 1100000 / run.sensor &&
        !esp_camera_available_frames()) { delay(5); continue; }
    if (cold && run.off != 3 && !cameraOn(run.vga, run.quality, false, run.xclk, run.pllDiv)) finish("camera_init");
    // A group consumes consecutive nominal slots at its first deadline.
    // Default group=1 preserves uniform acquisition even with batched TCP.
    for (int i = 0; i < run.group; ++i) {
      if (due && (run.next >= run.finish || nowMs() >= run.finish)) break;
      grab(run.mode == 6 || (due && run.mode != 15), run.finish);
      if (due) run.next += run.period;
    }
    if (cold && run.off != 3 && !cameraOff(run.off == 2)) finish("camera_stop");
    if (due) {
      // A slight overrun can still deliver inside the next slot.
      while (run.next + run.period <= nowMs() && run.next < run.finish) {
        run.next += run.period;
        ++run.missed;
      }
      // Final partial batches must be sent *inside* the gate, including
      // N-1 flow packets and runs whose length is not divisible by batch.
      // Clustered motion's first group has one fewer packet. Don't carry
      // its partial batch into the next acquisition group.
      if (run.group > 1 || run.next >= run.finish) flushBatch();
    }
  }
  if (run.mode == 8) run.rssiEnd = WiFi.RSSI();
  if (continuous()) {
    run.vsync = endCounting();
    run.gateMs = millis() - gateStart;
    if (run.vsync <= 0) finish("vsync_missing");
  }
  finish();
}

bool authorized() {
  if (api.header("X-Bench-Token") == BENCH_TOKEN) return true;
  api.send(403, "text/plain", "Access denied");
  return false;
}
int param(const char *key, int lo, int hi) {
  auto value = api.arg(key);
  if (!value.length() || value.length() > 10) return -1;
  for (char c : value) if (c < '0' || c > '9') return -1;
  int64_t n = atoll(value.c_str());
  return n >= lo && n <= hi ? (int)n : -1;
}
int optionalParam(const char *key, int lo, int hi, int fallback) {
  return api.hasArg(key) ? param(key, lo, hi) : fallback;
}
bool validClock(int n) { return n == 80 || n == 160 || n == 240; }

void startRun() {
  if (!authorized()) return;
  if (maintenance || pending) { api.send(409, "text/plain", "busy"); return; }
  Run cfg{};
  cfg.mode = param("mode", 0, 16);
  cfg.xclk = optionalParam("xclk", 10, 20, 20);
  cfg.pllDiv = optionalParam("pll", 1, 2, 1);
  cfg.gap = optionalParam("gap", 0, 10, 4);
  cfg.interval = optionalParam("interval", 0, 200, 0);
  cfg.ble.latency = optionalParam("latency", 0, 31, 0);
  cfg.ble.txLevel = optionalParam("btx", 0, 11, 0);
  cfg.ble.sendSleep = optionalParam("bsave", 0, 1, 0);
  cfg.ble.pace = optionalParam("pace", 0, 16, 0);
  cfg.ble.large = optionalParam("bpool", 0, 1, 0);
  cfg.ble.release = optionalParam("brel", 0, 1, 0);
  cfg.ble.noAssess = optionalParam("bnoeval", 0, 1, 0);
  cfg.fixed = optionalParam("fixed", 0, 16384, 0);
  cfg.listen = optionalParam("listen", 0, 10, 0);
  cfg.cpu = optionalParam("cpu", 80, 240, 240);
  cfg.idle = optionalParam("idle", 80, 240, cfg.cpu);
  cfg.off = optionalParam("off", 0, 3, 0);
  cfg.sensor = optionalParam("sensor", 0, 25000, 0);
  cfg.kbps = optionalParam("kbps", 0, 100000, 0);
  cfg.seconds = param("seconds", 3, 3600);
  cfg.period = param("period", 50, 3600000);
  cfg.mic = param("mic", 0, 1);
  cfg.apb = optionalParam("apb", 0, 1, 0);
  cfg.powerSave = param("ps", 0, 3);
  cfg.tx = param("tx", 8, 78);
  cfg.vga = param("vga", 0, 3);
  cfg.pipe = optionalParam("pipe", 0, 1, 0);
  cfg.pull = optionalParam("pull", 0, 1, 0);
  cfg.phy = optionalParam("phy", 0, 2, 0);
  cfg.work = optionalParam("work", Full, PmIdle, Full);
  cfg.payload = optionalParam("payload", Jpeg, Dummy1024, Jpeg);
  cfg.depth = optionalParam("depth", 1, maxDepth, 4);
  cfg.gate = optionalParam("gate", 0, 1, 0);
  cfg.autoSleep = optionalParam("pm", 0, 1, 0);
  cfg.active = optionalParam("active", 0, 60, 0);
  cfg.batch = optionalParam("batch", 1, maxDepth, 1);
  cfg.group = optionalParam("group", 1, maxDepth, 1);
  cfg.waitLow = optionalParam("waitlow", 0, 1, 0);
  cfg.exposure = optionalParam("exposure", 0, 3, 0);
  cfg.cache = optionalParam("cache", 0, 4096, 0);
  cfg.stride = optionalParam("stride", 1, maxDepth, 1);
  cfg.replay = optionalParam("replay", 0, 60, 0);
  cfg.quality = param("quality", 6, 50);
  cfg.threshold = param("threshold", 1, 255);
  cfg.port = param("port", 0, 65535);
  int id = param("id", 1, 2147483647);
  bool data = (cfg.mode >= 6 && cfg.mode <= 9) || cfg.mode == 11 || cfg.mode == 14;
  bool timed = cfg.mode == 7 || cfg.mode == 12;
  bool cold = cfg.mode == 8 || cfg.mode == 10 || cfg.mode == 15;
  bool bleStream = cfg.mode == 10 || cfg.mode == 12 || cfg.mode == 16;
  bool wifiOnline = cfg.mode == 2 || cfg.mode == 5 || (data && cfg.mode != 9 && cfg.mode != 14);
  bool continuousSensor = (cfg.mode >= 4 && cfg.mode <= 7) || cfg.mode == 12 || cfg.mode == 16;
  if (cfg.mode < 0 || cfg.seconds < 0 || cfg.period < 0 || cfg.mic < 0 ||
      (cfg.xclk != 10 && cfg.xclk != 16 && cfg.xclk != 20) || cfg.pllDiv < 1 ||
      (cfg.off == 3 && !cold) || (cfg.vga >= 2 && cfg.mode == 11) ||
      (cfg.vga == 3 && cfg.off != 3) ||
      cfg.work < 0 || cfg.payload < 0 || cfg.gate < 0 || cfg.autoSleep < 0 ||
      (cfg.work == BleIdle && (cfg.mode != 10 || !cfg.autoSleep || cfg.payload || cfg.mic)) ||
      (cfg.work == PmIdle && (!cfg.autoSleep || cfg.payload || cfg.group != 1 ||
                             cfg.waitLow || cfg.cache || cfg.exposure)) ||
      cfg.apb < 0 || (cfg.apb && (!cfg.autoSleep || cfg.mic)) ||
      cfg.ble.release < 0 || cfg.ble.noAssess < 0 ||
      (cfg.ble.noAssess && (!BENCH_BLE_ASSESS || cfg.mode != 10)) ||
      (cfg.ble.release && (cfg.mode != 10 || !cfg.pipe || !cfg.autoSleep ||
                           cfg.work != Full || cfg.payload != Jpeg || cfg.batch != 1)) ||
      ((cfg.ble.latency || cfg.ble.txLevel || cfg.ble.sendSleep || cfg.ble.pace || cfg.ble.large) &&
       cfg.mode != 10) || cfg.ble.large < 0 ||
      cfg.ble.latency < 0 || (cfg.ble.latency && !cfg.interval) ||
      cfg.interval * (cfg.ble.latency + 1) >= 2000 ||
      (cfg.ble.txLevel && cfg.ble.txLevel < 4) || cfg.ble.sendSleep < 0 ||
      (cfg.ble.pace && (cfg.gap || (cfg.ble.pace != 2 && cfg.ble.pace != 4 &&
                                    cfg.ble.pace != 8 && cfg.ble.pace != 16))) ||
      (cfg.fixed && (cfg.fixed < 512 || !cfg.pipe || cfg.payload || cfg.work != Full ||
                     cfg.waitLow || cfg.exposure || cfg.cache || cfg.stride != 1 || cfg.replay)) ||
      cfg.waitLow < 0 || cfg.exposure < 0 || (cfg.cache && cfg.cache < 128) ||
      cfg.stride < 1 || (cfg.replay && cfg.replay < 2) ||
      ((cfg.waitLow || cfg.exposure || cfg.cache || cfg.stride > 1 || cfg.replay) &&
       ((cfg.mode != 8 && cfg.mode != 15) || cfg.off != 3 || cfg.payload != Jpeg ||
        cfg.work == Standby || cfg.group != 1 || cfg.kbps)) ||
      (cfg.waitLow && (!cfg.autoSleep || cfg.idle != 80)) ||
      (cfg.stride > 1 && (cfg.mode != 8 || cfg.work != Full || !cfg.pipe || cfg.batch != 1 ||
                          cfg.seconds * 1000 < cfg.period * cfg.stride)) ||
      (cfg.replay && (!cfg.cache || cfg.stride <= 1 || cfg.depth < cfg.stride)) ||
      cfg.depth < 1 || (cfg.depth != 4 && !cfg.pipe) ||
      (cfg.active && (!BENCH_WIFI_TIMING || cfg.active < 8 || cfg.mode != 8 ||
                      (cfg.powerSave != 1 && cfg.powerSave != 2))) ||
      cfg.batch < 1 || cfg.batch > cfg.depth ||
      (cfg.batch > 1 && (!cfg.pipe || cfg.work != Full ||
                         (cfg.mode == 10 ? cfg.payload != Jpeg :
                          cfg.mode != 8 || (cfg.powerSave != 1 && cfg.powerSave != 2)))) ||
      cfg.group < 1 || (cfg.group > 1 && (cfg.off != 3 || cfg.kbps || cfg.work == Standby ||
          (cfg.mode != 15 && cfg.mode != 8) ||
          (cfg.mode == 8 && cfg.work == Full && cfg.batch != cfg.group))) ||
      ((cfg.work || cfg.payload || cfg.gate || cfg.autoSleep) && (cfg.off != 3 || cfg.kbps)) ||
      (cfg.work == Standby && (cfg.payload || cfg.idle != cfg.cpu)) ||
      (cfg.work == Connected && cfg.mode == 15) ||
      (cfg.payload && (cfg.vga != 2 || cfg.pllDiv != 1)) ||
      (cfg.payload == Gray && cfg.mode != 15 && cfg.work == Full) ||
      (cfg.payload >= Dummy512 && (cfg.mode == 15 || cfg.work != Full)) ||
      (cfg.autoSleep && (!pmAvailable || cfg.work == Standby || cfg.cpu <= cfg.idle ||
                         !cfg.gate || (cfg.mode == 8 && !cfg.powerSave))) ||
      cfg.pull < 0 || (cfg.pull && cfg.mode != 8) ||
      cfg.pipe < 0 || (cfg.pipe && (cfg.off != 3 || cfg.kbps || (cfg.mode != 8 && cfg.mode != 10))) ||
      (cfg.phy && (cfg.phy != 2 || !bleStream)) ||
      cfg.gap < 0 || cfg.interval < 0 || (cfg.interval && (cfg.interval < 10 || cfg.interval % 5)) ||
      ((cfg.gap != 4 || cfg.interval) && !bleStream) ||
      (cfg.powerSave == 3 && cfg.mode != 7 && cfg.mode != 8) ||
      cfg.listen < 0 || (cfg.powerSave == 2 ? (!wifiOnline || !cfg.listen) : cfg.listen != 0) ||
      cfg.powerSave < 0 || cfg.tx < 0 || cfg.vga < 0 || cfg.quality < 0 ||
      cfg.threshold < 0 || cfg.port < (data ? 1024 : 0) || id < 0 ||
      !validClock(cfg.cpu) || !validClock(cfg.idle) || cfg.idle > cfg.cpu ||
      (cfg.idle != cfg.cpu && !cold) || cfg.off < 0 ||
      (cfg.off && (continuousSensor || cfg.mode == 11)) ||
      cfg.sensor < 0 || (cfg.sensor && (!continuousSensor || cfg.sensor < 500)) ||
      (cfg.sensor && timed && cfg.period * (int64_t)cfg.sensor < 987500) ||
      cfg.kbps < 0 || (cfg.kbps && !(timed || cfg.mode == 8 || cfg.mode == 10 || cfg.mode == 6)) ||
      ((cfg.mode == 0 || cfg.mode == 13) && cfg.mic) ||
      ((cfg.mode == 9 || cfg.mode == 14) && cfg.period < 5000)) {
    api.send(400, "text/plain", "invalid run parameters"); return;
  }
  cfg.id = id;
  cfg.peer = (uint32_t)api.client().remoteIP();
  run = cfg;
  int lead = bleMode() ? 20000 : run.listen ? 12000 : (wifiData() && !wakeMode() ? 5000 : 3000);
  run.start = run.next = nowMs() + lead;
  run.finish = run.start + run.seconds * 1000LL;
  pending = true;
  api.send(202, "application/json", String("{\"id\":") + id + ",\"lead_ms\":" + lead + "}");
}
void status() {
  if (!authorized()) return;
  static char buf[4096];
  const BleStats &link = run.link;
  const BleLink &a = link.start, &b = link.end;
  int length = snprintf(buf, sizeof(buf),
    "{\"protocol\":%u,\"revision\":12,\"build\":\"%s %s\",\"ota\":%s,\"slot\":\"%s\",\"psram\":%u,"
    "\"mic\":%d,\"apb\":%d,\"mic_samples\":%u,\"mic_errors\":%u,\"mic_overflows\":%u,\"mic_changing\":%u,"
    "\"brel\":%d,\"bnoeval\":%d,\"ble_assess_available\":%s,\"ble_assess_init\":%d,"
    "\"ble_releases\":%u,\"ble_busy_releases\":%u,\"ble_phy_attempts\":%d,"
    "\"latency\":%d,\"btx\":%d,\"bsave\":%d,\"pace\":%d,\"fixed\":%d,"
    "\"bpool\":%d,\"ble_alloc_failures\":%u,\"ble_start_octets\":%d,\"ble_tx_octets\":%d,"
    "\"ble_params_rc\":%d,\"ble_attempts\":%d,\"ble_power_rc\":%d,"
    "\"ble_chunks\":%u,\"ble_backoff_ms\":%u,\"ble_updates\":%u,"
    "\"ble_start_units\":%d,\"ble_start_latency\":%d,\"ble_latency\":%d,"
    "\"ble_start_timeout\":%d,\"ble_timeout\":%d,\"ble_start_level\":%d,\"ble_level\":%d,"
    "\"ble_start_mtu\":%d,\"ble_start_tx_phy\":%d,\"ble_start_rx_phy\":%d,"
    "\"ble_rssi_start\":%d,\"ble_rssi_end\":%d,"
    "\"waitlow\":%d,\"exposure\":%d,\"cache\":%d,\"stride\":%d,\"replay\":%d,"
    "\"lines\":%d,\"gain16\":%d,\"low_starts\":%u,\"low_ends\":%u,"
    "\"wait_us\":%llu,\"dma_us\":%llu,\"wait_max_us\":%u,\"long_wait\":[%u,%u,%u],"
    "\"capture_bytes\":%llu,\"cache_us\":%llu,\"cached\":%u,\"cache_used\":%u,"
    "\"oldest\":%u,\"cache_miss\":%u,\"replayed\":%u,"
    "\"active_available\":%s,\"active\":%d,\"batch\":%d,\"group\":%d,\"bursts\":%u,"
    "\"rssi_start\":%d,\"rssi_end\":%d,\"reject_code\":%d,\"reject_mask\":%u,\"triggers\":%u,"
    "\"min_capture_gap_ms\":%u,\"max_capture_gap_ms\":%u,"
    "\"pm_available\":%s,\"pm\":%d,\"sleep_us\":%llu,\"work\":%d,\"payload\":%d,"
    "\"rejected\":%u,\"depth\":%d,\"gate\":%d,\"oversize\":%u,\"flows\":%u,\"valid_vectors\":%u,\"flow_us\":%llu,\"max_flow_us\":%u,"
    "\"tx_phy\":%d,\"rx_phy\":%d,\"phy_rc\":%d,\"dle_rc\":%d,\"connections\":%u,"
    "\"queue_peak\":%u,\"queue_drops\":%u,\"queue_wait_ms\":%u,"
    "\"id\":%u,\"mode\":%d,\"captured\":%u,\"sent\":%u,\"payload_bytes\":%llu,\"jpeg_bytes\":%llu,"
    "\"vsync\":%d,\"gate_ms\":%u,\"hts\":%d,\"vts\":%d,\"idle_ms\":%u,"
    "\"budget_skipped\":%u,\"sleeps\":%u,\"ack_errors\":%u,"
    "\"mtu\":%d,\"interval_units\":%d,\"ble_retries\":%u,\"send_ms\":%u,\"max_send_ms\":%u,"
    "\"align_ms\":%u,\"stale\":%u,\"active_ms\":%u,\"cutoff\":%u,\"errors\":%u,\"missed\":%u,\"cycles\":%u,\"failure\":\"%s\"}",
    version, __DATE__, __TIME__, maintenance ? "true" : "false",
    esp_ota_get_running_partition()->label, (unsigned)ESP.getPsramSize(),
    run.mic, run.apb, (unsigned)run.audio.samples, (unsigned)run.audio.errors,
    (unsigned)run.audio.overflows, (unsigned)run.audio.changing,
    run.ble.release, run.ble.noAssess, BENCH_BLE_ASSESS ? "true" : "false", link.assessInit,
    (unsigned)link.releases, (unsigned)link.busyReleases, link.phyAttempts,
    run.ble.latency, run.ble.txLevel, run.ble.sendSleep, run.ble.pace, run.fixed,
    run.ble.large, (unsigned)link.allocFailures, a.txOctets, b.txOctets,
    link.paramsRc, link.attempts, link.powerRc,
    (unsigned)link.chunks, (unsigned)link.backoffMs, (unsigned)(b.updates - a.updates),
    a.intervalUnits, a.latency, b.latency, a.timeout, b.timeout, a.txLevel, b.txLevel,
    a.mtu, a.txPhy, a.rxPhy, a.rssi, b.rssi,
    run.waitLow, run.exposure, run.cache, run.stride, run.replay,
    run.lines, run.gain16, (unsigned)run.lowStarts, (unsigned)run.lowEnds,
    (unsigned long long)run.waitUs, (unsigned long long)run.dmaUs, (unsigned)run.waitMaxUs,
    (unsigned)run.longWait[0], (unsigned)run.longWait[1], (unsigned)run.longWait[2],
    (unsigned long long)run.captureBytes, (unsigned long long)run.cacheUs,
    (unsigned)run.cached, (unsigned)run.cacheUsed, (unsigned)run.oldest,
    (unsigned)run.cacheMiss, (unsigned)run.replayed,
    BENCH_WIFI_TIMING ? "true" : "false", run.active, run.batch, run.group, (unsigned)run.bursts,
    run.rssiStart, run.rssiEnd, run.rejectCode, (unsigned)run.rejectMask, (unsigned)run.triggers,
    (unsigned)run.minCaptureGap, (unsigned)run.maxCaptureGap,
    pmAvailable ? "true" : "false", run.autoSleep, (unsigned long long)run.sleepUs, run.work, run.payload,
    (unsigned)run.rejected, run.depth, run.gate, (unsigned)run.oversize, (unsigned)run.flows, (unsigned)run.validVectors,
    (unsigned long long)run.flowUs, (unsigned)run.maxFlowUs,
    b.txPhy, b.rxPhy, link.phyRc, link.dleRc, (unsigned)run.connections,
    (unsigned)run.queuePeak, (unsigned)run.queueDrops, (unsigned)run.queueWaitMs,
    (unsigned)run.id, run.mode, (unsigned)run.captured, (unsigned)run.sent,
    (unsigned long long)run.bytes, (unsigned long long)(run.payload || run.fixed ? 0 : run.bytes),
    run.vsync, (unsigned)run.gateMs, run.hts, run.vts,
    (unsigned)run.idleMs, (unsigned)run.budgetSkipped, (unsigned)run.sleeps, (unsigned)run.ackErrors,
    b.mtu, b.intervalUnits, (unsigned)link.retries, (unsigned)run.sendMs, (unsigned)run.maxSendMs,
    (unsigned)run.alignMs, (unsigned)run.stale, (unsigned)run.activeMs, (unsigned)run.cutoff, (unsigned)run.errors, (unsigned)run.missed,
    (unsigned)run.cycles, run.failure);
  if (length < 0 || (size_t)length >= sizeof(buf)) api.send(500, "text/plain", "status overflow");
  else api.send(200, "application/json", buf);
}
void ota() {
  if (!authorized()) return;
  if (pending || maintenance) { api.send(409, "text/plain", "busy"); return; }
  ArduinoOTA.setMdnsEnabled(false).setPassword(OTA_PASSWORD);
  ArduinoOTA.begin();
  maintenance = true;
  maintenanceEnd = millis() + 120000;
  api.send(200, "application/json", "{\"ota_seconds\":120}");
}
} // namespace

void setup() {
  pinMode(LED_BUILTIN, OUTPUT);
  digitalWrite(LED_BUILTIN, HIGH);
  pinMode(10, OUTPUT);
  digitalWrite(10, LOW);
  WiFi.persistent(false);
  if (esp_sleep_get_wakeup_cause() == ESP_SLEEP_WAKEUP_TIMER && run.resume)
    intermittentWake();
  Serial.begin(115200);
  connectWifi();
  while (!WiFi.isConnected()) {
    delay(250);
    if (millis() > 30000) ESP.restart();
  }
  Serial.printf("PowerBench v%u http://%s/bench/status\n", version, WiFi.localIP().toString().c_str());
  const char *headers[] = {"X-Bench-Token"};
  api.collectHeaders(headers, 1);
  api.on("/bench/status", HTTP_GET, status);
  api.on("/bench/run", HTTP_POST, startRun);
  api.on("/bench/ota", HTTP_POST, ota);
  api.begin();
}
void loop() {
  api.handleClient();
  if (pending) experiment();
  if (maintenance) {
    ArduinoOTA.handle();
    if ((int32_t)(millis() - maintenanceEnd) >= 0) ESP.restart();
  }
  delay(2);
}
