"""Replay evaluation cases over the collector protocol and score saved results offline."""

import argparse
import asyncio
from contextlib import AsyncExitStack, aclosing, suppress
from itertools import islice
import json
import math
from pathlib import Path
from time import monotonic_ns
from urllib.parse import urlsplit
from uuid import uuid4

import aiohttp

from .evaluation_data import EvaluationCase, load_cases
from .evaluation_view import EvaluationView
from .events import MAX_EVENT_BYTES, ReturnEvents
from .protocol import AudioFrame, TextInput, decode_packet, encode_audio, encode_frame, encode_stream_end
from .replay import NS, replay_samples


DATASETS = ("ovo-bench", "holoassist", "proassist")
PIPELINES = ("dispider", "proassist", "openglass")


async def run_case(
    client: aiohttp.ClientSession, case: EvaluationCase, publish_url: str, pipeline: str, *,
    settle_s: float, audio_dir: Path | None = None, viewer: EvaluationView | None = None,
) -> dict:
    stream_id = uuid4().hex
    media_origin = round(case.start_s * NS)
    frame_times: list[int] = []
    capture_times: list[int] = []
    upload_times: list[int] = []
    commands: list[dict] = []
    recorded: list[str] = []
    audio = bytearray() if audio_dir is not None else None
    sent_audio = received_audio = 0
    error = None
    status = "completed"
    sent_end = False

    def frame_time(values, stream, frame):
        return values[frame - 1] if stream == stream_id and 0 < frame <= len(values) else None

    events = ReturnEvents(lambda stream, frame: frame_time(capture_times, stream, frame),
                          upload_time=lambda stream, frame: frame_time(upload_times, stream, frame),
                          on_event=viewer.publish if viewer is not None else None)
    if viewer is not None:
        viewer.start_case(case.id, events)

    async def receive(socket):
        nonlocal received_audio
        async for message in socket:
            if message.type == aiohttp.WSMsgType.TEXT:
                events.submit(message.data, monotonic_ns())
            elif message.type == aiohttp.WSMsgType.BINARY:
                returned = AudioFrame.from_media(*decode_packet(message.data), output=True)
                if returned.stream_id == stream_id:
                    received_audio += 1
                    if audio is not None:
                        audio.extend(returned.pcm)

    async def record(queue):
        while True:
            recorded.append(await queue.get())

    async def send_prompt(socket, time_s, prompt):
        request_id = str(len(commands) + 1)
        command = TextInput(stream_id, request_id, prompt).encode()
        TextInput.from_message(command)
        sent_ns = monotonic_ns()
        events.track_request(stream_id, request_id, sent_ns)
        await socket.send_str(command)
        commands.append({"request_id": request_id, "media_time_s": time_s, "sent_mono_ns": sent_ns})

    before_connect_ns = monotonic_ns()
    playback_started_ns = playback_finished_ns = None
    with events.subscribe() as queue:
        recorder = asyncio.create_task(record(queue))
        try:
            async with events.running():
                async with client.ws_connect(publish_url, heartbeat=20, compress=0, max_msg_size=max(
                    MAX_EVENT_BYTES, 112 * 1024,
                )) as socket:
                    receiver = asyncio.create_task(receive(socket))
                    try:
                        if case.prompt:
                            await send_prompt(socket, case.start_s, case.prompt)
                        later = iter(sorted(case.prompts))
                        pending = next(later, None)
                        playback_started_ns = monotonic_ns()
                        samples = replay_samples(case.media, include_audio=pipeline == "openglass",
                                                 max_frame_bytes=4 * 1024 * 1024,
                                                 start_s=case.start_s, stop_s=case.stop_s)
                        async with aclosing(samples):
                            async for sample in samples:
                                media_time = (media_origin + sample.send_at_ns) / NS
                                while pending is not None and pending[0] <= media_time:
                                    await send_prompt(socket, *pending)
                                    pending = next(later, None)
                                if sample.kind == "image":
                                    capture_times.append(monotonic_ns())
                                    frame_times.append(media_origin + sample.timestamp_ns)
                                    packet = encode_frame(stream_id, len(frame_times), sample.timestamp_ns, None, sample.body)
                                    upload_times.append(monotonic_ns())
                                else:
                                    sent_audio += 1
                                    packet = encode_audio(stream_id, sent_audio, sample.timestamp_ns, sample.body)
                                await socket.send_bytes(packet)
                        playback_finished_ns = monotonic_ns()
                        if not frame_times:
                            raise ValueError("Replay produced no video frames")
                        if pipeline == "dispider":
                            await socket.send_str(encode_stream_end(stream_id))
                            sent_end = True
                        with suppress(asyncio.TimeoutError):
                            await asyncio.wait_for(asyncio.shield(receiver), settle_s)
                    finally:
                        receiver.cancel()
                        await asyncio.gather(receiver, return_exceptions=True)
        except (aiohttp.ClientError, OSError, ValueError, asyncio.TimeoutError) as exc:
            status, error = "failed", str(exc) or type(exc).__name__
        finally:
            recorder.cancel()
            await asyncio.gather(recorder, return_exceptions=True)
            while not queue.empty():
                recorded.append(queue.get_nowait())

    finished_ns = monotonic_ns()
    returned = [json.loads(line) for line in recorded]
    states = {item["payload"]["state"] for item in returned if item["type"] == "status"}
    if status == "completed":
        if states & {"input_rejected", "inference_error", "gateway_error"}:
            status, error = "failed", "Adapter reported a failure"
        elif sent_end and "stream_finished" not in states:
            status, error = "incomplete", "Dispider did not acknowledge end of stream"
    if viewer is not None:
        viewer.state = status
    audio_path = None
    if audio and audio_dir is not None:
        audio_dir.mkdir(parents=True, exist_ok=True)
        path = audio_dir / f"{stream_id}.f32le"
        path.write_bytes(audio)
        audio_path = str(path)

    return {
        "dataset": case.dataset, "id": case.id, "clip_id": case.clip_id, "pipeline": pipeline,
        "stream_id": stream_id, "media": str(case.media), "start_s": case.start_s, "stop_s": case.stop_s,
        "prompt": case.prompt, "prompts": case.prompts, "targets": case.targets, "commands": commands,
        "status": status, "error": error, "frame_times_ns": frame_times, "events": returned,
        "audio_file": audio_path, "stats": {
            "frames_sent": len(frame_times), "audio_sent": sent_audio, "audio_received": received_audio,
            "events_dropped": events.ingest_dropped + events.subscriber_dropped, "invalid_events": events.invalid,
            "connect_and_prepare_ms": (playback_started_ns - before_connect_ns) / 1e6 if playback_started_ns else None,
            "replay_ms": (playback_finished_ns - playback_started_ns) / 1e6 if playback_finished_ns else None,
            "total_ms": (finished_ns - before_connect_ns) / 1e6,
        },
    }


def selected_cases(args):
    cases = load_cases(args.dataset, args.manifest)
    if args.case_id:
        cases = (case for case in cases if case.id == args.case_id)
    return islice(cases, args.limit) if args.limit is not None else cases


async def run(args):
    args.output.parent.mkdir(parents=True, exist_ok=True)
    timeout = aiohttp.ClientTimeout(total=None, connect=10)
    async with AsyncExitStack() as stack:
        viewer = None
        if args.view_port is not None:
            viewer = EvaluationView()
            view_url = await stack.enter_async_context(viewer.running(args.view_port))
            print(f"Live evaluation view: {view_url}", flush=True)
        client = await stack.enter_async_context(aiohttp.ClientSession(timeout=timeout))
        with args.output.open("w", encoding="utf-8") as output:
            for case in selected_cases(args):
                result = await run_case(client, case, args.publish_url, args.pipeline,
                                        settle_s=args.settle_seconds, audio_dir=args.audio_dir, viewer=viewer)
                output.write(json.dumps(result, ensure_ascii=False) + "\n")
                output.flush()
                print(f"{case.id} {result['status']}", flush=True)
            if output.tell() == 0:
                raise ValueError("No evaluation cases matched")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_subparsers(dest="mode", required=True)
    listing = modes.add_parser("list", help="List available evaluation case IDs")
    runner = modes.add_parser("run", help="Replay cases and save raw events and references")
    scorer = modes.add_parser("score", help="Compute scores and timings from a saved JSONL file")
    for mode in (listing, runner):
        mode.add_argument("--dataset", required=True, choices=DATASETS)
        mode.add_argument("--manifest", required=True, type=Path)
        mode.add_argument("--case-id")
        mode.add_argument("--limit", type=int)
    runner.add_argument("--publish-url", required=True)
    runner.add_argument("--pipeline", required=True, choices=PIPELINES)
    runner.add_argument("--output", required=True, type=Path)
    runner.add_argument("--audio-dir", type=Path, help="Save returned 24 kHz mono float32 PCM here")
    runner.add_argument("--settle-seconds", type=float, default=5.0, help="Time to wait for final replies")
    runner.add_argument("--view-port", type=int, help="Serve a read-only live view on localhost (0 picks a port)")
    scorer.add_argument("records", type=Path)
    scorer.add_argument("--output", type=Path)
    args = parser.parse_args()
    try:
        if args.mode == "score":
            from .evaluation_score import score_records

            with args.records.expanduser().open(encoding="utf-8") as records:
                report = json.dumps(score_records(json.loads(line) for line in records), indent=2, ensure_ascii=False)
            if args.output is None:
                print(report)
            else:
                args.output.expanduser().write_text(report + "\n", encoding="utf-8")
            return
        if args.limit is not None and args.limit < 1:
            raise ValueError("--limit must be positive")
        args.manifest = args.manifest.expanduser()
        if args.mode == "list":
            for case in selected_cases(args):
                print(f"{case.id}\t{case.clip_id}\t{len(case.targets)}")
        else:
            parsed = urlsplit(args.publish_url)
            if parsed.scheme not in ("ws", "wss") or not parsed.hostname:
                raise ValueError("--publish-url must be a WebSocket URL")
            if not math.isfinite(args.settle_seconds) or args.settle_seconds < 0:
                raise ValueError("--settle-seconds must be finite and nonnegative")
            if args.view_port is not None and not 0 <= args.view_port <= 65535:
                raise ValueError("--view-port must be between 0 and 65535")
            args.output = args.output.expanduser()
            if args.audio_dir is not None:
                args.audio_dir = args.audio_dir.expanduser()
            asyncio.run(run(args))
    except (OSError, ValueError) as exc:
        parser.error(str(exc))


if __name__ == "__main__":
    main()
