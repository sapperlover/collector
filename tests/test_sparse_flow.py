import ctypes
import math
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]
WIDTH = 128
PIXELS = WIDTH * WIDTH
OUT_BYTES = 16 * 16 * 2
GUARD = 32

WRAPPER = r'''
#include "SparseFlow.h"
extern "C" int call_sparse_flow(const uint8_t *prev, const uint8_t *curr, int8_t *xy) {
  return sparseFlow128(prev, curr, xy);
}
'''


def render_texture(shift_x=0.0, shift_y=0.0):
    image = bytearray(PIXELS)
    for y in range(WIDTH):
        yy = y - shift_y
        row = y * WIDTH
        for x in range(WIDTH):
            xx = x - shift_x
            value = (
                128.0
                + 36.0 * math.sin(0.17 * xx + 0.11 * yy)
                + 32.0 * math.cos(0.13 * xx - 0.27 * yy + 0.4)
                + 26.0 * math.sin(0.39 * xx + 0.23 * yy + 1.1)
                + 20.0 * math.cos(0.53 * xx - 0.41 * yy)
                + 12.0 * math.sin(0.31 * xx + 0.47 * yy + 0.2)
            )
            image[row + x] = max(0, min(255, int(round(value))))
    return image


class SparseFlowTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if not shutil.which("g++"):
            raise unittest.SkipTest("g++ is required")
        cls._tmp = tempfile.TemporaryDirectory()
        tmp = Path(cls._tmp.name)
        wrapper = tmp / "wrapper.cpp"
        library = tmp / "libsparseflow.so"
        wrapper.write_text(WRAPPER)
        subprocess.run(
            [
                "g++", "-O2", "-std=c++11", "-shared", "-fPIC",
                "-I", str(ROOT / "firmware" / "PowerBench"),
                str(ROOT / "firmware" / "PowerBench" / "SparseFlow.cpp"),
                str(wrapper), "-o", str(library), "-lm",
            ],
            check=True,
            capture_output=True,
            text=True,
        )
        cls._lib = ctypes.CDLL(str(library))
        cls._lib.call_sparse_flow.argtypes = [
            ctypes.POINTER(ctypes.c_uint8),
            ctypes.POINTER(ctypes.c_uint8),
            ctypes.POINTER(ctypes.c_int8),
        ]
        cls._lib.call_sparse_flow.restype = ctypes.c_int

    @classmethod
    def tearDownClass(cls):
        if hasattr(cls, "_tmp"):
            cls._tmp.cleanup()

    def run_flow(self, prev, curr):
        prev_array = (ctypes.c_uint8 * PIXELS).from_buffer_copy(bytes(prev))
        curr_array = (ctypes.c_uint8 * PIXELS).from_buffer_copy(bytes(curr))
        out_array = (ctypes.c_int8 * (OUT_BYTES + 2 * GUARD))(*([0x5A] * (OUT_BYTES + 2 * GUARD)))
        out_ptr = ctypes.cast(ctypes.byref(out_array, GUARD), ctypes.POINTER(ctypes.c_int8))
        count = self._lib.call_sparse_flow(prev_array, curr_array, out_ptr)
        self.assertEqual(list(out_array[:GUARD]), [0x5A] * GUARD)
        self.assertEqual(list(out_array[GUARD + OUT_BYTES:]), [0x5A] * GUARD)
        raw = list(out_array[GUARD:GUARD + OUT_BYTES])
        pairs = []
        for i in range(0, OUT_BYTES, 2):
            dx, dy = raw[i], raw[i + 1]
            if dx == -128 or dy == -128:
                self.assertEqual((dx, dy), (-128, -128), f"malformed invalid pair at {i // 2}")
                pairs.append(None)
            else:
                self.assertTrue(-127 <= dx <= 127, dx)
                self.assertTrue(-127 <= dy <= 127, dy)
                pairs.append((dx, dy))
        self.assertEqual(count, sum(pair is not None for pair in pairs))
        self.assertTrue(0 <= count <= 256)
        return count, pairs

    def test_flat_and_low_texture_are_invalid(self):
        flat_prev = bytearray([96]) * PIXELS
        flat_curr = bytearray([160]) * PIXELS
        count, pairs = self.run_flow(flat_prev, flat_curr)
        self.assertEqual(count, 0)
        self.assertTrue(all(pair is None for pair in pairs))

        ramp = bytearray(PIXELS)
        for y in range(WIDTH):
            for x in range(WIDTH):
                ramp[y * WIDTH + x] = x * 2
        count, pairs = self.run_flow(ramp, ramp)
        self.assertEqual(count, 0)
        self.assertTrue(all(pair is None for pair in pairs))

    def test_stationary_texture_returns_zero_flow(self):
        texture = render_texture()
        count, pairs = self.run_flow(texture, texture)
        self.assertEqual(count, 256)
        valid = [pair for pair in pairs if pair is not None]
        self.assertTrue(all(pair == (0, 0) for pair in valid))

    def test_synthetic_translation_direction_and_magnitude(self):
        prev = render_texture()
        for shift_x, shift_y in ((3.0, 0.0), (-2.0, 3.0), (4.0, -3.0), (1.5, -0.75)):
            with self.subTest(shift=(shift_x, shift_y)):
                curr = render_texture(shift_x, shift_y)
                count, pairs = self.run_flow(prev, curr)
                self.assertGreaterEqual(count, 200)
                expected_x = shift_x * 4.0
                expected_y = shift_y * 4.0
                errors = []
                interior_valid = 0
                for gy in range(2, 14):
                    for gx in range(2, 14):
                        pair = pairs[gy * 16 + gx]
                        if pair is None:
                            continue
                        interior_valid += 1
                        errors.append((abs(pair[0] - expected_x), abs(pair[1] - expected_y)))
                self.assertGreaterEqual(interior_valid, 135)
                err_x = sorted(ex for ex, _ in errors)
                err_y = sorted(ey for _, ey in errors)
                self.assertLessEqual(err_x[len(err_x) // 2], 1.0)
                self.assertLessEqual(err_y[len(err_y) // 2], 1.0)
                within_two = sum(ex <= 2.0 and ey <= 2.0 for ex, ey in errors)
                self.assertGreaterEqual(within_two / len(errors), 0.9)
                mean_x = sum(pairs[gy * 16 + gx][0] for gy in range(2, 14)
                             for gx in range(2, 14) if pairs[gy * 16 + gx] is not None) / interior_valid
                mean_y = sum(pairs[gy * 16 + gx][1] for gy in range(2, 14)
                             for gx in range(2, 14) if pairs[gy * 16 + gx] is not None) / interior_valid
                if abs(shift_x) >= 1.0:
                    self.assertGreater(mean_x * shift_x, 0.0)
                if abs(shift_y) >= 0.5:
                    self.assertGreater(mean_y * shift_y, 0.0)
                self.assertAlmostEqual(mean_x, expected_x, delta=2.0)
                self.assertAlmostEqual(mean_y, expected_y, delta=2.0)

    def test_out_of_bounds_shift_keeps_output_valid(self):
        prev = render_texture()
        for shift_x, shift_y in ((3.0, 0.0), (-2.0, 3.0)):
            with self.subTest(border_shift=(shift_x, shift_y)):
                curr = render_texture(shift_x, shift_y)
                count, pairs = self.run_flow(prev, curr)
                self.assertGreaterEqual(count, 200)
                if shift_x > 0:
                    for gy in range(16):
                        self.assertIsNone(pairs[gy * 16 + 15])
                if shift_x < 0:
                    for gy in range(16):
                        self.assertIsNone(pairs[gy * 16])
                if shift_y > 0:
                    for gx in range(16):
                        self.assertIsNone(pairs[15 * 16 + gx])
        for shift_x, shift_y in ((40.0, -36.0), (-50.0, 45.0), (0.0, 70.0)):
            with self.subTest(shift=(shift_x, shift_y)):
                curr = render_texture(shift_x, shift_y)
                count, pairs = self.run_flow(prev, curr)
                self.assertTrue(0 <= count <= 256)
                for pair in pairs:
                    if pair is not None:
                        self.assertTrue(-127 <= pair[0] <= 127)
                        self.assertTrue(-127 <= pair[1] <= 127)


if __name__ == "__main__":
    unittest.main()
