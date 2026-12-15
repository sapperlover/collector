"""Answer questions from a bounded window of the video stream."""

import argparse
import asyncio
from collections import Counter, deque
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from dataclasses import dataclass
from io import BytesIO
import logging
import math
from pathlib import Path
import sys
from time import monotonic_ns
from typing import TYPE_CHECKING
from uuid import uuid4

from aiohttp import WSMsgType, web

from .collector import SOCKET_ERRORS, close_socket, positive_float
from .model_adapter import Frame, InvalidImage, MAX_IMAGE_PIXELS, MAX_MEDIA_MESSAGE, SEND_TIMEOUT
from .protocol import VERSION, TextInput, decode_input, decode_packet, stream_identity
from .replay import NS, frame_interval_ns

if TYPE_CHECKING:
    from PIL.Image import Image


LOGGER = logging.getLogger(__name__)
PIPELINE_ID = "window"
WINDOW_MODE = "recent-window"
PENDING_QUERIES = 4
COUNTERS = ("frames_received", "frames_sampled", "frames_invalid", "frames_dropped", "windows", "answers", "errors")
Answer = Callable[[Sequence["Image"], str], str]


@dataclass(frozen=True)
class Query:
    request: TextInput
    frames: tuple[Frame, ...]
    received_ns: int


def answer_window(answer: Answer, query: Query) -> str:
    return answer_frames(answer, query.frames, query.request.text)


def frame_image(frame: Frame):
    from PIL import Image

    try:
        with Image.open(BytesIO(frame.jpeg), formats=("JPEG",)) as image:
            if image.width * image.height > MAX_IMAGE_PIXELS:
                raise InvalidImage("JPEG exceeds the pixel limit")
            return image.convert("RGB")
    except (OSError, Image.DecompressionBombError) as error:
        raise InvalidImage("Invalid JPEG in the sampled window") from error


def answer_frames(answer: Answer, frames: Sequence[Frame], prompt: str) -> str:
    with ExitStack() as stack:
        images = [stack.enter_context(frame_image(frame)) for frame in frames]
        return answer(images, prompt).strip()


def create_app(answer: Answer, *, window_frames: int = 4, fps: float = 1.0,
               settings: dict | None = None) -> web.Application:
    def configuration(size, rate):
        if not 0 <= size <= sys.maxsize:
            raise ValueError("window_frames must be a nonnegative frame count")
        if not math.isfinite(rate) or rate <= 0:
            raise ValueError("fps must be finite and positive")
        return {"mode": WINDOW_MODE, "settings": {**(settings or {}), "window_frames": size, "fps": rate}}

    configuration(window_frames, fps)
    executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix=PIPELINE_ID)
    active: web.WebSocketResponse | None = None
    busy = asyncio.Lock()
    totals = Counter(dict.fromkeys(COUNTERS, 0))

    def stream_config(request):
        try:
            return configuration(int(request.query.get("window_frames", window_frames)),
                                 float(request.query.get("fps", fps)))
        except ValueError as error:
            raise web.HTTPBadRequest(text=str(error)) from error

    async def health(request):
        config = stream_config(request)
        return web.json_response({"ready": True, "connected": active is not None, **config, **totals})

    async def ingest(request):
        nonlocal active
        config = stream_config(request)
        interval_ns = frame_interval_ns(config["settings"]["fps"])
        if busy.locked():
            raise web.HTTPServiceUnavailable(text="Window adapter already has an active stream")
        async with busy:
            socket = web.WebSocketResponse(heartbeat=20, compress=False, timeout=SEND_TIMEOUT,
                                           max_msg_size=MAX_MEDIA_MESSAGE)
            await socket.prepare(request)
            active = socket
            loop = asyncio.get_running_loop()
            counts = Counter(dict.fromkeys(COUNTERS, 0))
            frames: deque[Frame] = deque(maxlen=config["settings"]["window_frames"])
            text_only = frames.maxlen == 0
            pending: asyncio.Queue[Query | None] = asyncio.Queue(PENDING_QUERIES + 1)
            max_queue_depth = 0
            session_id = uuid4().hex
            stream_id = None
            first_received_ns = monotonic_ns()
            last_id, last_ns = 0, -1

            def count(key):
                counts[key] += 1
                totals[key] += 1

            async def emit(event_type, payload, query=None):
                event = dict(version=VERSION, type=event_type, stream_id=stream_id,
                             pipeline_id=PIPELINE_ID, session_id=session_id, payload=payload)
                if query is not None:
                    if query.frames:
                        event.update(frame_start_id=query.frames[0].frame_id, frame_end_id=query.frames[-1].frame_id)
                    event["payload"] = {**payload, "request_id": query.request.request_id}
                await asyncio.wait_for(socket.send_json(event), timeout=SEND_TIMEOUT)

            async def bind(incoming):
                nonlocal stream_id
                if stream_id is None:
                    stream_id = incoming
                    await emit("status", {"state": "ready", **config})
                elif incoming != stream_id:
                    raise ValueError("Stream identity changed")

            async def infer():
                try:
                    while (query := await pending.get()) is not None:
                        started_ns = monotonic_ns()
                        await emit("status", {"state": "input_applied"}, query)
                        inference_started_ns = monotonic_ns()
                        try:
                            text = await loop.run_in_executor(executor, answer_window, answer, query)
                        except InvalidImage as error:
                            count("errors")
                            await emit("status", {"state": "input_rejected", "detail": str(error)}, query)
                            continue
                        except Exception:
                            count("errors")
                            LOGGER.exception("Window inference failed")
                            await emit("status", {"state": "inference_error", "detail": "See adapter log"}, query)
                            continue
                        elapsed_ms = (monotonic_ns() - inference_started_ns) / 1e6
                        count("windows")
                        timing = {"timestamp_s": query.frames[-1].timestamp_ns / NS} if query.frames else {}
                        await emit("status", {"state": "window_processed", **timing,
                                              "frame_count": len(query.frames),
                                              "queue_wait_ms": (started_ns - query.received_ns) / 1e6}, query)
                        await emit("metric", {"stage": "model", "name": "window_inference",
                                              "unit": "ms", "value": elapsed_ms}, query)
                        if text:
                            count("answers")
                            await emit("message", {"text": text, **timing}, query)
                except SOCKET_ERRORS:
                    await close_socket(socket, SEND_TIMEOUT, drain=False)

            worker = asyncio.create_task(infer())
            try:
                async for message in socket:
                    try:
                        if message.type == WSMsgType.BINARY:
                            header, body = decode_packet(message.data)
                            if header.get("kind") == "audio":
                                continue
                            frame = Frame.from_media(header, body)
                            if text_only:
                                raise ValueError("Text-only stream does not accept images")
                            if frame.frame_id <= last_id or frame.timestamp_ns <= last_ns:
                                raise ValueError("Frame order changed")
                            await bind(frame.stream_id)
                            last_id, last_ns = frame.frame_id, frame.timestamp_ns
                            count("frames_received")
                            if not frames or last_ns // interval_ns > frames[-1].timestamp_ns // interval_ns:
                                frames.append(frame)
                                count("frames_sampled")
                        elif message.type == WSMsgType.TEXT:
                            received_ns = monotonic_ns()
                            control = decode_input(message.data)
                            if control.get("type") == "input.end":
                                if (not text_only and not frames) or stream_identity(control) != stream_id:
                                    raise ValueError("Invalid end-of-stream marker")
                                pending.put_nowait(None)
                                await worker
                                await emit("status", {"state": "stream_finished", "scope": "stream",
                                                      "max_queue_depth": max_queue_depth,
                                                      "adapter_stream_ms": (monotonic_ns() - first_received_ns) / 1e6,
                                                      **counts})
                                break
                            question = TextInput.from_event(control)
                            await bind(question.stream_id)
                            needs_frame = not text_only and not frames
                            if needs_frame or pending.qsize() >= PENDING_QUERIES:
                                detail = "No video frame received yet" if needs_frame else "Question queue is full"
                                await emit("status", {"state": "input_rejected", "request_id": question.request_id,
                                                      "detail": detail})
                                continue
                            # Capture the window before reading any more frames from the socket.
                            pending.put_nowait(Query(question, tuple(frames), received_ns))
                            max_queue_depth = max(max_queue_depth, pending.qsize())
                    except (ValueError, RecursionError):
                        if message.type == WSMsgType.BINARY:
                            count("frames_invalid")
                        else:
                            await socket.close(code=1008, message=b"Invalid input message", drain=False)
                            break
            except SOCKET_ERRORS:
                pass
            finally:
                worker.cancel()
                await asyncio.gather(worker, return_exceptions=True)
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


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mode", choices=("window", "proactive"), default="window")
    parser.add_argument("--model", required=True, type=Path, help="Local Qwen multimodal checkpoint directory")
    parser.add_argument("--window-frames", type=int, default=4,
                        help="Recent frames per window, or input queue depth in proactive KV mode")
    parser.add_argument("--fps", type=positive_float,
                        help="Sample one frame per source-time interval (window: 1 fps, proactive: 2 fps)")
    parser.add_argument("--max-new-tokens", type=int, default=128)
    parser.add_argument("--check-seconds", type=positive_float, default=1.0,
                        help="Fallback interval between proactive checks")
    parser.add_argument("--min-check-seconds", type=positive_float, default=0.5,
                        help="Hard minimum between proactive checks, except after new user input")
    parser.add_argument("--max-check-seconds", type=positive_float, default=4.0,
                        help="Longest interval the planner may wait before its next check")
    parser.add_argument("--history-turns", type=int, default=12, help="Recent dialogue turns retained in proactive mode")
    parser.add_argument("--min-assist-gap", type=float, default=2.0,
                        help="Minimum source-time gap between unsolicited replies")
    parser.add_argument("--decision-mode", choices=("probe", "json"), default=None,
                        help="Proactive decision path; defaults to probe for KV context and json for windows")
    parser.add_argument("--speak-threshold", type=float, default=0.5,
                        help="Probe probability required to generate a proactive reply")
    parser.add_argument("--rearm-threshold", type=float, default=1.0,
                        help="Probe probability at or below which unsolicited assistance re-arms (1.0 disables lock)")
    parser.add_argument("--dedup-jaccard", type=float, default=0.6,
                        help="Suppress unsolicited replies whose word-token Jaccard similarity reaches this threshold")
    parser.add_argument("--clip-frames", type=int, default=None,
                        help="Frames per proactive KV clip; defaults to 2 for proactive KV and 1 otherwise")
    parser.add_argument("--window-input", choices=("image", "video"), default="image",
                        help="Input format for the recent-window Qwen model")
    parser.add_argument("--proactive-context", choices=("kv", "window"), default="kv",
                        help="Use incremental Qwen3-VL KV prefill or recent-frame prompting in proactive mode")
    parser.add_argument("--kv-cache-tokens", type=int, default=4096,
                        help="Persistent visual-prefix token budget in proactive KV mode")
    parser.add_argument("--device", default="cuda:0")
    parser.add_argument("--bind", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=18144)
    args = parser.parse_args()
    if not 1 <= args.window_frames <= sys.maxsize or args.max_new_tokens < 1:
        parser.error("--window-frames and --max-new-tokens must be positive")
    if not 1 <= args.port <= 65535:
        parser.error("--port must be between 1 and 65535")
    if args.mode == "proactive":
        if not (0.0 <= args.speak_threshold <= 1.0 and 0.0 <= args.rearm_threshold <= 1.0):
            parser.error("--speak-threshold and --rearm-threshold must be between 0 and 1")
        if not 0.0 <= args.dedup_jaccard <= 1.0:
            parser.error("--dedup-jaccard must be between 0 and 1")
        clip_frames = args.clip_frames
        if clip_frames is None:
            clip_frames = 2 if args.proactive_context == "kv" else 1
        if clip_frames < 1:
            parser.error("--clip-frames must be a positive frame count")
        decision_mode = args.decision_mode
        if decision_mode == "probe" and args.proactive_context == "window":
            parser.error("--decision-mode probe requires --proactive-context kv")
        if decision_mode is None:
            decision_mode = "probe" if args.proactive_context == "kv" else "json"
        if (
            not 0.5 <= args.check_seconds <= args.max_check_seconds
            or not 0.5 <= args.min_check_seconds <= args.max_check_seconds or args.history_turns < 1
            or not math.isfinite(args.min_assist_gap) or args.min_assist_gap < 0
        ):
            parser.error("Proactive check intervals must be at least 0.5 s, and the maximum must cover "
                         "the minimum and fallback. Use positive --history-turns and nonnegative --min-assist-gap")
        if args.proactive_context == "kv" and args.kv_cache_tokens < 1:
            parser.error("--kv-cache-tokens must be positive")
    else:
        clip_frames, decision_mode = 1, "json"
    model_path = args.model.expanduser().resolve()
    answer = kv_cache = None
    try:
        if args.mode == "proactive" and args.proactive_context == "kv":
            from .qwen_kv import load_kv_model
            from .qwen_proactive import PLANNER_PROMPT, PROACTIVE_SYSTEM_PROMPT

            system_prompt = PROACTIVE_SYSTEM_PROMPT if decision_mode == "probe" else PLANNER_PROMPT
            kv_cache = load_kv_model(
                model_path, device=args.device, system_prompt=system_prompt,
                token_budget=args.kv_cache_tokens, max_new_tokens=args.max_new_tokens,
            )
        else:
            from .qwen_window import load_model

            answer = load_model(model_path, device=args.device, max_new_tokens=args.max_new_tokens,
                                input_format=args.window_input)
    except (ImportError, OSError, ValueError, RuntimeError) as error:
        parser.exit(1, f"Could not load {model_path}: {error}\n")
    settings = {"model": str(model_path), "device": args.device, "max_new_tokens": args.max_new_tokens}
    if kv_cache is None and args.window_input != "image":
        settings["window_input"] = args.window_input
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    if args.mode == "proactive":
        from .qwen_proactive import create_app as create_proactive_app

        settings.update(decision_mode=decision_mode, speak_threshold=args.speak_threshold,
                        rearm_threshold=args.rearm_threshold, clip_frames=clip_frames,
                        dedup_jaccard=args.dedup_jaccard)
        app = create_proactive_app(
            answer, window_frames=args.window_frames, fps=args.fps or 2.0, check_seconds=args.check_seconds,
            min_check_seconds=args.min_check_seconds, max_check_seconds=args.max_check_seconds,
            history_turns=args.history_turns, min_assist_gap=args.min_assist_gap, kv_cache=kv_cache,
            decision_mode=decision_mode, speak_threshold=args.speak_threshold,
            rearm_threshold=args.rearm_threshold, clip_frames=clip_frames,
            dedup_jaccard=args.dedup_jaccard, settings=settings,
        )
    else:
        app = create_app(answer, window_frames=args.window_frames, fps=args.fps or 1.0, settings=settings)
    web.run_app(app, host=args.bind, port=args.port, access_log=None)


if __name__ == "__main__":
    main()
