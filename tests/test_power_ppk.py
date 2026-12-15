import json
import sys
import threading
import time
import types
import unittest
from unittest import mock

import power_benchmark.ppk as ppk


class FakeSerial:
    def __init__(self):
        self.closed = False
        self.close_calls = 0

    def close(self):
        self.close_calls += 1
        self.closed = True


class FakeClock:
    def __init__(self, now):
        self.now = now

    def __call__(self):
        return self.now


def make_fake_api_class(
    batches,
    clock,
    *,
    start_error=None,
    stop_error=None,
    fail_read_at=None,
):
    class FakePPK2API:
        instances = []

        def __init__(self, port, **kwargs):
            FakePPK2API.instances.append(self)
            self.port = port
            self.kwargs = kwargs
            self.exclusive = kwargs.get("exclusive")
            self.ser = FakeSerial()
            self.clock = clock
            self.calls = []
            self.forbidden_calls = []
            self._remaining = list(batches)
            self._tokens = {}
            self._next_token = 0
            self._delivered = 0
            self._converted = 0
            self.delivered = threading.Event()
            self.failed = threading.Event()
            self.start_error = start_error
            self.stop_error = stop_error
            self.fail_read_at = fail_read_at

        def get_modifiers(self):
            self.calls.append("get_modifiers")
            return True

        def start_measuring(self):
            self.calls.append("start_measuring")
            if self.start_error is not None:
                raise self.start_error

        def stop_measuring(self):
            self.calls.append("stop_measuring")
            if self.stop_error is not None:
                raise self.stop_error

        def get_data(self):
            self.calls.append("get_data")
            if self.fail_read_at is not None and self._delivered >= self.fail_read_at:
                self.failed.set()
                raise OSError("serial read failed")
            if not self._remaining:
                return b""
            timestamp, samples = self._remaining.pop(0)
            self.clock.now = timestamp
            token = self._next_token.to_bytes(4, "little")
            self._next_token += 1
            self._tokens[token] = samples
            self._delivered += 1
            if not self._remaining:
                self.delivered.set()
            return token

        def get_samples(self, raw):
            self.calls.append("get_samples")
            self._converted += 1
            return (list(self._tokens[raw]), [])

        def use_source_meter(self):
            self.forbidden_calls.append("use_source_meter")

        def use_ampere_meter(self):
            self.forbidden_calls.append("use_ampere_meter")

        def set_source_voltage(self, mv):
            self.forbidden_calls.append(("set_source_voltage", mv))

        def toggle_DUT_power(self, state):
            self.forbidden_calls.append(("toggle_DUT_power", state))

    return FakePPK2API


def install_fake_ppk2(test, api_cls):
    previous = {
        name: sys.modules.get(name)
        for name in ("ppk2_api", "ppk2_api.ppk2_api")
    }
    root = types.ModuleType("ppk2_api")
    submodule = types.ModuleType("ppk2_api.ppk2_api")
    submodule.PPK2_API = api_cls
    root.ppk2_api = submodule
    sys.modules["ppk2_api"] = root
    sys.modules["ppk2_api.ppk2_api"] = submodule

    def restore():
        for name, module in previous.items():
            if module is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = module

    test.addCleanup(restore)


def wait_until(predicate, timeout=1.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.001)
    raise AssertionError("condition was not met before timeout")


class MonitorTestCase(unittest.TestCase):
    def make_monitor(
        self,
        port="/dev/ttyACM0",
        voltage_v=3.3,
        *,
        bucket_s=0.1,
        max_buckets=36_000,
        poll_s=0.0005,
    ):
        with mock.patch.multiple(
            ppk.Monitor,
            BUCKET_SECONDS=bucket_s,
            MAX_BUCKETS=max_buckets,
            POLL_INTERVAL_S=poll_s,
        ):
            return ppk.Monitor(port, voltage_v)

    def test_constructor_validation_and_lazy_import(self):
        with mock.patch.dict(
            sys.modules,
            {"ppk2_api": None, "ppk2_api.ppk2_api": None},
        ):
            monitor = self.make_monitor()
            self.assertIsNone(monitor._api)
            with self.assertRaises(ImportError) as caught:
                monitor.start()
            self.assertIn("ppk2-api", str(caught.exception))
            result = monitor.stop()
            self.assertEqual(result["sample_count"], 0)
            self.assertTrue(any(error["phase"] == "start" for error in result["errors"]))
            json.dumps(result, allow_nan=False)

        with self.assertRaises(ValueError):
            ppk.Monitor("", 3.3)
        with self.assertRaises(ValueError):
            ppk.Monitor("/dev/ttyACM0", -0.1)
        with self.assertRaises(ValueError):
            ppk.Monitor("/dev/ttyACM0", float("nan"))
        with self.assertRaises(TypeError):
            ppk.Monitor("/dev/ttyACM0", "3.3")
        with self.assertRaises(TypeError):
            ppk.Monitor("/dev/ttyACM0", True)

    def test_normal_sampling_statistics_and_forbidden_calls(self):
        batches = [
            (10.001, [10_000.0] * 100),
            (10.002, [20_000.0] * 100),
            (10.003, [30_000.0] * 100),
        ]
        clock = FakeClock(10.0)
        api_cls = make_fake_api_class(batches, clock)
        install_fake_ppk2(self, api_cls)
        monitor = self.make_monitor(voltage_v=3.3)

        with mock.patch.object(ppk, "_now", clock):
            monitor.start()
            wait_until(lambda: monitor._sample_count == 300)
            clock.now = 10.004
            result = monitor.stop()
            self.assertEqual(monitor.stop(), result)

        api = api_cls.instances[0]
        self.assertEqual(api.port, "/dev/ttyACM0")
        self.assertTrue(api.exclusive)
        self.assertEqual(api.current_vdd, 3300)
        self.assertEqual(api.forbidden_calls, [])
        self.assertEqual(api.calls.count("get_modifiers"), 1)
        self.assertEqual(api.calls.count("start_measuring"), 1)
        self.assertEqual(api.calls.count("stop_measuring"), 1)
        self.assertTrue(api.ser.closed)
        self.assertEqual(api.ser.close_calls, 1)

        self.assertEqual(result["sample_count"], 300)
        self.assertEqual(result["invalid_samples"], 0)
        self.assertAlmostEqual(result["duration_s"], 0.003)
        self.assertAlmostEqual(result["elapsed_s"], 0.004)
        self.assertAlmostEqual(result["mean_current_a"], 0.02)
        self.assertAlmostEqual(result["peak_current_a"], 0.03)
        self.assertAlmostEqual(result["average_power_w"], 0.066)
        self.assertAlmostEqual(result["energy_j"], 0.000198)
        self.assertEqual(result["errors"], [])
        self.assertEqual(result["timing"]["serial_batches"], 3)
        self.assertEqual(result["timing"]["max_batch_samples"], 100)
        self.assertAlmostEqual(result["timing"]["batch_timestamp_error_ms"], 1.0)
        self.assertAlmostEqual(result["timing"]["sample_coverage"], 1.0)
        self.assertEqual(result["memory"]["buckets_retained"], 1)
        self.assertEqual(result["memory"]["buckets_evicted"], 0)
        self.assertEqual(result["memory"]["max_buckets"], 36_000)
        json.dumps(result, allow_nan=False)

        with self.assertRaises(RuntimeError):
            monitor.start()

    def test_summary_crops_and_marks_boundaries(self):
        batches = [
            (10.5, [10_000.0] * 1000),
            (11.5, [20_000.0] * 1000),
            (12.5, [30_000.0] * 1000),
        ]
        clock = FakeClock(10.0)
        api_cls = make_fake_api_class(batches, clock)
        install_fake_ppk2(self, api_cls)
        monitor = self.make_monitor(voltage_v=3.3, bucket_s=1.0)

        with mock.patch.object(ppk, "_now", clock):
            monitor.start()
            wait_until(lambda: monitor._sample_count == 3000)
            with self.assertRaises(RuntimeError):
                monitor.summary(10.0, 13.0)
            clock.now = 13.0
            total = monitor.stop()
            middle = monitor.summary(11.49, 12.5)
            clipped = monitor.summary(11.495, 12.495)
            before = monitor.summary(9.9, 12.5)
            after = monitor.summary(11.49, 13.1)
            gap = monitor.summary(10.6, 11.4)

        self.assertEqual(total["sample_count"], 3000)
        self.assertEqual(middle["sample_count"], 2000)
        self.assertAlmostEqual(middle["duration_s"], 0.02)
        self.assertAlmostEqual(middle["elapsed_s"], 1.01)
        self.assertAlmostEqual(middle["mean_current_a"], 0.025)
        self.assertAlmostEqual(middle["peak_current_a"], 0.03)
        self.assertAlmostEqual(middle["average_power_w"], 0.0825)
        self.assertAlmostEqual(middle["energy_j"], 0.00165)
        self.assertAlmostEqual(middle["data_start"], 10.49)
        self.assertAlmostEqual(middle["data_end"], 12.5)
        self.assertTrue(middle["complete_start"])
        self.assertTrue(middle["complete_end"])
        self.assertFalse(middle["bucket_clipped_start"])
        self.assertFalse(middle["bucket_clipped_end"])

        self.assertTrue(clipped["bucket_clipped_start"])
        self.assertTrue(clipped["bucket_clipped_end"])
        self.assertTrue(clipped["complete_start"])
        self.assertTrue(clipped["complete_end"])
        self.assertFalse(before["complete_start"])
        self.assertTrue(before["complete_end"])
        self.assertTrue(after["complete_start"])
        self.assertFalse(after["complete_end"])

        self.assertEqual(gap["sample_count"], 0)
        self.assertIsNone(gap["mean_current_a"])
        self.assertFalse(gap["complete_start"])
        self.assertFalse(gap["complete_end"])
        json.dumps(middle, allow_nan=False)

        with self.assertRaises(ValueError):
            monitor.summary(11.0, 11.0)
        with self.assertRaises(ValueError):
            monitor.summary(12.0, 11.0)
        with self.assertRaises(ValueError):
            monitor.summary(float("nan"), 12.0)
        with self.assertRaises(TypeError):
            monitor.summary("11.0", 12.0)

    def test_memory_is_bounded_and_eviction_marks_summary(self):
        batches = [
            (10.05, [10_000.0] * 100),
            (10.15, [20_000.0] * 100),
            (10.25, [30_000.0] * 100),
            (10.35, [40_000.0] * 100),
            (10.45, [50_000.0] * 100),
        ]
        clock = FakeClock(10.0)
        api_cls = make_fake_api_class(batches, clock)
        install_fake_ppk2(self, api_cls)
        monitor = self.make_monitor(bucket_s=0.1, max_buckets=2)

        with mock.patch.object(ppk, "_now", clock):
            monitor.start()
            wait_until(lambda: monitor._sample_count == 500)
            clock.now = 10.5
            total = monitor.stop()
            partial = monitor.summary(10.2, 10.45)
            retained = monitor.summary(10.349, 10.45)

        self.assertEqual(total["sample_count"], 500)
        self.assertEqual(total["memory"]["buckets_retained"], 2)
        self.assertEqual(total["memory"]["buckets_evicted"], 3)
        self.assertEqual(total["memory"]["max_buckets"], 2)
        self.assertEqual(len(monitor._buckets), 2)
        self.assertEqual(partial["sample_count"], 200)
        self.assertFalse(partial["complete_start"])
        self.assertTrue(partial["complete_end"])
        self.assertEqual(retained["sample_count"], 200)
        self.assertTrue(retained["complete_start"])
        self.assertTrue(retained["complete_end"])
        json.dumps(partial, allow_nan=False)

    def test_start_failure_releases_serial_port(self):
        clock = FakeClock(10.0)
        api_cls = make_fake_api_class(
            [(10.1, [1_000.0])],
            clock,
            start_error=RuntimeError("start failed"),
        )
        install_fake_ppk2(self, api_cls)
        monitor = self.make_monitor()

        with mock.patch.object(ppk, "_now", clock):
            with self.assertRaisesRegex(RuntimeError, "start failed"):
                monitor.start()
            result = monitor.stop()

        api = api_cls.instances[0]
        self.assertTrue(api.ser.closed)
        self.assertEqual(api.ser.close_calls, 1)
        self.assertIn("get_modifiers", api.calls)
        self.assertIn("start_measuring", api.calls)
        self.assertNotIn("stop_measuring", api.calls)
        self.assertEqual(api.forbidden_calls, [])
        self.assertEqual(result["sample_count"], 0)
        self.assertTrue(
            any(
                error["phase"] == "start" and error["type"] == "RuntimeError"
                for error in result["errors"]
            )
        )
        json.dumps(result, allow_nan=False)

    def test_runtime_read_error_keeps_partial_stats_and_releases(self):
        batches = [(10.001, [10_000.0] * 100)]
        clock = FakeClock(10.0)
        api_cls = make_fake_api_class(batches, clock, fail_read_at=1)
        install_fake_ppk2(self, api_cls)
        monitor = self.make_monitor()

        with mock.patch.object(ppk, "_now", clock):
            monitor.start()
            api = api_cls.instances[0]
            wait_until(lambda: api.ser.closed and monitor._sample_count == 100)
            clock.now = 10.1
            result = monitor.stop()
            summary = monitor.summary(10.0, 10.2)

        self.assertEqual(result["sample_count"], 100)
        self.assertTrue(
            any(
                error["phase"] == "read" and error["type"] == "OSError"
                for error in result["errors"]
            )
        )
        self.assertEqual(api.calls.count("stop_measuring"), 1)
        self.assertTrue(api.ser.closed)
        self.assertEqual(api.ser.close_calls, 1)
        self.assertEqual(api.forbidden_calls, [])
        self.assertTrue(summary["complete_start"])
        self.assertFalse(summary["complete_end"])
        json.dumps(result, allow_nan=False)

    def test_stop_measuring_error_still_closes_serial(self):
        batches = [(10.001, [10_000.0] * 100)]
        clock = FakeClock(10.0)
        api_cls = make_fake_api_class(
            batches,
            clock,
            stop_error=RuntimeError("stop write failed"),
        )
        install_fake_ppk2(self, api_cls)
        monitor = self.make_monitor()

        with mock.patch.object(ppk, "_now", clock):
            monitor.start()
            wait_until(lambda: monitor._sample_count == 100)
            clock.now = 10.002
            result = monitor.stop()

        api = api_cls.instances[0]
        self.assertEqual(result["sample_count"], 100)
        self.assertTrue(
            any(
                error["phase"] == "stop" and error["type"] == "RuntimeError"
                for error in result["errors"]
            )
        )
        self.assertTrue(api.ser.closed)
        self.assertEqual(api.ser.close_calls, 1)
        json.dumps(result, allow_nan=False)

    def test_invalid_samples_ignored_and_json_safe(self):
        batches = [
            (10.001, [1_000.0, float("nan"), float("inf"), None, 3_000.0])
        ]
        clock = FakeClock(10.0)
        api_cls = make_fake_api_class(batches, clock)
        install_fake_ppk2(self, api_cls)
        monitor = self.make_monitor(voltage_v=2.0)

        with mock.patch.object(ppk, "_now", clock):
            monitor.start()
            wait_until(lambda: monitor._sample_count == 2)
            clock.now = 10.002
            result = monitor.stop()

        self.assertEqual(result["sample_count"], 2)
        self.assertEqual(result["invalid_samples"], 3)
        self.assertAlmostEqual(result["mean_current_a"], 0.002)
        self.assertAlmostEqual(result["peak_current_a"], 0.003)
        self.assertAlmostEqual(result["average_power_w"], 0.004)
        self.assertTrue(
            any(
                error["phase"] == "sample" and error["type"] == "InvalidSample"
                for error in result["errors"]
            )
        )
        json.dumps(result, allow_nan=False)

    def test_empty_measurement_and_incomplete_summary(self):
        clock = FakeClock(20.0)
        api_cls = make_fake_api_class([], clock)
        install_fake_ppk2(self, api_cls)
        monitor = self.make_monitor()

        with mock.patch.object(ppk, "_now", clock):
            monitor.start()
            wait_until(lambda: api_cls.instances[0].calls.count("get_data") >= 1)
            clock.now = 20.1
            result = monitor.stop()
            summary = monitor.summary(20.0, 20.1)

        self.assertEqual(result["sample_count"], 0)
        self.assertIsNone(result["mean_current_a"])
        self.assertIsNone(result["peak_current_a"])
        self.assertIsNone(result["average_power_w"])
        self.assertEqual(result["energy_j"], 0.0)
        self.assertIsNone(result["timing"]["sample_coverage"])
        self.assertEqual(summary["sample_count"], 0)
        self.assertFalse(summary["complete_start"])
        self.assertFalse(summary["complete_end"])
        self.assertIsNone(summary["data_start"])
        self.assertIsNone(summary["data_end"])
        json.dumps(result, allow_nan=False)
        json.dumps(summary, allow_nan=False)


if __name__ == "__main__":
    unittest.main()
