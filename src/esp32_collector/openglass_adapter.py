"""Bridge the collector's media stream to the native OpenGlass video-duplex Gateway."""

import argparse
import asyncio
from array import array
import base64
from collections import OrderedDict, deque
from contextlib import suppress
from dataclasses import dataclass
import json
import logging
from math import isfinite
from pathlib import Path
import ssl
import sys
from threading import Lock
from time import monotonic_ns
from uuid import uuid4

import aiohttp
from aiohttp import web
from yarl import URL

from .collector import TEXT_QUEUE_SIZE, close_socket, run_pair
from .model_adapter import Frame, MAX_MEDIA_MESSAGE, SEND_TIMEOUT
from .protocol import AUDIO_RATE, OUTPUT_AUDIO_RATE, VERSION, AudioFrame, TextInput, decode_packet, encode_audio


LOGGER = logging.getLogger(__name__)
CHUNK_SAMPLES = AUDIO_RATE
NS = 1_000_000_000
BUFFER_SAMPLES = CHUNK_SAMPLES * 3
OUTPUT_BLOCK = OUTPUT_AUDIO_RATE * 4 // 2
MAX_TURN_CHARS = 8000
MAX_TRACKED_CHUNKS = 256
QUESTION_METRIC_AGE_NS = 60 * NS
DEFAULT_PROMPT = "You are a helpful assistant. Answer the user's spoken questions briefly using the live audio and camera."
NATIVE_METRICS = {
    "wall_clock_ms": ("chunk_inference", "ms"),
    "prefill_ms": ("prefill", "ms"),
    "generate_ms": ("generate", "ms"),
    "cost_llm_ms": ("llm", "ms"),
    "cost_tts_prep_ms": ("tts_prepare", "ms"),
    "cost_tts_ms": ("tts", "ms"),
    "cost_token2wav_ms": ("token2wav", "ms"),
    "kv_cache_length": ("kv_cache", "tokens"),
    "n_tokens": ("generated_tokens", "tokens"),
    "n_tts_tokens": ("tts_tokens", "tokens"),
    "vision_tokens": ("vision_tokens", "tokens"),
    "vision_slices": ("vision_slices", "slices"),
}


@dataclass
class Chunk:
    index: int
    sent_ns: int
    frame_id: int | None
    frame_received_ns: int | None
    request_id: str | None
    seen: bool = False
    complete: bool = False
    has_text: bool = False


@dataclass(frozen=True)
class Question:
    request_id: str
    first_chunk: int
    sent_ns: int


def to_samples(timestamp_ns: int) -> int:
    return (timestamp_ns * AUDIO_RATE + NS // 2) // NS


def float32_pcm(pcm: bytes) -> bytes:
    samples = array("h")
    samples.frombytes(pcm)
    if sys.byteorder != "little":
        samples.byteswap()
    result = array("f", (sample / 32768 for sample in samples))
    if sys.byteorder != "little":
        result.byteswap()
    return result.tobytes()


class AudioTimeline:
    """Keep only a few seconds of sample-indexed PCM and zero-fill missing samples."""

    def __init__(self):
        self.start = 0
        self.data = bytearray()
        self.captured: deque[tuple[int, int]] = deque()
        self.last_captured_samples = 0

    @property
    def end(self):
        return self.start + len(self.data) // 2

    def append(self, frame: AudioFrame):
        start = to_samples(frame.timestamp_ns)
        if not self.data or start - self.end >= BUFFER_SAMPLES:
            self.data.clear()
            self.start = start
            self.captured.clear()
        gap = start - self.end
        if gap > 0:
            self.data.extend(bytes(gap * 2))
        pcm = frame.pcm[max(0, -gap) * 2:]
        if pcm:
            first = self.end
            self.data.extend(pcm)
            if self.captured and self.captured[-1][1] == first:
                first, _ = self.captured.pop()
            self.captured.append((first, self.end))
        overflow = max(0, len(self.data) // 2 - BUFFER_SAMPLES)
        if overflow:
            del self.data[:overflow * 2]
            self.start += overflow
            while self.captured and self.captured[0][1] <= self.start:
                self.captured.popleft()

    def read(self, start: int, end: int) -> bytes:
        out = bytearray((end - start) * 2)
        first, last = max(start, self.start), min(end, self.end)
        self.last_captured_samples = sum(
            max(0, min(last, right) - max(first, left)) for left, right in self.captured
        )
        if first < last:
            out[(first - start) * 2:(last - start) * 2] = self.data[(first - self.start) * 2:(last - self.start) * 2]
        consumed = max(0, min(end, self.end) - self.start)
        if consumed:
            del self.data[:consumed * 2]
            self.start += consumed
            while self.captured and self.captured[0][1] <= self.start:
                self.captured.popleft()
        return bytes(out)


class Session:
    def __init__(self, socket, counts, synthesize):
        self.socket = socket
        self.counts = counts
        self.synthesize = synthesize
        self.stream_id = None
        self.session_id = uuid4().hex
        self.gateway_id = None
        self.media_ready = asyncio.Event()
        self.clock_offset_ns = None
        self.audio = AudioTimeline()
        self.images: deque[tuple[Frame, int]] = deque(maxlen=32)
        self.commands: asyncio.Queue[tuple[TextInput, int]] = asyncio.Queue(TEXT_QUEUE_SIZE)
        self.chunks: OrderedDict[int, Chunk] = OrderedDict()
        self.chunk_index = 0
        self.last_cache = None
        self.questions: dict[str, Question] = {}
        self.speech = b""
        self.speech_request = None
        self.speech_synthesis = None
        self.speech_available = asyncio.Event()
        self.speech_available.set()
        self.output_seq = self.output_samples = 0
        self.turn = ""
        self.turn_chunk = None
        self.turn_question = None
        self.turn_started_ns = None
        self.chunk_has_text = False

    async def emit(self, kind, payload, chunk=None):
        event = {
            "version": VERSION, "type": kind, "stream_id": self.stream_id,
            "session_id": self.session_id, "pipeline_id": "openglass", "payload": payload,
        }
        if self.gateway_id is not None or chunk is not None:
            payload = dict(payload)
            event["payload"] = payload
            if self.gateway_id is not None:
                payload["backend_session_id"] = self.gateway_id
            if chunk is not None:
                payload["chunk_id"] = chunk.index
                if chunk.frame_id is not None:
                    event["frame_id"] = chunk.frame_id
        await asyncio.wait_for(self.socket.send_json(event), SEND_TIMEOUT)

    async def metric(self, stage, name, value, unit, chunk=None, **fields):
        await self.emit("metric", dict(stage=stage, name=name, value=value, unit=unit, **fields), chunk)

    def response_chunk(self, event):
        response_id = event.get("response_id")
        if self.gateway_id is not None and isinstance(response_id, str):
            prefix = self.gateway_id + "_resp_"
            if response_id.startswith(prefix):
                suffix = response_id[len(prefix):]
                if suffix.isascii() and suffix.isdecimal() and len(suffix) < 12:
                    return self.chunks.get(int(suffix))
        return None

    def accept_stream(self, stream_id):
        if self.stream_id not in (None, stream_id):
            raise ValueError("Stream identity changed")
        self.stream_id = stream_id

    async def receive_media(self):
        last_audio_seq, last_audio_end = 0, -1
        last_image_id, last_image_ns = 0, -1
        async for message in self.socket:
            arrived_ns = monotonic_ns()
            try:
                if message.type == aiohttp.WSMsgType.TEXT:
                    command = TextInput.from_message(message.data)
                    self.accept_stream(command.stream_id)
                    try:
                        self.commands.put_nowait((command, arrived_ns))
                    except asyncio.QueueFull:
                        await self.emit("status", {"state": "input_rejected", "request_id": command.request_id,
                                                   "detail": "Text input queue is full"})
                    continue
                if message.type != aiohttp.WSMsgType.BINARY:
                    continue
                header, body = decode_packet(message.data)
                if header.get("kind") == "audio":
                    frame = AudioFrame.from_media(header, body)
                    start = to_samples(frame.timestamp_ns)
                    if frame.audio_seq <= last_audio_seq or start < last_audio_end:
                        raise ValueError("Audio packets are out of order")
                    self.accept_stream(frame.stream_id)
                    if last_audio_seq:
                        self.counts["audio_missing"] += frame.audio_seq - last_audio_seq - 1
                    last_audio_seq = frame.audio_seq
                    last_audio_end = start + len(body) // 2
                    self.audio.append(frame)
                    self.counts["audio_packets"] += 1
                    end_ns = frame.timestamp_ns + len(body) // 2 * NS // AUDIO_RATE
                else:
                    frame = Frame.from_media(header, body)
                    if frame.frame_id <= last_image_id or frame.timestamp_ns <= last_image_ns:
                        raise ValueError("Image frames are out of order")
                    self.accept_stream(frame.stream_id)
                    last_image_id, last_image_ns = frame.frame_id, frame.timestamp_ns
                    self.images.append((frame, arrived_ns))
                    self.counts["frames_received"] += 1
                    end_ns = frame.timestamp_ns
                if self.clock_offset_ns is None:
                    self.clock_offset_ns = monotonic_ns() - end_ns
                    self.media_ready.set()
            except (ValueError, RecursionError):
                self.counts["invalid"] += 1
            await asyncio.sleep(0)

    async def synthesize_text(self):
        while True:
            command, queued_ns = await self.commands.get()
            if self.synthesize is None or len(command.text) > 200:
                detail = "Enable --piper-model for text input" if self.synthesize is None else "Use at most 200 characters"
                await self.emit("status", {"state": "input_rejected", "request_id": command.request_id,
                                           "detail": detail})
                continue
            await self.speech_available.wait()
            started_ns = monotonic_ns()
            try:
                pcm = await asyncio.to_thread(self.synthesize, command.text)
                if not pcm or len(pcm) % 2:
                    raise ValueError("Text microphone did not return PCM16")
                self.speech = pcm
            except Exception:
                LOGGER.exception("OpenGlass text microphone failed")
                await self.emit("status", {"state": "input_rejected", "request_id": command.request_id,
                                           "detail": "Local speech synthesis failed"})
                continue
            self.speech_request = command.request_id
            self.speech_synthesis = (queued_ns, started_ns, monotonic_ns(), len(pcm) // 2)
            self.speech_available.clear()

    async def send_chunks(self, gateway):
        loop = asyncio.get_running_loop()
        # Read a little behind the capture clock to absorb packet arrival jitter.
        start = to_samples(max(0, monotonic_ns() - self.clock_offset_ns - NS // 5))
        deadline = loop.time()
        last_frame = 0
        while True:
            end = start + CHUNK_SAMPLES
            deadline += CHUNK_SAMPLES / AUDIO_RATE
            await asyncio.sleep(max(0, deadline - loop.time()))
            prepare_started_ns = monotonic_ns()
            pcm = self.audio.read(start, end)
            live_samples = self.audio.last_captured_samples
            synthesized_samples = 0
            request_id = self.speech_request
            synthesis = self.speech_synthesis if request_id is not None else None
            if self.speech:
                # Like the native text microphone, use synthesized PCM in place of live PCM.
                synthesized_samples = min(len(self.speech), len(pcm)) // 2
                live_samples = 0
                pcm = self.speech[:len(pcm)].ljust(len(pcm), b"\0")
                self.speech = self.speech[len(pcm):]
                self.speech_request = None
                self.speech_synthesis = None
                if not self.speech:
                    self.speech_available.set()
            audio = float32_pcm(pcm)
            payload = {"audio": base64.b64encode(audio).decode("ascii"), "max_slice_nums": 1}
            image, image_received_ns = next(
                ((frame, arrival) for frame, arrival in reversed(self.images)
                 if to_samples(frame.timestamp_ns) <= end),
                (None, None),
            )
            if image is not None and image.frame_id == last_frame:
                image = None
            if image is not None:
                payload["video_frames"] = [base64.b64encode(image.jpeg).decode("ascii")]
            frame_id = image.frame_id if image is not None else None
            image_bytes = len(image.jpeg) if image is not None else 0
            self.chunk_index += 1
            payload["trace"] = {
                "chunk_id": self.chunk_index, "bridge_session": self.session_id,
                "frame_id": frame_id, "audio_bytes": len(audio), "image_bytes": image_bytes,
                "audio_start_ns": start * NS // AUDIO_RATE, "audio_end_ns": end * NS // AUDIO_RATE,
            }
            if request_id is not None:
                payload["trace"]["request_id"] = request_id
            raw = json.dumps({"type": "input.append", "input": payload})
            sent_ns = monotonic_ns()
            chunk = Chunk(self.chunk_index, sent_ns, frame_id,
                          image_received_ns if image is not None else None, request_id)
            self.chunks[chunk.index] = chunk
            if len(self.chunks) > MAX_TRACKED_CHUNKS:
                self.chunks.popitem(last=False)
            if request_id is not None:
                self.questions = {key: q for key, q in self.questions.items()
                                  if sent_ns - q.sent_ns <= QUESTION_METRIC_AGE_NS}
                self.questions[request_id] = Question(request_id, chunk.index, sent_ns)
            await asyncio.wait_for(gateway.send_str(raw), SEND_TIMEOUT)
            send_ms = (monotonic_ns() - sent_ns) / 1e6
            self.counts["chunks_sent"] += 1
            padded_samples = CHUNK_SAMPLES - live_samples - synthesized_samples
            self.counts["live_audio_samples"] += live_samples
            self.counts["padded_audio_samples"] += padded_samples
            self.counts["synthesized_audio_samples"] += synthesized_samples
            self.counts["input_audio_bytes"] += len(audio)
            self.counts["input_jpeg_bytes"] += image_bytes
            if image is not None:
                last_frame = image.frame_id
                self.counts["images_sent"] += 1
                self.counts["last_frame_id"] = last_frame
            if request_id is not None:
                await self.emit("status", {"state": "input_applied", "request_id": request_id}, chunk)
                queued_ns, started_ns, finished_ns, samples = synthesis
                await self.metric("text", "queue_wait", (started_ns - queued_ns) / 1e6, "ms", chunk,
                                  request_id=request_id)
                await self.metric("text", "piper_synthesis", (finished_ns - started_ns) / 1e6, "ms",
                                  chunk, request_id=request_id)
                await self.metric("text", "synthesized_duration", samples * 1000 / AUDIO_RATE, "ms",
                                  chunk, request_id=request_id)
            for name, value, unit in (
                ("prepare_input", (sent_ns - prepare_started_ns) / 1e6, "ms"),
                ("gateway_send", send_ms, "ms"),
                ("input_payload", len(raw), "bytes"),
                ("input_audio", len(audio), "bytes"),
                ("input_jpeg", image_bytes, "bytes"),
                ("live_audio", live_samples, "samples"),
                ("silence_padding", padded_samples, "samples"),
                ("synthesized_audio", synthesized_samples, "samples"),
            ):
                await self.metric("uplink", name, value, unit, chunk)
            start = end

    async def measure_model_event(self, event, chunk, received_ns, text):
        kind = event.get("kind")
        done = event.get("type") == "response.done"
        response_id = event.get("response_id")
        if chunk is not None:
            chunk.has_text |= bool(text)
            if not chunk.seen:
                chunk.seen = True
                status = dict(state="chunk_processed", result=kind or "done", response_id=response_id)
                if chunk.frame_received_ns is not None:
                    status["frame_receive_to_result_ms"] = (received_ns - chunk.frame_received_ns) / 1e6
                self.counts["chunks_processed"] += 1
                await self.emit("status", status, chunk)
                await self.metric("gateway", "first_model_event", (received_ns - chunk.sent_ns) / 1e6,
                                  "ms", chunk, response_id=response_id)
                if "frame_receive_to_result_ms" in status:
                    await self.metric("gateway", "frame_receive_to_first_model_event", status["frame_receive_to_result_ms"],
                                      "ms", chunk, response_id=response_id)
            if chunk.complete or (kind != "listen" and not done):
                return
            chunk.complete = True
            self.counts["speaking_chunks" if chunk.has_text else "listening_chunks"] += 1
            await self.metric("model", "generated_text", int(chunk.has_text), "flag", chunk,
                              response_id=response_id)
        elif kind != "listen" and not done:
            return
        metrics = event.get("metrics")
        if isinstance(metrics, dict):
            kv = metrics.get("kv_cache_length")
            if chunk is not None and type(kv) is int and kv >= 0:
                previous = self.last_cache
                if previous is None or chunk.index > previous[0]:
                    self.last_cache = (chunk.index, kv)
                    if previous is not None and kv < previous[1]:
                        await self.metric("model", "kv_cache_decrease", previous[1] - kv, "tokens", chunk,
                                          response_id=response_id)
            for key, (name, unit) in NATIVE_METRICS.items():
                value = metrics.get(key)
                if type(value) in (int, float) and value >= 0 and isfinite(value):
                    await self.metric("model", name, value, unit, chunk, response_id=response_id)

    async def start_turn_metrics(self, chunk, received_ns):
        self.turn_started_ns = received_ns
        self.turn_chunk = chunk if chunk is not None and chunk.frame_id is not None else None
        if chunk is None:
            return
        questions = [q for q in self.questions.values()
                     if q.first_chunk <= chunk.index and received_ns - q.sent_ns <= QUESTION_METRIC_AGE_NS]
        question = self.questions.get(chunk.request_id)
        if question is None and len(questions) == 1:
            question = questions[0]
        if question is not None:
            self.turn_question = self.questions.pop(question.request_id)
            await self.emit("status", {"state": "first_text", "request_id": question.request_id}, chunk)
            await self.metric("text", "audio_sent_to_first_text", (received_ns - question.sent_ns) / 1e6,
                              "ms", chunk, request_id=question.request_id)

    async def receive_results(self, gateway):
        async for message in gateway:
            if message.type != aiohttp.WSMsgType.TEXT:
                continue
            received_ns = monotonic_ns()
            event = message.json()
            kind = event.get("kind")
            event_type = event.get("type")
            if event_type in ("error", "session.error"):
                raise RuntimeError(f"Gateway error: {event.get('error') or event.get('message')}")
            if event_type in ("response.output.delta", "response.output_audio.delta", "response.done"):
                is_audio = kind == "audio" or event_type == "response.output_audio.delta"
                text = event.get("text") or ""
                chunk = self.response_chunk(event)
                if kind in ("text", "listen") or (
                    event_type == "response.done" and (text.strip() or (chunk is not None and chunk.seen))
                ):
                    await self.measure_model_event(event, chunk, received_ns, text)
                if text.strip() and not is_audio and self.turn_started_ns is None:
                    await self.start_turn_metrics(chunk, received_ns)
                elif text.strip() and not is_audio and self.turn_chunk is None and chunk and chunk.frame_id:
                    self.turn_chunk = chunk
                if event_type == "response.done":
                    # The C++ Gateway can send one done per input chunk, repeating its text delta.
                    if not self.chunk_has_text:
                        self.turn += text
                    self.chunk_has_text = False
                elif text and (not is_audio or event_type == "response.output_audio.delta"):
                    self.turn += text
                    self.chunk_has_text = True
                if kind == "listen" or event.get("end_of_turn") or len(self.turn) > MAX_TURN_CHARS:
                    await self.finish_turn(received_ns, complete=kind == "listen" or bool(event.get("end_of_turn")))
                if is_audio and event.get("audio"):
                    audio = base64.b64decode(event["audio"], validate=True)
                    await self.send_audio(audio)
                    await self.metric("downlink", "generated_audio", len(audio), "bytes")
                    await self.metric("downlink", "generated_audio_duration", len(audio) * 1000 / (4 * OUTPUT_AUDIO_RATE),
                                      "ms")
                    native = event.get("metrics")
                    if isinstance(native, dict):
                        for key in ("cost_tts_prep_ms", "cost_tts_ms", "cost_token2wav_ms"):
                            value = native.get(key)
                            if type(value) in (int, float) and value >= 0 and isfinite(value):
                                await self.metric("downlink", NATIVE_METRICS[key][0], value, "ms")
            if event_type == "session.closed":
                break
        await self.finish_turn(monotonic_ns(), complete=False)

    async def finish_turn(self, received_ns, *, complete):
        text, self.turn = self.turn.strip(), ""
        chunk, question, started_ns = self.turn_chunk, self.turn_question, self.turn_started_ns
        self.turn_chunk = self.turn_question = self.turn_started_ns = None
        if text:
            payload = {"text": text}
            if question is not None:
                payload["request_id"] = question.request_id
            await self.emit("message", payload, chunk)
            self.counts["answers"] += 1
            if complete and started_ns is not None:
                await self.metric("turn", "first_text_to_answer", (received_ns - started_ns) / 1e6,
                                  "ms", chunk)
                if question is not None:
                    await self.emit("status", {"state": "answer_complete", "request_id": question.request_id}, chunk)
                    await self.metric("text", "audio_sent_to_answer", (received_ns - question.sent_ns) / 1e6,
                                      "ms", chunk, request_id=question.request_id)

    async def send_audio(self, data):
        if len(data) % 4:
            raise ValueError("Gateway returned unaligned float32 PCM")
        for start in range(0, len(data), OUTPUT_BLOCK):
            pcm = data[start:start + OUTPUT_BLOCK]
            self.output_seq += 1
            timestamp = self.output_samples * NS // OUTPUT_AUDIO_RATE
            packet = encode_audio(self.stream_id, self.output_seq, timestamp, pcm, output=True)
            await asyncio.wait_for(self.socket.send_bytes(packet), SEND_TIMEOUT)
            self.output_samples += len(pcm) // 4
            self.counts["output_audio_samples"] += len(pcm) // 4


async def init_gateway(gateway, prompt):
    async for message in gateway:
        if message.type != aiohttp.WSMsgType.TEXT:
            continue
        event = message.json()
        event_type = event.get("type")
        if event_type == "session.queue_done":
            await gateway.send_json({
                "type": "session.init",
                "payload": {
                    "system_prompt": prompt, "max_slice_nums": 1, "deferred_finalize": True,
                    "config": {"chunk_ms": 1000, "force_listen_count": 3, "generate_audio": True,
                               "max_new_speak_tokens_per_chunk": 5},
                },
            })
        elif event_type == "session.created":
            session_id = event.get("session_id")
            return session_id if isinstance(session_id, str) and session_id else None
        elif event_type in ("error", "session.error", "session.closed"):
            raise RuntimeError(f"Gateway rejected the session: {event.get('error') or event.get('reason')}")
    raise ConnectionError("Gateway closed during initialization")


def create_app(gateway_url, *, prompt=DEFAULT_PROMPT, gateway_ssl=True, synthesize=None):
    counts = dict(frames_received=0, audio_packets=0, audio_missing=0, invalid=0, chunks_sent=0,
                  images_sent=0, last_frame_id=None, answers=0, output_audio_samples=0, errors=0,
                  chunks_processed=0, listening_chunks=0, speaking_chunks=0,
                  live_audio_samples=0, padded_audio_samples=0, synthesized_audio_samples=0,
                  input_audio_bytes=0, input_jpeg_bytes=0)
    active = None
    busy = asyncio.Lock()
    app = web.Application()

    async def health(_request):
        return web.json_response({"connected": active is not None, **counts})

    async def ingest(request):
        nonlocal active
        if busy.locked():
            raise web.HTTPServiceUnavailable(text="OpenGlass already has an active stream")
        async with busy:
            socket = web.WebSocketResponse(heartbeat=20, compress=False, max_msg_size=MAX_MEDIA_MESSAGE)
            await socket.prepare(request)
            active = socket
            session = Session(socket, counts, synthesize)

            async def drive_gateway():
                await session.media_ready.wait()
                try:
                    started_ns = monotonic_ns()
                    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(sock_connect=10)) as client:
                        async with client.ws_connect(gateway_url, ssl=gateway_ssl, heartbeat=30,
                                                     max_msg_size=8 * 1024 * 1024) as gateway:
                            session.gateway_id = await asyncio.wait_for(init_gateway(gateway, prompt), 120)
                            ready_ns = monotonic_ns()
                            await session.emit("status", {"state": "ready"})
                            await session.metric("gateway", "session_init", (ready_ns - started_ns) / 1e6, "ms")
                            try:
                                await run_pair(
                                    session.receive_results(gateway),
                                    run_pair(session.send_chunks(gateway), session.synthesize_text()),
                                )
                            finally:
                                with suppress(aiohttp.ClientError, asyncio.TimeoutError, OSError, RuntimeError):
                                    await asyncio.wait_for(
                                        gateway.send_json({"type": "session.close", "reason": "collector_disconnect"}),
                                        SEND_TIMEOUT,
                                    )
                except (aiohttp.ClientError, asyncio.TimeoutError, OSError, ValueError, RuntimeError) as error:
                    counts["errors"] += 1
                    LOGGER.warning("OpenGlass session ended: %s", error)
                    with suppress(ConnectionError, asyncio.TimeoutError, RuntimeError):
                        await session.emit("status", {"state": "gateway_error", "detail": str(error)[:512]})

            try:
                await run_pair(session.receive_media(), drive_gateway())
            finally:
                active = None
                await close_socket(socket, SEND_TIMEOUT, drain=False)
            return socket

    async def shutdown(_app):
        if active is not None:
            await close_socket(active, SEND_TIMEOUT, code=1001, drain=False)

    app.router.add_get("/health", health)
    app.router.add_get("/ingest", ingest)
    app.on_shutdown.append(shutdown)
    return app


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--gateway", default="wss://localhost:8006/v1/realtime?mode=video")
    parser.add_argument("--gateway-ca", type=Path, help="Certificate for the local self-signed Gateway")
    parser.add_argument("--prompt", default=DEFAULT_PROMPT)
    parser.add_argument("--piper-model", type=Path, help="Enable text input using the native OpenGlass text microphone")
    parser.add_argument("--openglass-runtime", type=Path, help="Directory containing text_microphone.py for Piper")
    parser.add_argument("--bind", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8141)
    args = parser.parse_args()
    gateway = URL(args.gateway)
    if gateway.scheme not in ("ws", "wss") or not gateway.host or not 1 <= args.port <= 65535:
        parser.error("Invalid Gateway WebSocket URL or listener port")
    gateway_ssl = ssl.create_default_context(cafile=str(args.gateway_ca.expanduser())) if args.gateway_ca else True
    synthesize = None
    if args.piper_model:
        if args.openglass_runtime is not None:
            runtime = args.openglass_runtime.expanduser().resolve()
            if not (runtime / "text_microphone.py").is_file():
                parser.error("--openglass-runtime must contain text_microphone.py")
            sys.path.insert(0, str(runtime))
        try:
            from text_microphone import PiperSynthesizer
        except ImportError as error:
            parser.error(f"--piper-model requires text_microphone.py via --openglass-runtime or PYTHONPATH "
                         f"and its Piper dependencies ({error})")
        piper = PiperSynthesizer(args.piper_model.expanduser())
        lock = Lock()

        def synthesize(text):
            with lock:
                return piper(text).astype("<i2", copy=False).tobytes()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    web.run_app(create_app(gateway, prompt=args.prompt, gateway_ssl=gateway_ssl, synthesize=synthesize),
                host=args.bind, port=args.port, access_log=None)


if __name__ == "__main__":
    main()
