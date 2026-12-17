#include "BenchBle.h"
#include <BLEDevice.h>
#include <BLEServer.h>
#include <esp_bt.h>
#include <atomic>
#include <nimble/nimble_port.h>

namespace {
constexpr char serviceId[] = "fdf231ae-0707-4861-bb60-e4b0d7b6f001";
constexpr char dataId[] = "fdf231ae-0707-4861-bb60-e4b0d7b6f002";
BLEServer *server;
BLECharacteristic *dataChar;
std::atomic<int> subscriber{-1};
int gap = 4;
uint32_t retries;

class Subscription : public BLECharacteristicCallbacks {
  void onSubscribe(BLECharacteristic *, ble_gap_conn_desc *desc, uint16_t flags) override {
    subscriber = (flags & 1) ? (int)desc->conn_handle : -1;
  }
};
Subscription subscription;
}

bool benchBleBegin(const char *name) {
  if (!BLEDevice::init(name)) return false;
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

void benchBleConfigure(int gapMs, int intervalMs, int phy, int &phyRc, int &dleRc) {
  gap = gapMs;
  if (phy == 2) {
    // Let the central finish its initial connection procedures before requesting 2M.
    delay(300);
    int conn = subscriber.load();
    dleRc = ble_gap_set_data_len(conn, 251, 2120);
    delay(200);
    phyRc = ble_gap_set_prefered_le_phy(conn, BLE_GAP_LE_PHY_2M_MASK,
                                       BLE_GAP_LE_PHY_2M_MASK, 0);
    delay(300);
  }
  if (!intervalMs) return;
  ble_gap_upd_params p{};
  p.itvl_min = p.itvl_max = intervalMs * 4 / 5;  // 1.25 ms units
  p.supervision_timeout = 400;
  // A central can decline. Report the negotiated interval, never assume success.
  ble_gap_update_params(subscriber.load(), &p);
}

void benchBleStats(int &mtu, int &intervalUnits, uint32_t &retryCount, int &txPhy, int &rxPhy) {
  ble_gap_conn_desc d{};
  int conn = subscriber.load();
  if (conn >= 0 && !ble_gap_conn_find(conn, &d)) {
    mtu = ble_att_mtu(conn);
    intervalUnits = d.conn_itvl;
    uint8_t tx, rx;
    if (!ble_gap_read_le_phy(conn, &tx, &rx)) {
      txPhy = tx;
      rxPhy = rx;
    }
  }
  retryCount = retries;
}

static bool sendChunks(const uint8_t *data, size_t len, uint32_t seq, uint32_t deadline) {
  uint8_t chunk[244];
  uint32_t offset = 0;
  // Back off only when the stack has no buffers. Reset after a successful chunk.
  uint32_t backoff = 1;
  auto waitForSpace = [&]() {
    ++retries;
    delay(gap ? 5 : backoff);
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
    auto packet = ble_hs_mbuf_from_flat(chunk, n + 12);
    if (!packet) { waitForSpace(); continue; }
    int rc = ble_gatts_notify_custom(conn, dataChar->getHandle(), packet);
    if (rc == BLE_HS_ENOMEM || rc == BLE_HS_EBUSY || rc == BLE_HS_EAGAIN) {
      waitForSpace();
      continue;
    }
    if (rc != 0) return false;
    backoff = 1;
    offset += n;
    if (gap) delay(gap);
  }
  return offset == len;
}

bool benchBleSend(const uint8_t *data, size_t len, uint32_t seq, uint32_t deadline) {
#if CONFIG_BT_CTRL_MODEM_SLEEP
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
  // Core 3.3.10 deletes the peer map before NimBLE's disconnect callback.
  // Stop the stack with the server still alive. Timer sleep then resets the heap.
  if (server->getConnectedCount()) {
    delay(100);  // drain final notifications
    server->disconnect(server->getConnId());
    for (int i = 0; i < 100 && server->getConnectedCount(); ++i) delay(10);
  }
  if (nimble_port_stop() == 0) nimble_port_deinit();
}
