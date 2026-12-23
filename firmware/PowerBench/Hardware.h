#pragma once
#include <Arduino.h>
#include <esp_camera.h>

bool cameraOn(int size, int quality, bool continuous, int xclk, int pllDiv, bool gray = false);
bool cameraClock(bool enable);
bool cameraOff(bool standby = false);
struct MicCounts {
  uint32_t samples, errors, overflows, changing;
};
bool micOn(bool drain = false);
MicCounts micCounts();
void micOff();
bool prepareSelector(bool vga);
int frameChange(camera_fb_t *frame, int threshold);

bool cameraStandby(bool standby);
bool prepareExposure(int mode, int &hts, int &vts, int &lines, int &gain16);
bool prepareTiming(int milliFps, int xclk, int pllDiv, int &hts, int &vts);
bool beginCounting();
int endCounting();
