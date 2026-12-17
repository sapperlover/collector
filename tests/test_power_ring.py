import ctypes
from pathlib import Path
import random
import shutil
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]
HEADER_DIR = ROOT / "firmware" / "PowerBench"
GUARD = 0xA5
HEADER_BYTES = 8

WRAPPER = r'''
#include "JpegRing.h"
#include <string.h>

struct RingHandle {
  JpegRing ring;
  uint8_t *buffer;
  size_t capacity;
};

extern "C" {

RingHandle *ring_new() {
  RingHandle *handle = new RingHandle();
  handle->buffer = 0;
  handle->capacity = 0;
  return handle;
}

void ring_free(RingHandle *handle) {
  if (!handle) return;
  delete[] handle->buffer;
  delete handle;
}

int ring_init(RingHandle *handle, size_t capacity) {
  if (!handle) return 0;
  delete[] handle->buffer;
  handle->buffer = 0;
  handle->capacity = capacity;
  if (capacity > 0) {
    handle->buffer = new uint8_t[capacity];
    memset(handle->buffer, 0xCD, capacity);
  }
  handle->ring.init(handle->buffer, capacity);
  return 1;
}

void ring_init_null(RingHandle *handle, size_t capacity) {
  if (!handle) return;
  delete[] handle->buffer;
  handle->buffer = 0;
  handle->capacity = 0;
  handle->ring.init(0, capacity);
}

int ring_push(RingHandle *handle, uint32_t seq, const uint8_t *data, size_t len) {
  if (!handle) return 0;
  return handle->ring.push(seq, data, len) ? 1 : 0;
}

int ring_read(RingHandle *handle, uint32_t seq, uint8_t *dst, size_t capacity,
              size_t *len) {
  size_t actual = 0;
  int ok = handle && handle->ring.read(seq, dst, capacity, actual) ? 1 : 0;
  if (len) *len = actual;
  return ok;
}

uint32_t ring_count(RingHandle *handle) {
  return handle ? handle->ring.count() : 0;
}

uint32_t ring_oldest(RingHandle *handle) {
  return handle ? handle->ring.oldest() : 0;
}

size_t ring_used(RingHandle *handle) {
  return handle ? handle->ring.used() : 0;
}

const uint8_t *ring_buffer(RingHandle *handle) {
  return handle ? handle->buffer : 0;
}

size_t ring_capacity(RingHandle *handle) {
  return handle ? handle->capacity : 0;
}

}
'''


def pattern(seq, length):
    return bytes((seq * 37 + index * 11) & 0xFF for index in range(length))


class JpegRingTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if not shutil.which("g++"):
            raise unittest.SkipTest("g++ is required")
        cls._tmp = tempfile.TemporaryDirectory()
        tmp = Path(cls._tmp.name)
        wrapper = tmp / "wrapper.cpp"
        library = tmp / "libjpegring.so"
        wrapper.write_text(WRAPPER)
        subprocess.run(
            [
                "g++", "-std=c++11", "-O2", "-Wall", "-Wextra", "-Werror",
                "-pedantic", "-shared", "-fPIC", "-I", str(HEADER_DIR),
                str(wrapper), "-o", str(library),
            ],
            check=True,
            capture_output=True,
            text=True,
        )
        cls._lib = ctypes.CDLL(str(library))
        cls._configure(cls._lib)

    @staticmethod
    def _configure(lib):
        lib.ring_new.restype = ctypes.c_void_p
        lib.ring_free.argtypes = [ctypes.c_void_p]
        lib.ring_init.argtypes = [ctypes.c_void_p, ctypes.c_size_t]
        lib.ring_init.restype = ctypes.c_int
        lib.ring_init_null.argtypes = [ctypes.c_void_p, ctypes.c_size_t]
        lib.ring_push.argtypes = [
            ctypes.c_void_p, ctypes.c_uint32, ctypes.c_void_p, ctypes.c_size_t,
        ]
        lib.ring_push.restype = ctypes.c_int
        lib.ring_read.argtypes = [
            ctypes.c_void_p, ctypes.c_uint32, ctypes.c_void_p, ctypes.c_size_t,
            ctypes.POINTER(ctypes.c_size_t),
        ]
        lib.ring_read.restype = ctypes.c_int
        lib.ring_count.argtypes = [ctypes.c_void_p]
        lib.ring_count.restype = ctypes.c_uint32
        lib.ring_oldest.argtypes = [ctypes.c_void_p]
        lib.ring_oldest.restype = ctypes.c_uint32
        lib.ring_used.argtypes = [ctypes.c_void_p]
        lib.ring_used.restype = ctypes.c_size_t
        lib.ring_buffer.argtypes = [ctypes.c_void_p]
        lib.ring_buffer.restype = ctypes.c_void_p
        lib.ring_capacity.argtypes = [ctypes.c_void_p]
        lib.ring_capacity.restype = ctypes.c_size_t

    @classmethod
    def tearDownClass(cls):
        if hasattr(cls, "_tmp"):
            cls._tmp.cleanup()

    def new_ring(self, capacity=None):
        ring = self._lib.ring_new()
        self.assertIsNotNone(ring)
        self.addCleanup(self._lib.ring_free, ring)
        if capacity is not None:
            self.assertEqual(self._lib.ring_init(ring, capacity), 1)
        return ring

    def state(self, ring):
        return (
            self._lib.ring_count(ring),
            self._lib.ring_oldest(ring),
            self._lib.ring_used(ring),
        )

    def raw_memory(self, ring):
        capacity = self._lib.ring_capacity(ring)
        pointer = self._lib.ring_buffer(ring)
        if not capacity or not pointer:
            return b""
        return ctypes.string_at(pointer, capacity)

    def push(self, ring, seq, payload):
        if payload is None:
            return bool(self._lib.ring_push(ring, seq, None, 0))
        size = len(payload)
        if size == 0:
            dummy = ctypes.c_uint8(0)
            pointer = ctypes.cast(ctypes.byref(dummy), ctypes.c_void_p)
            return bool(self._lib.ring_push(ring, seq, pointer, 0))
        buffer = (ctypes.c_uint8 * size).from_buffer_copy(payload)
        pointer = ctypes.cast(buffer, ctypes.c_void_p)
        return bool(self._lib.ring_push(ring, seq, pointer, size))

    def push_raw(self, ring, seq, pointer, length):
        return bool(self._lib.ring_push(ring, seq, pointer, length))

    def read_raw(self, ring, seq, dst_pointer, capacity):
        length = ctypes.c_size_t(0x5A5A5A5A)
        ok = self._lib.ring_read(ring, seq, dst_pointer, capacity, ctypes.byref(length))
        return bool(ok), length.value

    def read_frame(self, ring, seq, capacity):
        total = capacity + 2 * GUARD
        buffer = (ctypes.c_uint8 * total)(*([GUARD] * total))
        pointer = ctypes.c_void_p(ctypes.addressof(buffer) + GUARD)
        ok, length = self.read_raw(ring, seq, pointer, capacity)
        raw = bytes(buffer)
        self.assertEqual(raw[:GUARD], bytes([GUARD]) * GUARD)
        self.assertEqual(raw[GUARD + capacity:], bytes([GUARD]) * GUARD)
        return ok, length, raw[GUARD:GUARD + capacity]

    def assert_frame(self, ring, seq, payload, capacity=None):
        capacity = len(payload) if capacity is None else capacity
        ok, length, data = self.read_frame(ring, seq, capacity)
        self.assertTrue(ok, f"sequence {seq} should be readable")
        self.assertEqual(length, len(payload))
        self.assertEqual(data[:length], payload)
        self.assertEqual(data[length:], bytes([GUARD]) * (capacity - length))

    def assert_missing(self, ring, seq, capacity=64):
        ok, length, data = self.read_frame(ring, seq, capacity)
        self.assertFalse(ok)
        self.assertEqual(length, 0)
        self.assertEqual(data, bytes([GUARD]) * capacity)

    def test_default_constructed_and_null_init_are_safe(self):
        ring = self.new_ring()
        self.assertEqual(self.state(ring), (0, 0, 0))
        self.assertFalse(self.push(ring, 1, b"x"))
        self.assertFalse(self.push(ring, 1, b""))
        self.assert_missing(ring, 1)
        self.assertEqual(self.state(ring), (0, 0, 0))

        null_ring = self.new_ring()
        self._lib.ring_init_null(null_ring, 64)
        self.assertEqual(self.state(null_ring), (0, 0, 0))
        self.assertFalse(self.push(null_ring, 1, b"x"))
        self.assert_missing(null_ring, 1)

    def test_byte_exact_history_and_retrieval_by_sequence(self):
        ring = self.new_ring(4096)
        rng = random.Random(20261217)
        payloads = [
            bytes(range(256)),
            b"\x00" * 17,
            b"\xff" * 33,
            bytes([0, 255, 128, 1, 254]) * 10,
            bytes(rng.randrange(256) for _ in range(97)),
        ]
        used = 0
        for seq, payload in enumerate(payloads, 1):
            self.assertTrue(self.push(ring, seq, payload))
            used += HEADER_BYTES + len(payload)
            self.assertEqual(self.state(ring), (seq, 1, used))

        for seq in (4, 1, 5, 2, 3):
            payload = payloads[seq - 1]
            self.assert_frame(ring, seq, payload)
            self.assert_frame(ring, seq, payload, len(payload) + 13)

        for seq in (0, 6, 123456):
            self.assert_missing(ring, seq, 32)

    def test_header_and_payload_wrap_across_tail(self):
        ring = self.new_ring(64)
        self.assertTrue(self.push(ring, 1, pattern(1, 20)))
        self.assertTrue(self.push(ring, 2, pattern(2, 20)))
        self.assertEqual(self.state(ring), (2, 1, 56))
        self.assertTrue(self.push(ring, 3, pattern(3, 4)))
        self.assertEqual(self.state(ring), (2, 2, 40))
        self.assert_missing(ring, 1)
        self.assert_frame(ring, 2, pattern(2, 20))
        self.assert_frame(ring, 3, pattern(3, 4))

        ring = self.new_ring(48)
        self.assertTrue(self.push(ring, 1, pattern(1, 12)))
        self.assertTrue(self.push(ring, 2, pattern(2, 16)))
        self.assertEqual(self.state(ring), (2, 1, 44))
        self.assertTrue(self.push(ring, 3, pattern(3, 2)))
        self.assertEqual(self.state(ring), (2, 2, 34))
        self.assert_missing(ring, 1)
        self.assert_frame(ring, 2, pattern(2, 16))
        self.assert_frame(ring, 3, pattern(3, 2))

    def test_split_free_space_wrap_without_eviction(self):
        ring = self.new_ring(64)
        for seq in range(1, 5):
            self.assertTrue(self.push(ring, seq, bytes([64 + seq]) * 4))
        self.assertEqual(self.state(ring), (4, 1, 48))

        self.assertTrue(self.push(ring, 5, pattern(5, 20)))
        self.assertEqual(self.state(ring), (4, 2, 64))
        self.assertTrue(self.push(ring, 6, bytes([70]) * 4))
        self.assertEqual(self.state(ring), (4, 3, 64))

        self.assertTrue(self.push(ring, 7, pattern(7, 12)))
        self.assertEqual(self.state(ring), (3, 5, 60))
        self.assertTrue(self.push(ring, 8, b""))
        self.assertEqual(self.state(ring), (3, 6, 40))

        self.assertTrue(self.push(ring, 9, pattern(9, 12)))
        self.assertEqual(self.state(ring), (4, 6, 60))
        for seq in range(1, 6):
            self.assert_missing(ring, seq)
        self.assert_frame(ring, 6, bytes([70]) * 4)
        self.assert_frame(ring, 7, pattern(7, 12))
        self.assert_frame(ring, 8, b"")
        self.assert_frame(ring, 9, pattern(9, 12))

    def test_complete_frame_eviction_is_fifo_and_exact(self):
        capacity = 64
        ring = self.new_ring(capacity)
        rng = random.Random(77)
        retained = []
        payloads = {}
        used = 0
        for seq in range(1, 81):
            length = (seq * 7) % 17
            payload = bytes(rng.randrange(256) for _ in range(length))
            record = HEADER_BYTES + length
            evicted = []
            while used + record > capacity:
                oldest = retained.pop(0)
                used -= HEADER_BYTES + len(payloads[oldest])
                evicted.append(oldest)
            self.assertTrue(self.push(ring, seq, payload))
            payloads[seq] = payload
            retained.append(seq)
            used += record

            self.assertEqual(retained, list(range(retained[0], seq + 1)))
            self.assertEqual(self.state(ring), (len(retained), retained[0], used))
            self.assertEqual(
                used, sum(HEADER_BYTES + len(payloads[item]) for item in retained))
            for gone in evicted:
                self.assert_missing(ring, gone, capacity)
            for kept in retained:
                self.assert_frame(ring, kept, payloads[kept])

    def test_oversized_and_invalid_push_preserve_state_and_memory(self):
        capacity = 64
        ring = self.new_ring(capacity)
        self.assertTrue(self.push(ring, 1, b"alpha"))
        self.assertTrue(self.push(ring, 2, b"beta-bytes"))
        before_state = self.state(ring)
        before_memory = self.raw_memory(ring)

        oversized = bytes([0x99]) * (capacity - HEADER_BYTES + 1)
        oversized_buffer = (ctypes.c_uint8 * len(oversized)).from_buffer_copy(oversized)
        oversized_pointer = ctypes.cast(oversized_buffer, ctypes.c_void_p)
        tiny = ctypes.c_uint8(1)
        tiny_pointer = ctypes.cast(ctypes.byref(tiny), ctypes.c_void_p)

        self.assertFalse(self.push_raw(ring, 3, oversized_pointer, len(oversized)))
        self.assertFalse(self.push_raw(ring, 3, tiny_pointer, 1 << 40))
        self.assertFalse(self.push_raw(ring, 3, None, 5))
        self.assertFalse(self.push_raw(ring, 0, tiny_pointer, 1))
        self.assertFalse(self.push_raw(ring, 2, tiny_pointer, 1))
        self.assertFalse(self.push_raw(ring, 1, tiny_pointer, 1))

        self.assertEqual(self.state(ring), before_state)
        self.assertEqual(self.raw_memory(ring), before_memory)
        self.assert_frame(ring, 1, b"alpha")
        self.assert_frame(ring, 2, b"beta-bytes")

        largest = pattern(3, capacity - HEADER_BYTES)
        self.assertTrue(self.push(ring, 3, largest))
        self.assertEqual(self.state(ring), (1, 3, capacity))
        self.assert_missing(ring, 1)
        self.assert_missing(ring, 2)
        self.assert_frame(ring, 3, largest)

    def test_boundary_capacities_and_read_failure_guards(self):
        for capacity in (1, 7):
            ring = self.new_ring(capacity)
            self.assertEqual(self.state(ring), (0, 0, 0))
            self.assertFalse(self.push(ring, 1, b""))
            self.assertFalse(self.push(ring, 1, b"x"))
            self.assertEqual(self.state(ring), (0, 0, 0))

        ring = self.new_ring(HEADER_BYTES)
        self.assertTrue(self.push(ring, 1, b""))
        self.assertEqual(self.state(ring), (1, 1, HEADER_BYTES))
        self.assert_frame(ring, 1, b"", 0)
        ok, length = self.read_raw(ring, 1, None, 0)
        self.assertTrue(ok)
        self.assertEqual(length, 0)
        self.assertTrue(self.push(ring, 2, b""))
        self.assertEqual(self.state(ring), (1, 2, HEADER_BYTES))
        self.assert_missing(ring, 1, 1)
        self.assertFalse(self.push(ring, 3, b"x"))
        self.assertEqual(self.state(ring), (1, 2, HEADER_BYTES))
        self.assert_frame(ring, 2, b"", 0)

        ring = self.new_ring(64)
        payload = pattern(1, 10)
        self.assertTrue(self.push(ring, 1, payload))
        self.assertFalse(self.read_raw(ring, 1, None, 10)[0])

        for capacity in (0, 9):
            ok, length, data = self.read_frame(ring, 1, capacity)
            self.assertFalse(ok)
            self.assertEqual(length, 0)
            self.assertEqual(data, bytes([GUARD]) * capacity)
        self.assert_frame(ring, 1, payload, 10)
        self.assert_frame(ring, 1, payload, 16)

        self.assertEqual(self._lib.ring_init(ring, 32), 1)
        self.assertEqual(self.state(ring), (0, 0, 0))
        self.assert_missing(ring, 1)
        self.assertTrue(self.push(ring, 1, b"fresh"))
        self.assertEqual(self.state(ring), (1, 1, HEADER_BYTES + 5))
        self.assert_frame(ring, 1, b"fresh")

    def test_source_buffer_reuse_does_not_dangle(self):
        ring = self.new_ring(256)
        source = (ctypes.c_uint8 * 16)(*range(16))
        pointer = ctypes.cast(source, ctypes.c_void_p)
        self.assertTrue(self.push_raw(ring, 1, pointer, 16))
        for index in range(16):
            source[index] = 0xEE
        self.assert_frame(ring, 1, bytes(range(16)))


if __name__ == "__main__":
    unittest.main()
