#include "SparseFlow.h"
#include <math.h>

namespace {

constexpr int kSize = 128;
constexpr int kGrid = 16;
constexpr int kOutBytes = kGrid * kGrid * 2;
constexpr int kMaxSamples = 81;
constexpr float kMinEig = 25.0f;
constexpr float kMaxStep = 1.5f;
constexpr float kEps = 0.02f;
constexpr float kMaxDisp = 31.75f;

struct Workspace {
  uint8_t prev1[64 * 64];
  uint8_t curr1[64 * 64];
  uint8_t prev2[32 * 32];
  uint8_t curr2[32 * 32];
};

struct Sample {
  int8_t ox;
  int8_t oy;
  int16_t gx;
  int16_t gy;
  uint8_t it;
};

struct Patch {
  Sample s[kMaxSamples];
  int n;
  float gxx;
  float gxy;
  float gyy;
  float det;
};

static Workspace ws;
static Patch patch;
static_assert(sizeof(Workspace) + sizeof(Patch) <= 16384, "SparseFlow workspace too large");

static uint8_t downsample(const uint8_t *src, int size, int x, int y) {
  int x0 = x > 0 ? x - 1 : 0;
  int x2 = x + 1 < size ? x + 1 : size - 1;
  int y0 = y > 0 ? y - 1 : 0;
  int y2 = y + 1 < size ? y + 1 : size - 1;
  const uint8_t *r0 = src + y0 * size;
  const uint8_t *r1 = src + y * size;
  const uint8_t *r2 = src + y2 * size;
  int sum = r0[x0] + 2 * r0[x] + r0[x2] +
            2 * (r1[x0] + 2 * r1[x] + r1[x2]) +
            r2[x0] + 2 * r2[x] + r2[x2];
  return (uint8_t)((sum + 8) >> 4);
}

static void buildPyramid(const uint8_t *src, uint8_t *l1, uint8_t *l2) {
  for (int y = 0; y < 64; ++y)
    for (int x = 0; x < 64; ++x)
      l1[y * 64 + x] = downsample(src, 128, 2 * x, 2 * y);
  for (int y = 0; y < 32; ++y)
    for (int x = 0; x < 32; ++x)
      l2[y * 32 + x] = downsample(l1, 64, 2 * x, 2 * y);
}

static int gradX2(const uint8_t *img, int size, int x, int y) {
  const uint8_t *row = img + y * size;
  if (x > 0 && x + 1 < size) return (int)row[x + 1] - (int)row[x - 1];
  if (x > 0) return 2 * ((int)row[x] - (int)row[x - 1]);
  return 2 * ((int)row[x + 1] - (int)row[x]);
}

static int gradY2(const uint8_t *img, int size, int x, int y) {
  if (y > 0 && y + 1 < size)
    return (int)img[(y + 1) * size + x] - (int)img[(y - 1) * size + x];
  if (y > 0) return 2 * ((int)img[y * size + x] - (int)img[(y - 1) * size + x]);
  return 2 * ((int)img[(y + 1) * size + x] - (int)img[y * size + x]);
}

static bool preparePatch(const uint8_t *prev, int size, int cx, int cy, int radius) {
  float gxx = 0.0f, gxy = 0.0f, gyy = 0.0f;
  int n = 0;
  for (int oy = -radius; oy <= radius; ++oy) {
    int py = cy + oy;
    if (py < 0 || py >= size) continue;
    for (int ox = -radius; ox <= radius; ++ox) {
      int px = cx + ox;
      if (px < 0 || px >= size) continue;
      int gx = gradX2(prev, size, px, py);
      int gy = gradY2(prev, size, px, py);
      Sample &s = patch.s[n++];
      s.ox = (int8_t)ox;
      s.oy = (int8_t)oy;
      s.gx = (int16_t)gx;
      s.gy = (int16_t)gy;
      s.it = prev[py * size + px];
      gxx += (float)gx * gx;
      gxy += (float)gx * gy;
      gyy += (float)gy * gy;
    }
  }
  if (n < 9) return false;
  const float inv = 1.0f / n;
  const float a = gxx * inv;
  const float b = gxy * inv;
  const float c = gyy * inv;
  float disc = (a - c) * (a - c) + 4.0f * b * b;
  if (disc < 0.0f) disc = 0.0f;
  const float eig = 0.5f * (a + c - sqrtf(disc));
  if (eig < kMinEig) return false;
  patch.n = n;
  patch.gxx = gxx;
  patch.gxy = gxy;
  patch.gyy = gyy;
  patch.det = gxx * gyy - gxy * gxy;
  return patch.det > 1.0f;
}

static float sampleBilinear(const uint8_t *img, int size, float x, float y) {
  if (x < 0.0f) x = 0.0f;
  else if (x > (float)(size - 1)) x = (float)(size - 1);
  if (y < 0.0f) y = 0.0f;
  else if (y > (float)(size - 1)) y = (float)(size - 1);
  int x0 = (int)x;
  int y0 = (int)y;
  int x1 = x0 + 1 < size ? x0 + 1 : x0;
  int y1 = y0 + 1 < size ? y0 + 1 : y0;
  float fx = x - (float)x0;
  float fy = y - (float)y0;
  const uint8_t *r0 = img + y0 * size;
  const uint8_t *r1 = img + y1 * size;
  float top = (float)r0[x0] + fx * ((float)r0[x1] - (float)r0[x0]);
  float bottom = (float)r1[x0] + fx * ((float)r1[x1] - (float)r1[x0]);
  return top + fy * (bottom - top);
}

static bool refineLevel(const uint8_t *prev, const uint8_t *curr, int size,
                        int cx, int cy, int radius, int iterations,
                        float &dx, float &dy) {
  if (!preparePatch(prev, size, cx, cy, radius)) return false;
  const float invDet = 1.0f / patch.det;
  const float ixx = patch.gyy * invDet;
  const float ixy = -patch.gxy * invDet;
  const float iyy = patch.gxx * invDet;
  for (int it = 0; it < iterations; ++it) {
    float bx = 0.0f, by = 0.0f;
    for (int i = 0; i < patch.n; ++i) {
      const Sample &s = patch.s[i];
      float wx = (float)(cx + s.ox) + dx;
      float wy = (float)(cy + s.oy) + dy;
      float w = sampleBilinear(curr, size, wx, wy);
      float e = (float)s.it - w;
      bx += (float)s.gx * e;
      by += (float)s.gy * e;
    }
    bx *= 2.0f;
    by *= 2.0f;
    float ddx = ixx * bx + ixy * by;
    float ddy = ixy * bx + iyy * by;
    if (ddx != ddx || ddy != ddy) return false;
    if (ddx > kMaxStep) ddx = kMaxStep;
    else if (ddx < -kMaxStep) ddx = -kMaxStep;
    if (ddy > kMaxStep) ddy = kMaxStep;
    else if (ddy < -kMaxStep) ddy = -kMaxStep;
    dx += ddx;
    dy += ddy;
    if (ddx > -kEps && ddx < kEps && ddy > -kEps && ddy < kEps) break;
  }
  const float hi = (float)(size - 1);
  const float tol = 0.25f * (float)size / (float)kSize;
  for (int i = 0; i < patch.n; ++i) {
    float wx = (float)(cx + patch.s[i].ox) + dx;
    float wy = (float)(cy + patch.s[i].oy) + dy;
    if (wx < -tol || wx > hi + tol || wy < -tol || wy > hi + tol) return false;
  }
  return true;
}

static int quantize(float v) {
  float s = v * 4.0f;
  int q = (int)(s >= 0.0f ? s + 0.5f : s - 0.5f);
  if (q > 127) q = 127;
  else if (q < -127) q = -127;
  return q;
}

}

int sparseFlow128(const uint8_t *prev, const uint8_t *curr, int8_t *xy) {
  if (!xy) return 0;
  for (int i = 0; i < kOutBytes; ++i) xy[i] = -128;
  if (!prev || !curr) return 0;
  buildPyramid(prev, ws.prev1, ws.prev2);
  buildPyramid(curr, ws.curr1, ws.curr2);

  int valid = 0;
  for (int gy = 0; gy < kGrid; ++gy) {
    int cy = 4 + gy * 8;
    for (int gx = 0; gx < kGrid; ++gx) {
      int cx = 4 + gx * 8;
      float fullDx = 0.0f, fullDy = 0.0f;
      float dx = 0.0f, dy = 0.0f;
      if (refineLevel(ws.prev2, ws.curr2, 32, cx >> 2, cy >> 2, 2, 5, dx, dy)) {
        fullDx = dx * 4.0f;
        fullDy = dy * 4.0f;
      }
      dx = fullDx * 0.5f;
      dy = fullDy * 0.5f;
      if (refineLevel(ws.prev1, ws.curr1, 64, cx >> 1, cy >> 1, 3, 4, dx, dy)) {
        fullDx = dx * 2.0f;
        fullDy = dy * 2.0f;
      }
      dx = fullDx;
      dy = fullDy;
      if (!refineLevel(prev, curr, kSize, cx, cy, 4, 3, dx, dy)) continue;
      if (!(dx >= -kMaxDisp && dx <= kMaxDisp && dy >= -kMaxDisp && dy <= kMaxDisp)) continue;
      int idx = (gy * kGrid + gx) * 2;
      xy[idx] = (int8_t)quantize(dx);
      xy[idx + 1] = (int8_t)quantize(dy);
      ++valid;
    }
  }
  return valid;
}
