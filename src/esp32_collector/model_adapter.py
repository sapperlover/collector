"""Receive collector frames and return events for a single streaming model session."""

import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from dataclasses import dataclass
import logging
from typing import Protocol
from uuid import uuid4

from aiohttp import WSMsgType, web

from .collector import TEXT_QUEUE_SIZE, close_socket
from .protocol import (
    HEADER_LENGTH, MAX_HEADER_BYTES, VERSION, TextInput, decode_frame, decode_input, decode_packet, stream_identity,
)


LOGGER = logging.getLogger(__name__)
MAX_JPEG_BYTES = 4 * 1024 * 1024
MAX_IMAGE_PIXELS = 16 * 1024 * 1024
SEND_TIMEOUT = 2.0
MAX_MEDIA_MESSAGE = MAX_JPEG_BYTES + MAX_HEADER_BYTES + HEADER_LENGTH.size + 1


class InvalidImage(ValueError):
    """The packet header was valid, but its JPEG could not be decoded."""


@dataclass(frozen=True)
class Frame:
    stream_id: str
    frame_id: int
    timestamp_ns: int
    jpeg: memoryview

    @classmethod
    def from_packet(cls, packet: bytes):
        header, jpeg = decode_frame(packet)
        return cls.from_media(header, jpeg)

    @classmethod
    def from_media(cls, header, jpeg):
        if header.get("kind", "image") != "image":
            raise ValueError("Expected an image frame")
        stream = stream_identity(header)
        frame_id = header.get("frame_id")
        timestamp_ns = header.get("timestamp_ns")
        if type(frame_id) is not int or frame_id < 1:
            raise ValueError("Invalid frame_id")
        if type(timestamp_ns) is not int or not 0 <= timestamp_ns < 2**63:
            raise ValueError("Invalid timestamp_ns")
        if not 4 <= len(jpeg) <= MAX_JPEG_BYTES or jpeg[:2] != b"\xff\xd8":
            raise ValueError("Invalid JPEG frame")
        return cls(stream, frame_id, timestamp_ns, jpeg)


@dataclass(frozen=True)
class InferenceResult:
    first_id: int
    last_id: int
    timestamp_s: float
    score: float | None
    triggered: bool
    inference_ms: float
    answer: str
    reset_required: bool = False


class Model(Protocol):
    def push(self, frame: Frame, timestamp_s: float) -> InferenceResult | None: ...

    def reset(self) -> None: ...


def create_stream_app(
    model: Model,
    *,
    pipeline_id: str,
    frame_buffer: int,
    work_unit: str,
    count_field: str,
    score_name: str,
    score_unit: str,
    max_steps: int | None = None,
    mode: str | None = None,
) -> web.Application:
    executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix=pipeline_id)
    active: web.WebSocketResponse | None = None
    busy = asyncio.Lock()
    counts = dict(frames_received=0, frames_invalid=0, frames_dropped=0, answers=0, errors=0)
    counts[count_field] = 0
    mode_field = {"mode": mode} if mode is not None else {}

    async def health(_request):
        return web.json_response({"ready": True, "connected": active is not None, **mode_field, **counts})

    async def infer(socket, buffer, commands):
        loop = asyncio.get_running_loop()
        first = await buffer.get()
        if first is None:
            return
        session_id = uuid4().hex
        origin_ns = first.timestamp_ns
        steps = 0
        reset_pending = False
        active_request_id = None

        async def emit(event_type, payload, result=None):
            event = dict(version=VERSION, type=event_type, stream_id=first.stream_id,
                         pipeline_id=pipeline_id, session_id=session_id, payload=payload)
            if result is not None:
                if active_request_id is not None:
                    event["payload"] = {**payload, "request_id": active_request_id}
                if work_unit == "frame":
                    event["frame_id"] = result.last_id
                else:
                    event.update(frame_start_id=result.first_id, frame_end_id=result.last_id)
            await asyncio.wait_for(socket.send_json(event), timeout=SEND_TIMEOUT)

        async def emit_result(result):
            counts[count_field] += 1
            await emit("status", dict(state=f"{work_unit}_processed", timestamp_s=result.timestamp_s,
                                      triggered=result.triggered, **mode_field), result)
            await emit("metric", dict(stage="model", name=f"{work_unit}_inference", unit="ms",
                                      value=result.inference_ms, **mode_field), result)
            if result.score is not None:
                await emit("metric", dict(stage="model", name=score_name, unit=score_unit,
                                          value=result.score), result)
            if result.answer:
                counts["answers"] += 1
                await emit("message", dict(text=result.answer, timestamp_s=result.timestamp_s), result)

        frame = first
        try:
            await emit("status", {"state": "ready", **mode_field})
            while frame is not None:
                while not commands.empty():
                    command = commands.get_nowait()
                    try:
                        set_prompt = getattr(model, "set_prompt", None)
                        if set_prompt is None:
                            raise ValueError("This adapter does not accept text input")
                        await loop.run_in_executor(executor, set_prompt, command.text)
                    except ValueError as error:
                        await emit("status", {"state": "input_rejected", "request_id": command.request_id,
                                              "detail": str(error)})
                    else:
                        steps, reset_pending, origin_ns = 0, False, frame.timestamp_ns
                        session_id = uuid4().hex
                        active_request_id = command.request_id
                        await emit("status", {"state": "input_applied", "request_id": command.request_id,
                                              **mode_field})
                if reset_pending or steps == max_steps:
                    await loop.run_in_executor(executor, model.reset)
                    steps = 0
                    reset_pending = False
                    origin_ns = frame.timestamp_ns
                    session_id = uuid4().hex
                    await emit("status", {"state": "session_reset", **mode_field})

                timestamp_s = (frame.timestamp_ns - origin_ns) / 1e9
                try:
                    result = await loop.run_in_executor(executor, model.push, frame, timestamp_s)
                except InvalidImage:
                    counts["frames_invalid"] += 1
                    result = None
                if result is not None:
                    steps += 1
                    reset_pending = result.reset_required
                    await emit_result(result)
                frame = await buffer.get()
            flush = getattr(model, "flush", None)
            if flush is not None:
                result = await loop.run_in_executor(executor, flush)
                if result is not None:
                    await emit_result(result)
            await emit("status", {"state": "stream_finished", **counts})
        except (ConnectionError, asyncio.TimeoutError):
            pass
        except Exception:
            counts["errors"] += 1
            LOGGER.exception("%s inference failed", pipeline_id)
            with suppress(ConnectionError, RuntimeError, asyncio.TimeoutError):
                await emit("status", {"state": "inference_error", "detail": "See adapter log"})
        finally:
            await close_socket(socket, SEND_TIMEOUT, drain=False)

    async def ingest(request):
        nonlocal active
        if busy.locked():
            raise web.HTTPServiceUnavailable(text=f"{pipeline_id.capitalize()} already has an active stream")
        async with busy:
            socket = web.WebSocketResponse(heartbeat=20, compress=False, timeout=SEND_TIMEOUT,
                                           max_msg_size=MAX_MEDIA_MESSAGE)
            await socket.prepare(request)
            active = socket
            # One extra slot lets end-of-stream follow the last buffered frame.
            buffer: asyncio.Queue[Frame | None] = asyncio.Queue(frame_buffer + 1)
            commands: asyncio.Queue[TextInput] = asyncio.Queue(TEXT_QUEUE_SIZE)
            worker = asyncio.create_task(infer(socket, buffer, commands))
            stream_id, last_id, last_ns = None, 0, -1
            try:
                async for message in socket:
                    try:
                        if message.type == WSMsgType.TEXT:
                            control = decode_input(message.data)
                            if control.get("type") == "input.end":
                                if not last_id or stream_identity(control) != stream_id:
                                    raise ValueError("Invalid end-of-stream marker")
                                buffer.put_nowait(None)
                                await worker
                                break
                            command = TextInput.from_event(control)
                            if stream_id not in (None, command.stream_id):
                                raise ValueError("Stream identity changed")
                            stream_id = command.stream_id
                            if commands.full():
                                await socket.close(code=1013, message=b"Text input queue is full", drain=False)
                                break
                            commands.put_nowait(command)
                            continue
                        if message.type != WSMsgType.BINARY:
                            continue
                        header, body = decode_packet(message.data)
                        if header.get("kind") == "audio":
                            continue
                        frame = Frame.from_media(header, body)
                        if stream_id not in (None, frame.stream_id) or frame.frame_id <= last_id or frame.timestamp_ns <= last_ns:
                            raise ValueError("Stream identity or frame order changed")
                    except (ValueError, RecursionError):
                        counts["frames_invalid"] += 1
                    else:
                        stream_id, last_id, last_ns = frame.stream_id, frame.frame_id, frame.timestamp_ns
                        counts["frames_received"] += 1
                        if buffer.qsize() == frame_buffer:
                            buffer.get_nowait()
                            counts["frames_dropped"] += 1
                        buffer.put_nowait(frame)
                    await asyncio.sleep(0)
            finally:
                worker.cancel()
                await asyncio.gather(worker, return_exceptions=True)
                # The single executor runs reset after any in-flight model call.
                try:
                    reset_stream = getattr(model, "reset_stream", model.reset)
                    await asyncio.get_running_loop().run_in_executor(executor, reset_stream)
                finally:
                    active = None
                    await close_socket(socket, SEND_TIMEOUT, drain=False)
            return socket

    async def shutdown(_app):
        if active is not None:
            await close_socket(active, SEND_TIMEOUT, code=1001, drain=False)

    async def cleanup(_app):
        await asyncio.to_thread(executor.shutdown)

    app = web.Application()
    app.router.add_get("/health", health)
    app.router.add_get("/ingest", ingest)
    app.on_shutdown.append(shutdown)
    app.on_cleanup.append(cleanup)
    return app


