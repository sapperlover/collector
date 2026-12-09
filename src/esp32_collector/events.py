"""Receive structured model events and decouple their consumers from capture."""

import asyncio
from collections import OrderedDict, deque
from collections.abc import Callable, Iterator
from contextlib import asynccontextmanager, contextmanager
import json
import logging
import math
from pathlib import Path


LOGGER = logging.getLogger(__name__)
MAX_EVENT_BYTES = 64 * 1024
MAX_PENDING_EVENTS = 256
MAX_METRIC_SERIES = 128
MAX_METRIC_SAMPLES = 256
MAX_TRACKED_REQUESTS = 256


def decode_event(text: str) -> dict:
    event = json.loads(text)
    if not isinstance(event, dict) or type(event.get("version")) is not int or event["version"] != 1:
        raise ValueError("Unsupported event protocol")
    event_type = event.get("type")
    if event_type not in ("message", "metric", "status"):
        raise ValueError("Unsupported event type")
    result = {"version": 1, "type": event_type}
    for field in ("stream_id", "pipeline_id", "session_id"):
        value = event.get(field)
        if not isinstance(value, str) or not value.strip():
            raise ValueError(f"Missing {field}")
        result[field] = value

    if "frame_id" in event:
        if "frame_start_id" in event or "frame_end_id" in event:
            raise ValueError("Specify a frame or frame range")
        frame_id = event["frame_id"]
        if type(frame_id) is not int or frame_id < 1:
            raise ValueError("Invalid frame_id")
        result["frame_id"] = frame_id
    elif "frame_start_id" in event or "frame_end_id" in event:
        start, end = event.get("frame_start_id"), event.get("frame_end_id")
        if type(start) is not int or type(end) is not int or not 1 <= start <= end:
            raise ValueError("Invalid frame range")
        result.update(frame_start_id=start, frame_end_id=end)

    payload = event.get("payload")
    if not isinstance(payload, dict):
        raise ValueError("Expected an event payload object")
    required = {
        "message": ("text",),
        "metric": ("stage", "name", "unit"),
        "status": ("state",),
    }
    for field in required[event_type]:
        value = payload.get(field)
        if not isinstance(value, str) or not value.strip():
            raise ValueError(f"Missing payload.{field}")
    if event_type == "metric":
        value = payload.get("value")
        if type(value) not in (int, float) or not math.isfinite(value):
            raise ValueError("Expected a finite numeric metric value")
    result["payload"] = payload
    return result


MetricKey = tuple[str, str, str, str, str, str]


def summarize_series(series: list[tuple[MetricKey, tuple[float, ...]]]) -> list[dict]:
    summary = []
    for (stream, pipeline, session, stage, name, unit), samples in series:
        ordered = sorted(samples)
        summary.append({
            "stream_id": stream,
            "pipeline_id": pipeline,
            "session_id": session,
            "stage": stage,
            "name": name,
            "unit": unit,
            "samples": len(samples),
            "latest": samples[-1],
            "p50": ordered[(len(ordered) - 1) // 2],
            "p95": ordered[math.ceil(0.95 * len(ordered)) - 1],
        })
    return summary


class ReturnEvents:
    def __init__(
        self,
        capture_time: Callable[[str, int], int | None],
        log_path: Path | None = None,
        *,
        upload_time: Callable[[str, int], int | None] | None = None,
        on_event: Callable[[str, str], None] | None = None,
    ):
        self.capture_time = capture_time
        self.upload_time = upload_time
        self.on_event = on_event
        self.log_path = log_path
        self.requests: OrderedDict[tuple[str, str], int] = OrderedDict()
        self.inbox: asyncio.Queue[tuple[str, int]] = asyncio.Queue(MAX_PENDING_EVENTS)
        self.log_queue: asyncio.Queue[str] = asyncio.Queue(MAX_PENDING_EVENTS)
        self.subscribers: dict[asyncio.Queue[str], bool] = {}
        self.series: OrderedDict[MetricKey, deque[float]] = OrderedDict()
        self.accepted = 0
        self.invalid = 0
        self.ingest_dropped = 0
        self.subscriber_dropped = 0
        self.log_dropped = 0
        self.log_errors = 0

    def track_request(self, stream_id: str, request_id: str, submitted_ns: int) -> None:
        key = (stream_id, request_id)
        self.requests[key] = submitted_ns
        self.requests.move_to_end(key)
        if len(self.requests) > MAX_TRACKED_REQUESTS:
            self.requests.popitem(last=False)

    def submit(self, text: str, received_ns: int) -> None:
        try:
            self.inbox.put_nowait((text, received_ns))
        except asyncio.QueueFull:
            self.ingest_dropped += 1

    @contextmanager
    def subscribe(self, include_metrics: bool = True) -> Iterator[asyncio.Queue[str]]:
        queue: asyncio.Queue[str] = asyncio.Queue(maxsize=32)
        self.subscribers[queue] = include_metrics
        try:
            yield queue
        finally:
            del self.subscribers[queue]

    def _observe(self, key: MetricKey, value: float) -> None:
        if key in self.series:
            self.series.move_to_end(key)
        else:
            if len(self.series) >= MAX_METRIC_SERIES:
                self.series.popitem(last=False)
            self.series[key] = deque(maxlen=MAX_METRIC_SAMPLES)
        self.series[key].append(value)

    def _accept(self, text: str, received_ns: int) -> None:
        try:
            event = decode_event(text)
            event["received_mono_ns"] = received_ns
            frame_id = event.get("frame_id", event.get("frame_end_id"))
            capture_ns = self.capture_time(event["stream_id"], frame_id) if frame_id else None
            if capture_ns is not None and capture_ns <= received_ns:
                event["capture_to_return_ms"] = (received_ns - capture_ns) / 1e6
            payload = event["payload"]
            state = payload.get("state")
            local_metrics = {}
            if event["type"] == "status" and state == "chunk_processed" and capture_ns is not None:
                if "capture_to_return_ms" in event:
                    local_metrics["capture_to_first_model_event"] = event["capture_to_return_ms"]
                upload_ns = self.upload_time(event["stream_id"], frame_id) if self.upload_time else None
                if upload_ns is not None and upload_ns <= received_ns:
                    upload_ms = (received_ns - upload_ns) / 1e6
                    event["upload_to_return_ms"] = upload_ms
                    local_metrics["upload_to_first_model_event"] = upload_ms
                    if capture_ns <= upload_ns:
                        local_metrics["capture_to_upload"] = (upload_ns - capture_ns) / 1e6
                    cloud_ms = payload.get("frame_receive_to_result_ms")
                    if type(cloud_ms) in (int, float) and 0 <= cloud_ms <= upload_ms:
                        residual = upload_ms - cloud_ms
                        event["transport_roundtrip_estimate_ms"] = residual
                        local_metrics["transport_roundtrip_estimate"] = residual
            request_id = payload.get("request_id")
            milestone = None
            if event["pipeline_id"] in ("window", "qwen-proactive") and event["type"] == "message":
                milestone = "submit_to_answer"
            elif event["pipeline_id"] == "openglass" and event["type"] == "status" and isinstance(state, str):
                milestone = {
                    "input_applied": "submit_to_audio_sent",
                    "first_text": "submit_to_first_text",
                    "answer_complete": "submit_to_answer",
                }.get(state)
            if milestone and isinstance(request_id, str):
                submitted_ns = self.requests.get((event["stream_id"], request_id))
                if submitted_ns is not None and received_ns >= submitted_ns:
                    value = (received_ns - submitted_ns) / 1e6
                    event["submit_to_return_ms"] = value
                    local_metrics[milestone] = value
            line = json.dumps(event, separators=(",", ":"), allow_nan=False)
        except (ValueError, OverflowError, RecursionError):
            self.invalid += 1
            return

        self.accepted += 1
        scope = (event["stream_id"], event["pipeline_id"], event["session_id"])
        for name, value in local_metrics.items():
            self._observe((*scope, "local", name, "ms"), value)
        if event["type"] == "metric":
            payload = event["payload"]
            self._observe(
                (*scope, payload["stage"], payload["name"], payload["unit"]),
                float(payload["value"]),
            )
        elif event["type"] == "message" and "capture_to_return_ms" in event:
            self._observe((*scope, "local", "capture_to_return", "ms"), event["capture_to_return_ms"])

        for queue, include_metrics in self.subscribers.items():
            if event["type"] == "metric" and not include_metrics:
                continue
            if queue.full():
                queue.get_nowait()
                self.subscriber_dropped += 1
            queue.put_nowait(line)
        if self.on_event is not None:
            self.on_event(event["type"], line)
        if self.log_path is not None:
            try:
                self.log_queue.put_nowait(line)
            except asyncio.QueueFull:
                self.log_dropped += 1

    async def _process(self) -> None:
        while True:
            text, received_ns = await self.inbox.get()
            try:
                self._accept(text, received_ns)
            finally:
                self.inbox.task_done()
            # A burst of return events must yield to the camera and frame sockets.
            await asyncio.sleep(0)

    @staticmethod
    def _append_log(path: Path, lines: list[str]) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as log:
            log.write("\n".join(lines) + "\n")

    async def _write_log(self, path: Path) -> None:
        while True:
            batch = [await self.log_queue.get()]
            while len(batch) < 64 and not self.log_queue.empty():
                batch.append(self.log_queue.get_nowait())
            try:
                await asyncio.to_thread(self._append_log, path, batch)
            except OSError as error:
                if not self.log_errors:
                    LOGGER.warning("Could not write event log: %s", error)
                self.log_errors += len(batch)
            finally:
                for _ in batch:
                    self.log_queue.task_done()

    @asynccontextmanager
    async def running(self):
        tasks = [asyncio.create_task(self._process())]
        if self.log_path is not None:
            tasks.append(asyncio.create_task(self._write_log(self.log_path)))
        try:
            yield
        finally:
            await self.inbox.join()
            await self.log_queue.join()
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    async def summary(self) -> dict:
        samples = [(key, tuple(values)) for key, values in self.series.items()]
        counters = {
            "accepted": self.accepted,
            "invalid": self.invalid,
            "ingest_dropped": self.ingest_dropped,
            "subscriber_dropped": self.subscriber_dropped,
            "log_dropped": self.log_dropped,
            "log_errors": self.log_errors,
        }
        counters["metrics"] = await asyncio.to_thread(summarize_series, samples)
        return counters
