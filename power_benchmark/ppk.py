"""Optional Nordic PPK2 power monitoring.

The PPK2 must already be powered and configured by the user.  This module only
reads calibration metadata and starts/stops sampling; it never changes DUT
power, output state, measurement mode, or voltage.  It requires an explicit
serial port and asks pyserial for an exclusive lock so a running PPK2 GUI is
not silently shared.

Install the optional dependency separately (it is imported lazily by
``Monitor.start()``)::

    pip install "ppk2-api==0.9.2"  # pulls pyserial>=3.3

Raw waveforms are not stored.  Samples are aggregated into fixed-size
``time.monotonic()`` buckets, capped at ``MAX_BUCKETS`` entries.  ``stop()``
always reports cumulative full-measurement totals; ``summary(start, end)`` can
only summarize retained buckets and marks incomplete boundaries and eviction.
Samples are timestamped at serial-batch receipt because the official API does
not expose per-sample hardware timestamps; the result annotates this batch
uncertainty and low sample coverage caused by serial-transfer gaps.
"""

from __future__ import annotations

import math
import numbers
import threading
import time
from collections import OrderedDict
from typing import Any


SAMPLE_RATE_HZ = 100_000.0
BUCKET_SECONDS = 0.1
MAX_BUCKETS = 36_000
POLL_INTERVAL_S = 0.001
JOIN_TIMEOUT_S = 5.0
_EPSILON = 1e-9
_BATCH_TIMING_NOTE = (
    "Sample times are serial-batch receipt times from time.monotonic(), not "
    "per-sample hardware timestamps. Samples in a batch can precede its stamp "
    "by up to batch_timestamp_error_ms; serial transfer gaps appear as "
    "sample_coverage below 1. Summary windows use bucket aggregates and may "
    "include whole boundary buckets."
)


def _now() -> float:
    return time.monotonic()


def _finite_real(name: str, value: object) -> float:
    if isinstance(value, bool) or not isinstance(value, numbers.Real):
        raise TypeError(f"{name} must be a real number")
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise TypeError(f"{name} must be a real number") from exc
    if not math.isfinite(number):
        raise ValueError(f"{name} must be finite")
    return number


def _load_ppk2_api() -> type:
    try:
        from ppk2_api.ppk2_api import PPK2_API
    except ImportError as exc:
        raise ImportError(
            "PPK2 monitoring requires the optional 'ppk2-api' package; "
            'install it with: pip install "ppk2-api==0.9.2"'
        ) from exc
    return PPK2_API


class _Bucket:
    __slots__ = (
        "index",
        "samples",
        "sum_ua",
        "peak_ua",
        "first_ts",
        "last_ts",
        "batches",
        "max_batch_samples",
    )

    def __init__(
        self,
        index: int,
        first_ts: float,
        last_ts: float,
        samples: int,
        sum_ua: float,
        peak_ua: float,
    ) -> None:
        self.index = index
        self.samples = samples
        self.sum_ua = sum_ua
        self.peak_ua = peak_ua
        self.first_ts = first_ts
        self.last_ts = last_ts
        self.batches = 1
        self.max_batch_samples = samples

    def add(
        self,
        first_ts: float,
        last_ts: float,
        samples: int,
        sum_ua: float,
        peak_ua: float,
    ) -> None:
        self.samples += samples
        self.sum_ua += sum_ua
        if peak_ua > self.peak_ua:
            self.peak_ua = peak_ua
        if first_ts < self.first_ts:
            self.first_ts = first_ts
        if last_ts > self.last_ts:
            self.last_ts = last_ts
        self.batches += 1
        if samples > self.max_batch_samples:
            self.max_batch_samples = samples


class Monitor:
    """Background PPK2 sampler with bounded, aggregate-only storage."""

    SAMPLE_RATE_HZ = SAMPLE_RATE_HZ
    BUCKET_SECONDS = BUCKET_SECONDS
    MAX_BUCKETS = MAX_BUCKETS
    POLL_INTERVAL_S = POLL_INTERVAL_S
    JOIN_TIMEOUT_S = JOIN_TIMEOUT_S

    def __init__(self, port: str, voltage_v: float):
        if not isinstance(port, str) or not port.strip():
            raise ValueError("port must be a non-empty string")
        voltage = _finite_real("voltage_v", voltage_v)
        if voltage < 0:
            raise ValueError("voltage_v must be non-negative")

        self.port = port
        self.voltage_v = voltage
        self._sample_rate_hz = self._positive_float("SAMPLE_RATE_HZ", self.SAMPLE_RATE_HZ)
        self._bucket_seconds = self._positive_float("BUCKET_SECONDS", self.BUCKET_SECONDS)
        self._max_buckets = self._positive_int("MAX_BUCKETS", self.MAX_BUCKETS)
        self._poll_interval_s = self._positive_float("POLL_INTERVAL_S", self.POLL_INTERVAL_S)

        self._lock = threading.Lock()
        self._stop_lock = threading.Lock()
        self._stop_event = threading.Event()
        self._phase = "idle"
        self._api: Any = None
        self._thread: threading.Thread | None = None
        self._start_mono: float | None = None
        self._stop_mono: float | None = None
        self._sampling_aborted = False

        self._sample_count = 0
        self._sum_current_ua = 0.0
        self._peak_current_ua: float | None = None
        self._invalid_samples = 0
        self._serial_batches = 0
        self._max_batch_samples = 0
        self._data_start_mono: float | None = None
        self._data_end_mono: float | None = None

        self._buckets: OrderedDict[int, _Bucket] = OrderedDict()
        self._evicted_buckets = 0
        self._errors: list[dict[str, str]] = []

    @staticmethod
    def _positive_float(name: str, value: object) -> float:
        number = _finite_real(name, value)
        if number <= 0:
            raise ValueError(f"{name} must be positive")
        return number

    @staticmethod
    def _positive_int(name: str, value: object) -> int:
        if isinstance(value, bool) or not isinstance(value, numbers.Integral):
            raise TypeError(f"{name} must be an integer")
        number = int(value)
        if number <= 0:
            raise ValueError(f"{name} must be positive")
        return number

    def start(self) -> None:
        """Open the configured PPK2 and start background sampling."""
        with self._lock:
            if self._phase != "idle":
                raise RuntimeError("Monitor instances can only be started once")
            self._phase = "starting"

        api: Any = None
        measurement_started = False
        try:
            api_cls = _load_ppk2_api()
            api = self._construct_api(api_cls)
            get_modifiers = getattr(api, "get_modifiers", None)
            if get_modifiers is not None and not get_modifiers():
                raise RuntimeError("PPK2 calibration metadata unavailable, check the data port")
            # ppk2-api 0.9.2 uses this local value in get_adc_result even in
            # ammeter mode. Assigning the attribute sends no regulator command.
            api.current_vdd = self.voltage_v * 1000
            api.start_measuring()
            measurement_started = True
            start_mono = _now()
            thread = threading.Thread(
                target=self._sample_loop,
                args=(api,),
                name=f"ppk2-monitor-{self.port}",
                daemon=True,
            )
            with self._lock:
                self._api = api
                self._thread = thread
                self._start_mono = start_mono
                self._phase = "running"
            thread.start()
        except Exception as exc:
            with self._lock:
                self._record_error_locked("start", exc)
                self._api = None
                self._thread = None
                self._phase = "failed"
                self._sampling_aborted = True
            if api is not None:
                self._close_api(api, stop_measurement=measurement_started)
            raise

    def stop(self) -> dict:
        """Stop sampling, release the serial port, and return JSON-safe totals.

        ``duration_s`` is nominal sample-integrated time (samples / 100 kHz);
        ``elapsed_s`` is the wall-clock monotonic interval. Currents are in A,
        power in W, and energy in J. ``timing`` annotates serial-batch
        timestamp uncertainty and transfer coverage; ``memory`` reports the
        bounded aggregate storage.
        """
        with self._stop_lock:
            with self._lock:
                phase = self._phase
                if phase == "idle":
                    raise RuntimeError("Monitor has not been started")
                if phase == "starting":
                    raise RuntimeError("Monitor is still starting")
                if phase == "stopped":
                    return self._build_stop_result_locked()
                if phase == "failed":
                    self._stop_mono = _now()
                    self._phase = "stopped"
                    return self._build_stop_result_locked()

                self._phase = "stopping"
                self._stop_event.set()
                self._stop_mono = _now()
                thread = self._thread

            if thread is not None and thread is not threading.current_thread():
                thread.join(timeout=self.JOIN_TIMEOUT_S)
                if thread.is_alive():
                    with self._lock:
                        self._record_error_locked(
                            "stop",
                            RuntimeError("sampling thread did not stop within timeout"),
                        )

            api = self._take_api()
            if api is not None:
                self._close_api(api, stop_measurement=True)

            if thread is not None and thread.is_alive():
                thread.join(timeout=1.0)

            with self._lock:
                if self._data_end_mono is not None and self._stop_mono is not None:
                    self._stop_mono = max(self._stop_mono, self._data_end_mono)
                self._thread = None
                self._phase = "stopped"
                return self._build_stop_result_locked()

    def summary(self, start: float, end: float) -> dict:
        """Summarize retained buckets overlapping [start, end] in monotonic seconds.

        Boundary buckets are included whole. ``complete_start`` and
        ``complete_end`` are false when requested coverage is missing, evicted,
        or outside the capture; ``bucket_clipped_start`` and
        ``bucket_clipped_end`` flag whole-bucket edges.
        """
        start_value = _finite_real("start", start)
        end_value = _finite_real("end", end)
        if end_value <= start_value:
            raise ValueError("end must be greater than start")

        with self._lock:
            if self._phase != "stopped":
                raise RuntimeError("Call stop() before summary()")

            ordered = sorted(
                self._buckets.values(),
                key=lambda bucket: (bucket.first_ts, bucket.index),
            )
            selected = [
                bucket
                for bucket in ordered
                if bucket.last_ts >= start_value - _EPSILON
                and bucket.first_ts <= end_value + _EPSILON
            ]

            count = sum(bucket.samples for bucket in selected)
            sum_ua = sum(bucket.sum_ua for bucket in selected)
            peak_ua = max((bucket.peak_ua for bucket in selected), default=None)
            batches = sum(bucket.batches for bucket in selected)
            max_batch_samples = max(
                (bucket.max_batch_samples for bucket in selected), default=0
            )
            first_ts = min((bucket.first_ts for bucket in selected), default=None)
            last_ts = max((bucket.last_ts for bucket in selected), default=None)

            coverage_start = (
                self._start_mono
                if self._start_mono is not None
                else self._data_start_mono
            )
            if self._sampling_aborted:
                coverage_end = self._data_end_mono
            else:
                coverage_end = (
                    self._stop_mono
                    if self._stop_mono is not None
                    else self._data_end_mono
                )

            evicted_cut_start = False
            if self._evicted_buckets and ordered:
                evicted_cut_start = start_value < ordered[0].first_ts - _EPSILON

            has_samples = bool(selected) and count > 0
            complete_start = bool(
                has_samples
                and coverage_start is not None
                and start_value >= coverage_start - _EPSILON
                and first_ts is not None
                and first_ts <= start_value + _EPSILON
                and not evicted_cut_start
            )
            complete_end = bool(
                has_samples
                and coverage_end is not None
                and end_value <= coverage_end + _EPSILON
                and last_ts is not None
                and last_ts >= end_value - _EPSILON
            )
            bucket_clipped_start = bool(
                has_samples and first_ts is not None and first_ts < start_value - _EPSILON
            )
            bucket_clipped_end = bool(
                has_samples and last_ts is not None and last_ts > end_value + _EPSILON
            )

            result = self._build_metrics_locked(
                count=count,
                sum_ua=sum_ua,
                peak_ua=peak_ua,
                elapsed_s=end_value - start_value,
                batches=batches,
                max_batch_samples=max_batch_samples,
                observed_start=first_ts,
                observed_end=last_ts,
            )
            result.update(
                {
                    "start": start_value,
                    "end": end_value,
                    "data_start": self._data_start_mono,
                    "data_end": self._data_end_mono,
                    "complete_start": complete_start,
                    "complete_end": complete_end,
                    "bucket_clipped_start": bucket_clipped_start,
                    "bucket_clipped_end": bucket_clipped_end,
                }
            )
            return result

    def _construct_api(self, api_cls: type) -> Any:
        try:
            return api_cls(self.port, exclusive=True)
        except TypeError as exc:
            if "exclusive" not in str(exc):
                raise
            return api_cls(self.port)

    def _sample_loop(self, api: Any) -> None:
        while not self._stop_event.is_set():
            try:
                raw = api.get_data()
            except Exception as exc:
                if self._stop_event.is_set():
                    return
                self._abort_sampling("read", exc)
                return

            if raw:
                try:
                    result = api.get_samples(raw)
                    if isinstance(result, tuple):
                        samples = result[0] if result else []
                    else:
                        samples = result
                    batch = list(samples) if samples is not None else []
                except Exception as exc:
                    if self._stop_event.is_set():
                        return
                    self._abort_sampling("samples", exc)
                    return

                try:
                    self._ingest_batch(_now(), batch)
                except Exception as exc:
                    if self._stop_event.is_set():
                        return
                    self._abort_sampling("aggregate", exc)
                    return

            if self._stop_event.wait(self._poll_interval_s):
                return

    def _ingest_batch(self, now: float, samples: list[Any]) -> None:
        count = 0
        total_ua = 0.0
        peak_ua = -math.inf
        invalid = 0

        for value in samples:
            try:
                current_ua = float(value)
            except (TypeError, ValueError, OverflowError):
                invalid += 1
                continue
            if not math.isfinite(current_ua):
                invalid += 1
                continue
            count += 1
            total_ua += current_ua
            if current_ua > peak_ua:
                peak_ua = current_ua

        with self._lock:
            if invalid:
                self._invalid_samples += invalid
            if count == 0:
                return

            batch_start = now - (count / self._sample_rate_hz)
            if self._start_mono is not None and batch_start < self._start_mono:
                batch_start = min(now, self._start_mono)

            self._sample_count += count
            self._sum_current_ua += total_ua
            if self._peak_current_ua is None or peak_ua > self._peak_current_ua:
                self._peak_current_ua = peak_ua
            self._serial_batches += 1
            if count > self._max_batch_samples:
                self._max_batch_samples = count
            if self._data_start_mono is None or batch_start < self._data_start_mono:
                self._data_start_mono = batch_start
            if self._data_end_mono is None or now > self._data_end_mono:
                self._data_end_mono = now

            index = math.floor(now / self._bucket_seconds)
            bucket = self._buckets.get(index)
            if bucket is None:
                bucket = _Bucket(index, batch_start, now, count, total_ua, peak_ua)
                self._buckets[index] = bucket
                if len(self._buckets) > self._max_buckets:
                    self._buckets.popitem(last=False)
                    self._evicted_buckets += 1
            else:
                bucket.add(batch_start, now, count, total_ua, peak_ua)

    def _abort_sampling(self, phase: str, exc: Exception) -> None:
        with self._lock:
            self._record_error_locked(phase, exc)
            self._sampling_aborted = True
        api = self._take_api()
        if api is not None:
            self._close_api(api, stop_measurement=True)

    def _take_api(self) -> Any:
        with self._lock:
            api = self._api
            self._api = None
            return api

    def _close_api(self, api: Any, *, stop_measurement: bool) -> None:
        if stop_measurement:
            stop_measuring = getattr(api, "stop_measuring", None)
            if stop_measuring is not None:
                try:
                    stop_measuring()
                except Exception as exc:
                    with self._lock:
                        self._record_error_locked("stop", exc)

        ser = getattr(api, "ser", None)
        if ser is not None:
            close = getattr(ser, "close", None)
            if close is not None:
                try:
                    close()
                except Exception as exc:
                    with self._lock:
                        self._record_error_locked("close", exc)

    def _record_error_locked(self, phase: str, exc: Exception) -> None:
        self._errors.append(
            {
                "phase": phase,
                "type": type(exc).__name__,
                "message": str(exc),
            }
        )

    def _build_stop_result_locked(self) -> dict:
        elapsed_s = 0.0
        if self._start_mono is not None and self._stop_mono is not None:
            elapsed_s = self._stop_mono - self._start_mono
        return self._build_metrics_locked(
            count=self._sample_count,
            sum_ua=self._sum_current_ua,
            peak_ua=self._peak_current_ua,
            elapsed_s=elapsed_s,
            batches=self._serial_batches,
            max_batch_samples=self._max_batch_samples,
            observed_start=self._data_start_mono,
            observed_end=self._data_end_mono,
        )

    def _build_metrics_locked(
        self,
        *,
        count: int,
        sum_ua: float,
        peak_ua: float | None,
        elapsed_s: float,
        batches: int,
        max_batch_samples: int,
        observed_start: float | None,
        observed_end: float | None,
    ) -> dict:
        duration_s = (count / self._sample_rate_hz) if count else 0.0
        if count:
            mean_current_a = (sum_ua / count) * 1e-6
            peak_current_a = None if peak_ua is None else peak_ua * 1e-6
            average_power_w = self.voltage_v * mean_current_a
            energy_j = self.voltage_v * (sum_ua * 1e-6) / self._sample_rate_hz
        else:
            mean_current_a = None
            peak_current_a = None
            average_power_w = None
            energy_j = 0.0

        observed_span_s = 0.0
        if observed_start is not None and observed_end is not None:
            observed_span_s = max(0.0, observed_end - observed_start)
        sample_coverage = (
            duration_s / observed_span_s
            if count and observed_span_s > _EPSILON
            else None
        )

        errors = [dict(error) for error in self._errors]
        if self._invalid_samples:
            errors.append(
                {
                    "phase": "sample",
                    "type": "InvalidSample",
                    "message": (
                        f"ignored {self._invalid_samples} non-finite or "
                        "non-numeric sample(s)"
                    ),
                }
            )

        return {
            "sample_count": int(count),
            "invalid_samples": int(self._invalid_samples),
            "duration_s": float(duration_s),
            "elapsed_s": float(max(0.0, elapsed_s)),
            "mean_current_a": mean_current_a,
            "peak_current_a": peak_current_a,
            "average_power_w": average_power_w,
            "energy_j": float(energy_j),
            "errors": errors,
            "timing": {
                "sample_rate_hz": float(self._sample_rate_hz),
                "serial_batches": int(batches),
                "max_batch_samples": int(max_batch_samples),
                "batch_timestamp_error_ms": float(
                    (max_batch_samples / self._sample_rate_hz) * 1000.0
                ),
                "sample_coverage": (
                    None if sample_coverage is None else float(sample_coverage)
                ),
                "note": _BATCH_TIMING_NOTE,
            },
            "memory": {
                "bucket_s": float(self._bucket_seconds),
                "buckets_retained": len(self._buckets),
                "max_buckets": int(self._max_buckets),
                "buckets_evicted": int(self._evicted_buckets),
            },
        }
