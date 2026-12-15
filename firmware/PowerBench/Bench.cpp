#include <Arduino.h>
#include <ArduinoOTA.h>
#include <WebServer.h>
#include <WiFi.h>
#include <esp_sleep.h>
#include <esp_wifi.h>
#include <esp_timer.h>
#include <esp_ota_ops.h>
#include <sys/time.h>
#include <lwip/sockets.h>

#include "Hardware.h"
#include "BenchBle.h"
#include "secrets.h"

namespace {
WebServer api(80);
NetworkClient sink;
bool pending, maintenance;
uint32_t maintenanceEnd;
constexpr uint32_t version = 1;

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
  int xclk, pllDiv, listen, gap, interval, mtu, intervalUnits;
  uint32_t retries, sendMs, maxSendMs, stale, activeMs;
};
// All experiments return via timer wake. No experiment writes NVS.
RTC_DATA_ATTR Run run;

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
  return setCpuFrequencyMhz(mhz) && getCpuFrequencyMhz() == (uint32_t)mhz;
}
void waitUntil(int64_t when) {
  while (true) {
    int64_t left = when - nowMs();
    if (left <= 0) return;
    delay(left > 50 ? 50 : left);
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
[[noreturn]] void finish(const char *error = nullptr) {
  if (error) strlcpy(run.failure, error, sizeof(run.failure));
  run.resume = false;
  if (!cameraOff(run.off == 3) && !error) strlcpy(run.failure, "camera_stop", sizeof(run.failure));
  micOff();
  if (bleMode()) {
    benchBleStats(run.mtu, run.intervalUnits, run.retries);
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
    if (!sink.connect(IPAddress(run.peer), run.port, left > 2000 ? 2000 : left)) return false;
    sink.setNoDelay(true);
  }
  return true;
}
bool wifiFrame(camera_fb_t *frame, int64_t until) {
  if (!connectSink(until)) return false;
  // ESP32-S3 is little endian. One run id per frame, even across B9 reboots.
  uint32_t header[] = {run.id, run.captured, (uint32_t)frame->len};
  if (sendBytes((uint8_t *)header, sizeof(header), until) &&
      sendBytes(frame->buf, frame->len, until)) return true;
  sink.stop();  // A partial frame must never prefix the next one.
  return false;
}

bool sendWifi(camera_fb_t *frame, int64_t until) {
  if (run.powerSave != 3) return wifiFrame(frame, until + 150);
  if (!WiFi.setSleep(WIFI_PS_NONE)) return false;
  bool delivered = wifiFrame(frame, until) && confirmBurst(until);
  // Drop late ACKs with this socket so the next burst cannot consume them.
  if (!delivered) sink.stop();
  return WiFi.setSleep(WIFI_PS_MIN_MODEM) && delivered;
}

void grab(bool sendIt, int64_t until) {
  bool retain = run.off == 3;
  int64_t resumeUs = esp_timer_get_time();
  if (retain && !cameraStandby(false)) finish("camera_resume");
  camera_fb_t *fb = esp_camera_fb_get();
  // First DMA buffer timestamp is since boot. Reject stale queued images.
  while (retain && fb && fb->timestamp.tv_sec * 1000000LL + fb->timestamp.tv_usec < resumeUs) {
    ++run.stale;
    esp_camera_fb_return(fb);
    fb = nowMs() < until ? esp_camera_fb_get() : nullptr;
  }
  if (retain) {
    bool stopped = cameraStandby(true);
    run.activeMs += (esp_timer_get_time() - resumeUs) / 1000;
    if (!stopped) {
      if (fb) esp_camera_fb_return(fb);
      finish("camera_standby");
    }
  }
  if (!fb) { ++run.errors; return; }
  if (nowMs() >= until) { esp_camera_fb_return(fb); return; }
  ++run.captured;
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
  if (sendIt) {
    int64_t left = until - nowMs();
    uint32_t before = millis();
    bool ok = left > 0 && (bleMode()
        ? benchBleSend(fb->buf, fb->len, run.captured, millis() + (uint32_t)left)
        : sendWifi(fb, until));
    uint32_t elapsed = millis() - before;
    run.sendMs += elapsed;
    run.maxSendMs = max(run.maxSendMs, elapsed);
    if (ok) { ++run.sent; run.bytes += fb->len; }
    else if (nowMs() >= until) ++run.cutoff;
    else ++run.errors;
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
  delay(100);  // let the HTTP acknowledgement leave before radio shutdown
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
    if (!benchBleBegin(name)) finish("ble_init");
  }
  if (run.off && (run.mode < 4 || run.mode == 13)) {
    if (!cameraOn(run.vga, run.quality, false, run.xclk, run.pllDiv)) finish("camera_prime");
    if (!cameraOff(run.off == 2)) finish("camera_stop");
  }
  if (run.mic && !wakeMode() && !micOn()) finish("mic_init");
  if ((continuous() || run.off == 3) &&
      !cameraOn(run.vga, run.quality, continuous(), run.xclk, run.pllDiv)) finish("camera_init");
  if (run.off == 3 && !cameraStandby(true)) finish("camera_standby");
  if (continuous() && !prepareTiming(run.sensor, run.xclk, run.pllDiv, run.hts, run.vts)) finish("sensor_timing");
  // Persistent connections are established in the preparation window, just
  // like BLE. Duty-cycled B9/B14 still pay every reconnection in the window.
  if (wifiData() && !wakeMode() && !connectSink(run.start)) finish("tcp_setup");
  if (run.mode == 11 && !prepareSelector(run.vga)) finish("selector_init");
  if (bleMode() && run.mode != 3) {
    while (!benchBleReady(true) && nowMs() < run.start) delay(20);
    if (!benchBleReady(true)) finish("ble_not_ready");
    benchBleConfigure(run.gap, run.interval);
  }
  if (nowMs() > run.start) finish("setup_overrun");
  waitUntil(run.start);
  if (run.mode == 0) { ++run.sleeps; sleepUntil(run.finish); }
  if (run.mode == 13) { lightUntil(run.finish); finish(); }
  if (wakeMode()) intermittentWake();
  if (bleMode() && !benchBleReady(run.mode != 3)) finish("ble_not_ready");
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
    if (run.mode < 4) { delay(10); continue; }
    bool cold = run.mode == 8 || run.mode == 10 || run.mode == 15;
    bool due = cold && nowMs() >= run.next;
    if (cold && !due) {
      int64_t until = min(run.next, run.finish);
      if (run.idle != run.cpu && until - nowMs() > 5) {
        if (!clockMHz(run.idle)) finish("idle_clock");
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
    grab(run.mode == 6 || (due && run.mode != 15), run.finish);
    if (cold && run.off != 3 && !cameraOff(run.off == 2)) finish("camera_stop");
    if (due) {
      run.next += run.period;
      // A slight overrun can still deliver inside the next slot.
      while (run.next + run.period <= nowMs() && run.next < run.finish) {
        run.next += run.period;
        ++run.missed;
      }
    }
  }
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
  cfg.interval = optionalParam("interval", 0, 100, 0);
  cfg.listen = optionalParam("listen", 0, 10, 0);
  cfg.cpu = optionalParam("cpu", 80, 240, 240);
  cfg.idle = optionalParam("idle", 80, 240, cfg.cpu);
  cfg.off = optionalParam("off", 0, 3, 0);
  cfg.sensor = optionalParam("sensor", 0, 25000, 0);
  cfg.kbps = optionalParam("kbps", 0, 100000, 0);
  cfg.seconds = param("seconds", 3, 3600);
  cfg.period = param("period", 50, 3600000);
  cfg.mic = param("mic", 0, 1);
  cfg.powerSave = param("ps", 0, 3);
  cfg.tx = param("tx", 8, 78);
  cfg.vga = param("vga", 0, 2);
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
      (cfg.off == 3 && !cold) || (cfg.vga == 2 && cfg.mode == 11) ||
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
  char buf[1152];
  snprintf(buf, sizeof(buf),
    "{\"protocol\":%u,\"revision\":4,\"build\":\"%s %s\",\"ota\":%s,\"slot\":\"%s\",\"psram\":%u,"
    "\"id\":%u,\"mode\":%d,\"captured\":%u,\"sent\":%u,\"jpeg_bytes\":%llu,"
    "\"vsync\":%d,\"gate_ms\":%u,\"hts\":%d,\"vts\":%d,\"idle_ms\":%u,"
    "\"budget_skipped\":%u,\"sleeps\":%u,\"ack_errors\":%u,"
    "\"mtu\":%d,\"interval_units\":%d,\"ble_retries\":%u,\"send_ms\":%u,\"max_send_ms\":%u,"
    "\"align_ms\":%u,\"stale\":%u,\"active_ms\":%u,\"cutoff\":%u,\"errors\":%u,\"missed\":%u,\"cycles\":%u,\"failure\":\"%s\"}",
    version, __DATE__, __TIME__, maintenance ? "true" : "false",
    esp_ota_get_running_partition()->label, (unsigned)ESP.getPsramSize(),
    (unsigned)run.id, run.mode, (unsigned)run.captured, (unsigned)run.sent,
    (unsigned long long)run.bytes, run.vsync, (unsigned)run.gateMs, run.hts, run.vts,
    (unsigned)run.idleMs, (unsigned)run.budgetSkipped, (unsigned)run.sleeps, (unsigned)run.ackErrors,
    run.mtu, run.intervalUnits, (unsigned)run.retries, (unsigned)run.sendMs, (unsigned)run.maxSendMs,
    (unsigned)run.alignMs, (unsigned)run.stale, (unsigned)run.activeMs, (unsigned)run.cutoff, (unsigned)run.errors, (unsigned)run.missed,
    (unsigned)run.cycles, run.failure);
  api.send(200, "application/json", buf);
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
