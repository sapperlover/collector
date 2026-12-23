#include "BenchBle.h"
#include <BLEDevice.h>
#include <BLEServer.h>
#include <esp_bt.h>
#include <atomic>
#include <nimble/nimble_port.h>

// Set only the controller's local assessment flag. Leave channel selection,
// CCA and all other SDK defaults untouched. Each case boots a fresh stack.
static int assessInit = -1;
#if BENCH_BLE_ASSESS
static bool omitAssessment;
extern "C" esp_err_t __real_esp_bt_controller_init(esp_bt_controller_config_t *);
extern "C" esp_err_t __wrap_esp_bt_controller_init(esp_bt_controller_config_t *cfg) {
  if (omitAssessment) cfg->ble_chan_ass_en = 0;
  const int value = cfg->ble_chan_ass_en;
  esp_err_t rc = __real_esp_bt_controller_init(cfg);
  if (rc == ESP_OK) assessInit = value;
  return rc;
}
#endif

namespace {
constexpr char serviceId[] = "fdf231ae-0707-4861-bb60-e4b0d7b6f001";
constexpr char dataId[] = "fdf231ae-0707-4861-bb60-e4b0d7b6f002";
BLEServer *server;
BLECharacteristic *dataChar;
std::atomic<int> subscriber{-1};
int gap = 4;
BleConfig settings;
uint32_t retries, chunks, backoffMs, allocFailures;
std::atomic<uint32_t> updates{0};
std::atomic<int> txOctets{0};
ble_gap_event_listener listener{};
int observe(ble_gap_event *event, void *) {
  // Only one connected peer. DLE often finishes before subscription.
  if (event->type == BLE_GAP_EVENT_CONNECT) txOctets = 0;
  if (event->type == BLE_GAP_EVENT_DATA_LEN_CHG) txOctets = event->data_len_chg.max_tx_octets;
  if (event->type == BLE_GAP_EVENT_CONN_UPDATE && !event->conn_update.status &&
      event->conn_update.conn_handle == subscriber.load()) ++updates;
  return 0;
}

class Subscription : public BLECharacteristicCallbacks {
  void onSubscribe(BLECharacteristic *, ble_gap_conn_desc *desc, uint16_t flags) override {
    subscriber = (flags & 1) ? (int)desc->conn_handle : -1;
  }
};
Subscription subscription;
}

bool benchBleBegin(const char *name, bool noAssess) {
#if BENCH_BLE_ASSESS
  omitAssessment = noAssess;
#endif
  if (!BLEDevice::init(name)) return false;
  if (noAssess && assessInit != 0) return false;
  if (ble_gap_event_listener_register(&listener, observe, nullptr)) return false;
  BLEDevice::setMTU(247);
  server = BLEDevice::createServer();
  if (!server) return false;
  auto service = server->createService(serviceId);
  if (!service) return false;
  dataChar = service->createCharacteristic(dataId, BLECharacteristic::PROPERTY_NOTIFY);
  if (!dataChar) return false;
  dataChar->setCallbacks(&subscription);
  if (!service->start()) return false;
  auto adv = BLEDevice::getAdvertising();
  adv->setName(name);
  return adv->start();
}

bool benchBleReady(bool requireNotify) {
  return server && server->getConnectedCount() == 1 && (!requireNotify || subscriber >= 0);
}

void benchBleConfigure(int gapMs, int intervalMs, int phy, const BleConfig &cfg, BleStats &stats) {
  gap = gapMs;
  settings = cfg;
  int conn = subscriber.load();
  if (phy == 2) {
    // Let the central finish its initial connection procedures before requesting 2M.
    delay(300);
    stats.dleRc = ble_gap_set_data_len(conn, 251, 2120);
    delay(200);
    ++stats.phyAttempts;
    stats.phyRc = ble_gap_set_prefered_le_phy(conn, BLE_GAP_LE_PHY_2M_MASK,
                                               BLE_GAP_LE_PHY_2M_MASK, 0);
    delay(300);
  }
  if (cfg.txLevel)
    stats.powerRc = esp_ble_tx_power_set_enhanced(ESP_BLE_ENHANCED_PWR_TYPE_CONN, conn,
                                                   (esp_power_level_t)cfg.txLevel);
  if (!intervalMs) return;
  ble_gap_upd_params p{};
  p.itvl_min = p.itvl_max = intervalMs * 4 / 5;  // 1.25 ms units
  p.latency = cfg.latency;
  p.supervision_timeout = 400;
  // Avoid colliding with an initial update from the central. Never retry
  // during the measurement, and never infer acceptance from the return code.
  do {
    ++stats.attempts;
    stats.paramsRc = ble_gap_update_params(conn, &p);
    if (stats.paramsRc != BLE_HS_EBUSY && stats.paramsRc != BLE_HS_EALREADY) break;
    if (stats.attempts < 3) delay(400);
  } while (stats.attempts < 3 && subscriber.load() == conn);
}

// One readback-based retry in the setup window. A successful HCI command
// alone doesn't guarantee that the negotiated PHY or interval changed.
void benchBleConfirm(int intervalMs, int phy, BleStats &stats) {
  int conn = subscriber.load();
  ble_gap_conn_desc d{};
  if (conn < 0 || ble_gap_conn_find(conn, &d)) return;
  uint8_t tx, rx;
  if (phy == 2 && !ble_gap_read_le_phy(conn, &tx, &rx) && (tx != 2 || rx != 2)) {
    ++stats.phyAttempts;
    stats.phyRc = ble_gap_set_prefered_le_phy(conn, BLE_GAP_LE_PHY_2M_MASK,
                                             BLE_GAP_LE_PHY_2M_MASK, 0);
    delay(350);
  }
  if (intervalMs && subscriber.load() == conn && !ble_gap_conn_find(conn, &d) &&
      (d.conn_itvl != intervalMs * 4 / 5 || d.conn_latency != settings.latency)) {
    ble_gap_upd_params p{};
    p.itvl_min = p.itvl_max = intervalMs * 4 / 5;
    p.latency = settings.latency;
    p.supervision_timeout = 400;
    ++stats.attempts;
    stats.paramsRc = ble_gap_update_params(conn, &p);
  }
}

void benchBleSample(BleLink &link) {
  ble_gap_conn_desc d{};
  int conn = subscriber.load();
  link.rssi = 127; // HCI unavailable
  link.txLevel = ESP_PWR_LVL_INVALID;
  link.updates = updates.load();
  link.txOctets = txOctets.load();
  if (conn >= 0 && !ble_gap_conn_find(conn, &d)) {
    link.mtu = ble_att_mtu(conn);
    link.intervalUnits = d.conn_itvl;
    link.latency = d.conn_latency;
    link.timeout = d.supervision_timeout;
    link.txLevel = esp_ble_tx_power_get_enhanced(ESP_BLE_ENHANCED_PWR_TYPE_CONN, conn);
    int8_t rssi;
    if (!ble_gap_conn_rssi(conn, &rssi)) link.rssi = rssi;
    uint8_t tx, rx;
    if (!ble_gap_read_le_phy(conn, &tx, &rx)) {
      link.txPhy = tx;
      link.rxPhy = rx;
    }
  }
}

void benchBleStats(BleStats &stats) {
  benchBleSample(stats.end);
  stats.assessInit = assessInit;
  stats.retries = retries;
  stats.chunks = chunks;
  stats.backoffMs = backoffMs;
  stats.allocFailures = allocFailures;
}

// Request room for a full ATT value and protocol headers up front. On
// this S3 build that selects the existing 320-byte pool instead of chaining
// 256-byte blocks. Keep the standard allocator as the default control.
static os_mbuf *notification(const uint8_t *data, uint16_t len) {
  if (!settings.large) return ble_hs_mbuf_from_flat(data, len);
  constexpr uint16_t headroom = 20; // HCI, controller, L2CAP, ATT
  auto packet = os_msys_get_pkthdr(244 + headroom, 0);
  if (!packet) return nullptr;
  if (OS_MBUF_TRAILINGSPACE(packet) < headroom + len) {
    os_mbuf_free_chain(packet);
    return nullptr;
  }
  packet->om_data += headroom;
  if (os_mbuf_append(packet, data, len)) {
    os_mbuf_free_chain(packet);
    return nullptr;
  }
  return packet;
}

static bool sendChunks(const uint8_t *data, size_t len, uint32_t seq, uint32_t deadline) {
  uint8_t chunk[244];
  uint32_t offset = 0;
  // Back off only when the stack has no buffers. Reset after a successful chunk.
  uint32_t backoff = 1;
  int block = 0;
  auto waitForSpace = [&]() {
    ++retries;
    uint32_t ms = gap ? 5 : backoff;
    backoffMs += ms;
    delay(ms);
    if (backoff < 4) backoff *= 2;
  };
  while (offset < len && benchBleReady(true) && (int32_t)(deadline - millis()) > 0) {
    int conn = subscriber.load();
    if (conn < 0) return false;
    int mtu = ble_att_mtu(conn);
    if (mtu < 23) return false;
    size_t capacity = min((int)sizeof(chunk), mtu - 3) - 12;
    size_t n = min<size_t>(len - offset, capacity);
    uint32_t header[] = {seq, offset, (uint32_t)len};
    memcpy(chunk, header, 12);
    memcpy(chunk + 12, data + offset, n);
    // NimBLE takes ownership of the mbuf even if its queue is full.
    auto packet = notification(chunk, n + 12);
    if (!packet) { ++allocFailures; waitForSpace(); continue; }
    int rc = ble_gatts_notify_custom(conn, dataChar->getHandle(), packet);
    if (rc == BLE_HS_ENOMEM || rc == BLE_HS_EBUSY || rc == BLE_HS_EAGAIN) {
      waitForSpace();
      continue;
    }
    if (rc != 0) return false;
    backoff = 1;
    offset += n;
    ++chunks;
    if (gap) delay(gap);
    else if (settings.pace && ++block == settings.pace && offset < len) {
      block = 0;
      delay(1);
    }
  }
  return offset == len;
}

bool benchBleSend(const uint8_t *data, size_t len, uint32_t seq, uint32_t deadline) {
#if CONFIG_BT_CTRL_MODEM_SLEEP
  if (settings.sendSleep) return sendChunks(data, len, seq, deadline);
  // Keep the controller up for one frame, not one wakeup per notification.
  if (esp_bt_sleep_disable() != ESP_OK) return false;
  if (esp_bt_controller_is_sleeping()) esp_bt_controller_wakeup_request();
  bool ok = sendChunks(data, len, seq, deadline);
  return esp_bt_sleep_enable() == ESP_OK && ok;
#else
  return sendChunks(data, len, seq, deadline);
#endif
}

void benchBleEnd() {
  if (!server) return;
  ble_gap_event_listener_unregister(&listener);
  // Core 3.3.10 deletes the peer map before NimBLE's disconnect callback.
  // Stop the stack with the server still alive. Timer sleep then resets the heap.
  if (server->getConnectedCount()) {
    delay(100);  // drain final notifications
    server->disconnect(server->getConnId());
    for (int i = 0; i < 100 && server->getConnectedCount(); ++i) delay(10);
  }
  if (nimble_port_stop() == 0) nimble_port_deinit();
}
