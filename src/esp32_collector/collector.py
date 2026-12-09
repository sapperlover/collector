"""Collect ESP32 media or replay a file for WebSocket consumers."""

import argparse
import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from contextlib import aclosing, contextmanager, suppress
from dataclasses import dataclass
from email.message import Message
from importlib.resources import files
import logging
import math
from pathlib import Path
import struct
from time import monotonic_ns
from urllib.parse import urlsplit
from uuid import uuid4

import aiohttp
from aiohttp import web

from .events import MAX_EVENT_BYTES, ReturnEvents
from .protocol import (
    AUDIO_QUEUE_SIZE, AUDIO_RATE, MAX_INPUT_BYTES, AudioFrame, TextInput,
    decode_frame, decode_packet, encode_audio, encode_frame,
)
from .replay import add_video_arguments, frame_interval_ns, replay_samples, resolve_replay, transform_jpeg, video_options


LOGGER = logging.getLogger(__name__)
READ_SIZE = 64 * 1024
RETRY_MIN = 0.25
RETRY_MAX = 5.0
FRAME_HISTORY = 4096
TEXT_QUEUE_SIZE = 16
ESP32_AUDIO_HEADER = struct.Struct("<IIHH")


@dataclass(frozen=True)
class Settings:
    camera_url: str | None = None
    mode: str = "snapshot"
    fps: float = 2.0
    camera_timeout: float = 2.0
    max_frame_bytes: int = 4 * 1024 * 1024
    send_timeout: float = 2.0
    publish_url: str | None = None
    events_log: Path | None = None
    audio_url: str | None = None
    replay_path: Path | None = None
    mjpeg_fps: float | None = None
    replay_fps: float | None = None
    max_video_side: int | None = None
    jpeg_quality: int | None = None


class FrameHub:
    """Give each consumer its own one-frame queue."""

    def __init__(self, track_capture_times: bool = False):
        self.stream_id = uuid4().hex
        self.started_ns = monotonic_ns()
        self.last_timestamp_ns = -1
        self.last_capture_ns = self.started_ns
        self.frames = 0
        self.jpeg_bytes = 0
        self.replaced_frames = 0
        self.capture_errors = 0
        self.forward_connected = False
        self.capture_times = [0] * FRAME_HISTORY if track_capture_times else None
        self.upload_times: list[tuple[int, int] | None] = [None] * FRAME_HISTORY
        self.queues: dict[asyncio.Queue[bytes], asyncio.Event | None] = {}
        self.subscribed = asyncio.Event()

    @contextmanager
    def subscribe(self, wakeup: asyncio.Event | None = None) -> Iterator[asyncio.Queue[bytes]]:
        queue: asyncio.Queue[bytes] = asyncio.Queue(maxsize=1)
        self.queues[queue] = wakeup
        self.subscribed.set()
        try:
            yield queue
        finally:
            del self.queues[queue]

    def publish(self, jpeg: bytes, camera_timestamp: str | None, *, timestamp_ns: int | None = None,
                capture_ns: int | None = None) -> None:
        self.last_capture_ns = monotonic_ns() if capture_ns is None else capture_ns
        if timestamp_ns is None:
            timestamp_ns = self.last_capture_ns - self.started_ns
        timestamp_ns = max(timestamp_ns, self.last_timestamp_ns + 1)
        self.last_timestamp_ns = timestamp_ns
        self.frames += 1
        self.jpeg_bytes += len(jpeg)
        if self.capture_times is not None:
            self.capture_times[(self.frames - 1) % FRAME_HISTORY] = self.last_capture_ns
        if not self.queues:
            return

        packet = encode_frame(self.stream_id, self.frames, timestamp_ns, camera_timestamp, jpeg)
        for queue, wakeup in self.queues.items():
            if queue.full():
                queue.get_nowait()
                self.replaced_frames += 1
            queue.put_nowait(packet)
            if wakeup is not None:
                wakeup.set()

    def capture_time(self, stream_id: str, frame_id: int) -> int | None:
        if (
            self.capture_times is None
            or stream_id != self.stream_id
            or not max(0, self.frames - FRAME_HISTORY) < frame_id <= self.frames
        ):
            return None
        return self.capture_times[(frame_id - 1) % FRAME_HISTORY]

    def mark_upload(self, packet: bytes) -> None:
        header, _ = decode_frame(packet)
        frame_id = header["frame_id"]
        self.upload_times[(frame_id - 1) % FRAME_HISTORY] = (frame_id, monotonic_ns())

    def upload_time(self, stream_id: str, frame_id: int) -> int | None:
        entry = self.upload_times[(frame_id - 1) % FRAME_HISTORY]
        if stream_id == self.stream_id and entry is not None and entry[0] == frame_id:
            return entry[1]
        return None

    def status(self) -> dict:
        age_ms = None
        if self.frames:
            age_ms = (monotonic_ns() - self.last_capture_ns) / 1e6
        return {
            "stream_id": self.stream_id,
            "frames": self.frames,
            "jpeg_bytes": self.jpeg_bytes,
            "capture_errors": self.capture_errors,
            "subscribers": len(self.queues),
            "replaced_frames": self.replaced_frames,
            "forward_connected": self.forward_connected,
            "last_frame_age_ms": age_ms,
        }


async def read_jpeg(
    read_chunk: Callable[[int], Awaitable[bytes]], length: str | None, limit: int
) -> bytes:
    expected = int(length) if length is not None else None
    if expected is not None and not 4 <= expected <= limit:
        raise ValueError("Invalid JPEG length")
    chunks = []
    size = 0
    while chunk := await read_chunk(READ_SIZE):
        size += len(chunk)
        if size > limit:
            raise ValueError("JPEG exceeds the configured size limit")
        chunks.append(chunk)
    jpeg = b"".join(chunks)
    if expected is not None and size != expected:
        raise ValueError("JPEG length does not match the response header")
    return check_jpeg(jpeg)


def check_jpeg(jpeg: bytes) -> bytes:
    if len(jpeg) < 4 or not jpeg.startswith(b"\xff\xd8"):
        raise ValueError("Camera response is not a JPEG")
    return jpeg


async def mjpeg_frames(
    response: aiohttp.ClientResponse, limit: int
) -> AsyncIterator[tuple[bytes, str | None]]:
    header = Message()
    header["Content-Type"] = response.headers.get("Content-Type", "")
    boundary = header.get_boundary()
    if header.get_content_maintype() != "multipart" or not boundary:
        raise ValueError("Expected a multipart MJPEG stream with a boundary")
    delimiter = b"--" + boundary.encode("ascii")
    closing_delimiter = delimiter + b"--"
    stream = response.content
    while line := await stream.readline():
        marker = line.rstrip(b"\r\n")
        if not marker:
            continue
        if marker == closing_delimiter:
            return
        if marker != delimiter:
            raise ValueError("Unexpected MJPEG boundary")

        length = None
        camera_timestamp = None
        header_bytes = 0
        while (line := await stream.readline()) not in (b"\r\n", b"\n"):
            header_bytes += len(line)
            if not line or header_bytes > 8192:
                raise ValueError("Incomplete or oversized MJPEG part headers")
            name, _, value = line.partition(b":")
            name = name.lower()
            if name == b"content-length":
                length = int(value)
            elif name == b"x-timestamp":
                camera_timestamp = value.strip().decode("ascii")

        if length is None or not 4 <= length <= limit:
            raise ValueError("Invalid MJPEG Content-Length")
        # ESP32 sends the next separator with the next frame. Emit as soon
        # as the declared JPEG bytes arrive instead of waiting for it.
        jpeg = check_jpeg(await stream.readexactly(length))
        yield jpeg, camera_timestamp
        await asyncio.sleep(0)


async def camera_frames(
    client: aiohttp.ClientSession, settings: Settings
) -> AsyncIterator[tuple[bytes, str | None]]:
    camera_url = settings.camera_url
    assert camera_url is not None
    if settings.mode == "snapshot":
        timeout = aiohttp.ClientTimeout(total=settings.camera_timeout)
        period = 1 / settings.fps
        loop = asyncio.get_running_loop()
        while True:
            started = loop.time()
            async with client.get(camera_url, timeout=timeout) as response:
                response.raise_for_status()
                jpeg = await read_jpeg(
                    response.content.read, response.headers.get("Content-Length"), settings.max_frame_bytes
                )
                camera_timestamp = response.headers.get("X-Timestamp")
            yield jpeg, camera_timestamp
            await asyncio.sleep(max(0, started + period - loop.time()))

    async with client.get(camera_url) as response:
        response.raise_for_status()
        async for frame in mjpeg_frames(response, settings.max_frame_bytes):
            yield frame


async def collect(client: aiohttp.ClientSession, settings: Settings, hub: FrameHub) -> None:
    backoff = RETRY_MIN
    interval_ns = frame_interval_ns(settings.mjpeg_fps) if settings.mjpeg_fps is not None else None
    last_slot = -1
    transform = settings.max_video_side is not None or settings.jpeg_quality is not None
    while True:
        try:
            async for jpeg, camera_timestamp in camera_frames(client, settings):
                captured_ns = monotonic_ns()
                if interval_ns is not None:
                    slot = (captured_ns - hub.started_ns) // interval_ns
                    if slot == last_slot:
                        continue
                    last_slot = slot
                if transform:
                    jpeg = await asyncio.to_thread(transform_jpeg, jpeg, settings.max_frame_bytes,
                                                   settings.max_video_side, settings.jpeg_quality)
                hub.publish(jpeg, camera_timestamp, capture_ns=captured_ns)
                backoff = RETRY_MIN
            LOGGER.info("Camera stream ended; reconnecting")
        except (aiohttp.ClientError, OSError, asyncio.TimeoutError, EOFError, ValueError) as error:
            hub.capture_errors += 1
            LOGGER.warning("Camera read failed (%s); retrying in %.2fs", type(error).__name__, backoff)
        await asyncio.sleep(backoff)
        backoff = min(backoff * 2, RETRY_MAX)


class Uplink:
    def __init__(self):
        self.wakeup = asyncio.Event()
        self.first_connection = asyncio.Event()
        self.audio = asyncio.Queue(AUDIO_QUEUE_SIZE)
        self.text = asyncio.Queue(TEXT_QUEUE_SIZE)
        self.connected = False
        self.audio_packets = 0
        self.audio_errors = 0
        self.audio_missing = 0
        self.audio_dropped = 0

    def publish_audio(self, stream_id: str, sequence: int, timestamp_ns: int, pcm: bytes) -> None:
        self.audio_packets += 1
        if not self.connected or self.audio.full():
            self.audio_dropped += 1
        else:
            self.audio.put_nowait(encode_audio(stream_id, sequence, timestamp_ns, pcm))
            self.wakeup.set()

    def disconnect(self):
        self.connected = False
        self.audio_dropped += self.audio.qsize()
        for queue in (self.audio, self.text):
            while not queue.empty():
                queue.get_nowait()

    async def send(self, socket, frames, timeout, mark_upload):
        while True:
            await self.wakeup.wait()
            self.wakeup.clear()
            for queue, sender in ((self.text, socket.send_str), (frames, socket.send_bytes),
                                  (self.audio, socket.send_bytes)):
                if not queue.empty():
                    packet = queue.get_nowait()
                    if queue is frames:
                        mark_upload(packet)
                    await asyncio.wait_for(sender(packet), timeout)
                if not queue.empty():
                    self.wakeup.set()


async def collect_audio(client: aiohttp.ClientSession, settings: Settings, hub: FrameHub, uplink: Uplink):
    sequence, last_end = 0, 0
    backoff = RETRY_MIN
    while True:
        try:
            async with client.ws_connect(settings.audio_url, heartbeat=20, max_msg_size=65536) as socket:
                previous = None
                first_device_ms = anchor_ns = 0
                async for message in socket:
                    if message.type != aiohttp.WSMsgType.BINARY:
                        continue
                    data = message.data
                    if len(data) < ESP32_AUDIO_HEADER.size:
                        uplink.audio_errors += 1
                        continue
                    source_seq, device_ms, samples, _ = ESP32_AUDIO_HEADER.unpack_from(data)
                    pcm = data[ESP32_AUDIO_HEADER.size:]
                    if not 0 < samples <= AUDIO_RATE or len(pcm) != samples * 2:
                        uplink.audio_errors += 1
                        continue
                    duration = samples * 1_000_000_000 // AUDIO_RATE
                    received_start = max(0, monotonic_ns() - hub.started_ns - duration)
                    advance = 1 if previous is None else (source_seq - previous) % (2**32)
                    if advance == 0 or advance >= 2**31:
                        uplink.audio_errors += 1
                        continue
                    if previous is None:
                        first_device_ms = device_ms
                        anchor_ns = max(last_end, received_start)
                    elapsed_ms = (device_ms - first_device_ms) % (2**32)
                    if elapsed_ms >= 2**31:
                        uplink.audio_errors += 1
                        continue
                    # The device can finish several packets in one DMA read period.
                    # Keep their sample order and preserve gaps on the capture clock.
                    timestamp = max(anchor_ns + elapsed_ms * 1_000_000, last_end + (advance - 1) * duration)
                    previous = source_seq
                    last_end = timestamp + duration
                    sequence += advance
                    uplink.audio_missing += advance - 1
                    uplink.publish_audio(hub.stream_id, sequence, timestamp, pcm)
                    backoff = RETRY_MIN
        except (aiohttp.ClientError, OSError, asyncio.TimeoutError) as error:
            uplink.audio_errors += 1
            LOGGER.warning("Microphone read failed (%s); reconnecting", type(error).__name__)
        await asyncio.sleep(backoff)
        backoff = min(backoff * 2, RETRY_MAX)


WebSocket = web.WebSocketResponse | aiohttp.ClientWebSocketResponse
SOCKET_ERRORS = (aiohttp.ClientError, OSError, asyncio.TimeoutError, RuntimeError)


async def run_socket(
    socket: WebSocket,
    queue: asyncio.Queue,
    sender: Callable,
    timeout: float,
    on_text: Callable[[str, int], None] | None = None,
) -> None:
    async def send() -> None:
        while True:
            packet = await queue.get()
            await asyncio.wait_for(sender(packet), timeout)

    async def receive() -> None:
        async for message in socket:
            if on_text is not None and message.type == aiohttp.WSMsgType.TEXT:
                on_text(message.data, monotonic_ns())
                await asyncio.sleep(0)

    await run_pair(send(), receive())


async def run_pair(first, second):
    tasks = (asyncio.create_task(first), asyncio.create_task(second))
    try:
        done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        for task in done:
            task.result()
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


async def send_frames(
    socket: WebSocket,
    hub: FrameHub,
    timeout: float,
    on_text: Callable[[str, int], None] | None = None,
) -> None:
    with hub.subscribe() as queue:
        await run_socket(socket, queue, socket.send_bytes, timeout, on_text)


async def close_socket(socket: WebSocket, timeout: float, **kwargs) -> None:
    with suppress(aiohttp.ClientError, OSError, asyncio.TimeoutError):
        await asyncio.wait_for(socket.close(**kwargs), timeout)


async def forward(
    client: aiohttp.ClientSession, settings: Settings, hub: FrameHub, events: ReturnEvents,
    uplink: Uplink, audio_subscribers: set,
) -> None:
    assert settings.publish_url is not None
    loop = asyncio.get_running_loop()
    backoff = RETRY_MIN

    async def receive(socket):
        async for message in socket:
            if message.type == aiohttp.WSMsgType.TEXT:
                events.submit(message.data, monotonic_ns())
            elif message.type == aiohttp.WSMsgType.BINARY:
                try:
                    header, payload = decode_packet(message.data)
                    audio = AudioFrame.from_media(header, payload, output=True)
                    if audio.stream_id != hub.stream_id:
                        continue
                except (ValueError, RecursionError):
                    continue
                for queue in audio_subscribers:
                    if not queue.full():
                        queue.put_nowait(message.data)

    while True:
        try:
            socket = await client.ws_connect(
                settings.publish_url, heartbeat=20, compress=0,
                max_msg_size=max(MAX_EVENT_BYTES, 112 * 1024),
            )
            connected_at = loop.time()
            try:
                hub.forward_connected = True
                uplink.connected = True
                with hub.subscribe(uplink.wakeup) as frames:
                    uplink.first_connection.set()
                    await run_pair(uplink.send(socket, frames, settings.send_timeout, hub.mark_upload), receive(socket))
            finally:
                hub.forward_connected = False
                uplink.disconnect()
                await close_socket(socket, settings.send_timeout)
                if loop.time() - connected_at >= RETRY_MAX:
                    backoff = RETRY_MIN
        except SOCKET_ERRORS as error:
            LOGGER.warning("Frame forwarding failed (%s); reconnecting", type(error).__name__)
        await asyncio.sleep(backoff)
        backoff = min(backoff * 2, RETRY_MAX)


def create_app(settings: Settings) -> web.Application:
    replay_path = settings.replay_path
    if (settings.camera_url is None) == (replay_path is None):
        raise ValueError("Configure exactly one camera or replay source")
    if replay_path is not None and settings.audio_url:
        raise ValueError("Replay audio comes from the media file. --audio-url requires --camera-url")
    hub = FrameHub(track_capture_times=bool(settings.publish_url))
    events = ReturnEvents(hub.capture_time, settings.events_log, upload_time=hub.upload_time)
    sockets: set[web.WebSocketResponse] = set()
    audio_subscribers: set[asyncio.Queue[bytes]] = set()
    uplink = Uplink()
    app = web.Application(client_max_size=MAX_INPUT_BYTES)
    viewer = files("esp32_collector").joinpath("event_view.html").read_text(encoding="utf-8")
    replay_state = "waiting"
    replay_error = None

    async def health(_request):
        status = {**hub.status(), "audio_packets": uplink.audio_packets, "audio_missing": uplink.audio_missing,
                  "audio_dropped": uplink.audio_dropped, "audio_errors": uplink.audio_errors}
        if replay_path is not None:
            status.update(replay_state=replay_state, replay_error=replay_error)
        return web.json_response(status)

    async def submit_text(request):
        if request.content_type != "application/json":
            raise web.HTTPUnsupportedMediaType(text="Expected application/json")
        try:
            payload = await request.json()
            if not isinstance(payload, dict):
                raise ValueError("Expected a JSON object")
            command = TextInput(hub.stream_id, payload.get("request_id", uuid4().hex), payload.get("text"))
            command = TextInput.from_message(command.encode())
        except (ValueError, RecursionError) as error:
            raise web.HTTPBadRequest(text=str(error)) from error
        if not uplink.connected:
            raise web.HTTPServiceUnavailable(text="Model is disconnected")
        if uplink.text.full():
            raise web.HTTPTooManyRequests(text="Text input queue is full")
        events.track_request(hub.stream_id, command.request_id, monotonic_ns())
        uplink.text.put_nowait(command.encode())
        uplink.wakeup.set()
        return web.json_response({"request_id": command.request_id, "state": "queued"}, status=202)

    async def event_summary(_request):
        return web.json_response(await events.summary())

    async def event_view(_request):
        return web.Response(text=viewer, content_type="text/html")

    async def subscribe(request, *, return_events: bool):
        socket = web.WebSocketResponse(
            heartbeat=20, compress=False, max_msg_size=1024, timeout=settings.send_timeout
        )
        await socket.prepare(request)
        sockets.add(socket)
        try:
            if return_events:
                with events.subscribe(include_metrics=request.query.get("metrics") != "0") as queue:
                    await run_socket(socket, queue, socket.send_str, settings.send_timeout)
            else:
                await send_frames(socket, hub, settings.send_timeout)
        except SOCKET_ERRORS as error:
            LOGGER.debug("Subscriber disconnected (%s)", type(error).__name__)
        finally:
            sockets.discard(socket)
            await close_socket(socket, settings.send_timeout, drain=False)
        return socket

    async def frames(request):
        return await subscribe(request, return_events=False)

    async def returned(request):
        return await subscribe(request, return_events=True)

    async def returned_audio(request):
        socket = web.WebSocketResponse(heartbeat=20, compress=False, max_msg_size=1024)
        await socket.prepare(request)
        queue = asyncio.Queue(AUDIO_QUEUE_SIZE)
        audio_subscribers.add(queue)
        sockets.add(socket)
        try:
            await run_socket(socket, queue, socket.send_bytes, settings.send_timeout)
        except SOCKET_ERRORS:
            pass
        finally:
            audio_subscribers.remove(queue)
            sockets.discard(socket)
            await close_socket(socket, settings.send_timeout, drain=False)
        return socket

    async def close_sockets(_app):
        await asyncio.gather(
            *(close_socket(socket, settings.send_timeout, code=1001, drain=False) for socket in list(sockets))
        )

    async def play(path: Path) -> None:
        nonlocal replay_state, replay_error
        ready = uplink.first_connection if settings.publish_url else hub.subscribed
        await ready.wait()
        replay_state = "playing"
        try:
            stream = replay_samples(path, include_audio=bool(settings.publish_url),
                                    max_frame_bytes=settings.max_frame_bytes, replay_fps=settings.replay_fps,
                                    max_video_side=settings.max_video_side, jpeg_quality=settings.jpeg_quality)
            audio_sequence = 0
            async with aclosing(stream):
                async for sample in stream:
                    if sample.kind == "image":
                        hub.publish(sample.body, None, timestamp_ns=sample.timestamp_ns)
                    else:
                        audio_sequence += 1
                        uplink.publish_audio(hub.stream_id, audio_sequence, sample.timestamp_ns, sample.body)
            replay_state = "finished"
        except (OSError, ValueError) as error:
            hub.capture_errors += 1
            replay_state = "error"
            replay_error = str(error)
            LOGGER.error("Dataset replay failed: %s", error)

    async def background(_app):
        timeout = aiohttp.ClientTimeout(
            total=None, sock_connect=settings.camera_timeout, sock_read=settings.camera_timeout
        )
        async with events.running(), aiohttp.ClientSession(timeout=timeout, auto_decompress=False) as client:
            source = collect(client, settings, hub) if replay_path is None else play(replay_path)
            tasks = [asyncio.create_task(source)]
            if settings.publish_url:
                tasks.append(asyncio.create_task(forward(client, settings, hub, events, uplink, audio_subscribers)))
                if settings.audio_url:
                    tasks.append(asyncio.create_task(collect_audio(client, settings, hub, uplink)))
            try:
                yield
            finally:
                for task in tasks:
                    task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)

    app.router.add_get("/health", health)
    app.router.add_get("/frames", frames)
    app.router.add_get("/events", returned)
    app.router.add_get("/audio", returned_audio)
    app.router.add_post("/input", submit_text)
    app.router.add_get("/event-summary", event_summary)
    app.router.add_get("/event-view", event_view)
    app.on_shutdown.append(close_sockets)
    app.cleanup_ctx.append(background)
    return app


def positive_float(text: str) -> float:
    number = float(text)
    if not math.isfinite(number) or number <= 0:
        raise argparse.ArgumentTypeError("must be finite and greater than zero")
    return number


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--camera-url", help="ESP32 /capture or /stream URL")
    source.add_argument("--replay", type=Path, help="Local video file or JSON manifest with rel_path entries")
    parser.add_argument("--clip", help="Select a clip by its rel_path in a replay manifest")
    parser.add_argument("--mode", choices=("snapshot", "mjpeg"), default="snapshot")
    parser.add_argument("--fps", type=positive_float, help="Camera sampling rate (snapshot default: 2 fps)")
    add_video_arguments(parser)
    parser.add_argument("--bind", default="127.0.0.1", help="Address for the local subscription server")
    parser.add_argument("--port", type=int, default=8090)
    parser.add_argument("--publish-url", help="Optional ws:// or wss:// endpoint that accepts published frames")
    parser.add_argument("--audio-url", help="ESP32 microphone WebSocket URL ending in /ws_audio_v2")
    parser.add_argument("--events-log", type=Path, help="Optional JSONL file for model events")
    parser.add_argument("--camera-timeout", type=positive_float, default=2.0)
    parser.add_argument("--send-timeout", type=positive_float, default=2.0)
    parser.add_argument("--max-frame-bytes", type=int, default=4 * 1024 * 1024)
    parser.add_argument("--debug", action="store_true")
    args = parser.parse_args()
    try:
        video = video_options(args)
        if args.max_video_side is not None or args.jpeg_quality is not None:
            import PIL.Image
    except ImportError:
        parser.error("JPEG resizing and encoding require Pillow (pip install '.[replay]')")
    except ValueError as error:
        parser.error(str(error))
    replay_path = None
    if args.replay is not None:
        try:
            replay_path = resolve_replay(args.replay, args.clip)
        except (OSError, ValueError) as error:
            parser.error(str(error))
    else:
        camera = urlsplit(args.camera_url)
        if camera.scheme not in ("http", "https") or not camera.hostname:
            parser.error("--camera-url must be an HTTP(S) URL")
        if args.clip is not None:
            parser.error("--clip requires a JSON replay manifest")
        if args.replay_fps is not None:
            parser.error("--replay-fps requires --replay; use --fps for a camera")
    if args.publish_url:
        destination = urlsplit(args.publish_url)
        if destination.scheme not in ("ws", "wss") or not destination.hostname:
            parser.error("--publish-url must be a WebSocket URL")
    if args.audio_url:
        audio = urlsplit(args.audio_url)
        if replay_path is not None:
            parser.error("--audio-url requires --camera-url. Replay audio comes from the media file")
        if not args.publish_url or audio.scheme not in ("ws", "wss") or not audio.hostname:
            parser.error("--audio-url must be a WebSocket URL and requires --publish-url")
    if not 1 <= args.port <= 65535:
        parser.error("--port must be between 1 and 65535")
    if args.max_frame_bytes < 4:
        parser.error("--max-frame-bytes must be at least 4")
    settings = Settings(
        camera_url=args.camera_url,
        mode=args.mode,
        fps=args.fps if args.fps is not None else 2.0,
        mjpeg_fps=args.fps if args.mode == "mjpeg" else None,
        camera_timeout=args.camera_timeout,
        max_frame_bytes=args.max_frame_bytes,
        send_timeout=args.send_timeout,
        publish_url=args.publish_url,
        events_log=args.events_log.expanduser() if args.events_log else None,
        audio_url=args.audio_url,
        replay_path=replay_path,
        **video,
    )
    logging.basicConfig(
        level=logging.DEBUG if args.debug else logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
    )
    web.run_app(create_app(settings), host=args.bind, port=args.port, access_log=None)
