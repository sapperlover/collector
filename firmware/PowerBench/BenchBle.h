#pragma once
#include <Arduino.h>
#ifndef BENCH_BLE_ASSESS
#define BENCH_BLE_ASSESS 0
#endif
bool benchBleBegin(const char *name, bool noAssess);
bool benchBleReady(bool requireNotify);
bool benchBleSend(const uint8_t *data, size_t len, uint32_t seq, uint32_t deadline);
struct BleConfig {
  int latency, txLevel, sendSleep, pace, large, release, noAssess;
};
struct BleLink {
  int intervalUnits, latency, timeout, txLevel, rssi, txPhy, rxPhy, mtu, txOctets;
  uint32_t updates;
};
struct BleStats {
  int phyRc, dleRc, paramsRc, powerRc, attempts, phyAttempts, assessInit;
  uint32_t releases, busyReleases;
  uint32_t retries, chunks, backoffMs, allocFailures;
  BleLink start, end;
};
void benchBleConfigure(int gapMs, int intervalMs, int phy, const BleConfig &cfg, BleStats &stats);
void benchBleConfirm(int intervalMs, int phy, BleStats &stats);
void benchBleSample(BleLink &link);
void benchBleStats(BleStats &stats);
void benchBleEnd();
