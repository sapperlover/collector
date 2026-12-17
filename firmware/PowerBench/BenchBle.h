#pragma once
#include <Arduino.h>
bool benchBleBegin(const char *name);
bool benchBleReady(bool requireNotify);
bool benchBleSend(const uint8_t *data, size_t len, uint32_t seq, uint32_t deadline);
void benchBleConfigure(int gapMs, int intervalMs, int phy, int &phyRc, int &dleRc);
void benchBleStats(int &mtu, int &intervalUnits, uint32_t &retries, int &txPhy, int &rxPhy);
void benchBleEnd();
