"""Replay evaluation cases over the collector protocol and score saved results offline."""

import argparse
import asyncio
from contextlib import AsyncExitStack, aclosing, asynccontextmanager, suppress
import fcntl
from itertools import count, islice
import json
import math
from pathlib import Path
from time import monotonic_ns
from urllib.parse import parse_qsl, urlencode, urlsplit
from uuid import uuid4

import aiohttp

from .egostream_adapter import MODE as EGOSTREAM_MODE, PIPELINE_ID as EGOSTREAM_PIPELINE_ID
from .evaluation_data import DATASETS, EvaluationCase, PROASSIST_FPS, group_ovo_by_video, load_cases
from .evaluation_view import EvaluationView
from .events import MAX_EVENT_BYTES, ReturnEvents
from .frame_selection import add_selection_arguments, selection_options, selected_frames
from .protocol import AudioFrame, TextInput, decode_packet, encode_audio, encode_frame, encode_stream_end
from .proassist_source import SOURCE_SIDE, SOURCE_TIMELINE, source_videos, use_source_videos
from .qwen_proactive import MODE as PROACTIVE_MODE, PIPELINE_ID as PROACTIVE_PIPELINE_ID
from .replay import NS, add_video_arguments, checkpoint_samples, replay_samples, uniform_samples, video_options
from .window_adapter import PIPELINE_ID as WINDOW_PIPELINE_ID, WINDOW_MODE


PIPELINES = ("dispider", "proassist", "openglass", WINDOW_PIPELINE_ID, PROACTIVE_PIPELINE_ID, EGOSTREAM_PIPELINE_ID)
STREAM_MODE = "stream"
CHECKPOINT_MODE = "checkpoint"
LAST_FRAME_MODE = "last-frame"
UNIFORM_MODE = "uniform"
REPLAY_MODES = ("realtime", STREAM_MODE, CHECKPOINT_MODE, LAST_FRAME_MODE, UNIFORM_MODE)


def case_metadata(case: EvaluationCase) -> dict:
    metadata = {
        "dataset": case.dataset, "id": case.id, "clip_id": case.clip_id,
        "media": str(case.media), "start_s": case.start_s, "stop_s": case.stop_s,
        "prompt": case.prompt, "prompts": case.prompts, "targets": case.targets,
    }
    if case.dataset == "proassist":
        metadata.update(subset=case.subset, split=case.split)
        if case.media_timeline:
            metadata["media_timeline"] = case.media_timeline
    return metadata


def adapter_ready(events):
    return next((event["payload"] for event in events
                 if event["type"] == "status" and event["payload"]["state"] == "ready"), {})


@asynccontextmanager
async def connect_adapter(client, publish_url):
    async with AsyncExitStack() as stack:
        for attempt in range(2):
            try:
                socket = await stack.enter_async_context(client.ws_connect(
                    publish_url, heartbeat=20, compress=0, max_msg_size=max(MAX_EVENT_BYTES, 112 * 1024),
                ))
            except aiohttp.WSServerHandshakeError as exc:
                if attempt or exc.status != 503:
                    raise
                # The previous stream can still be releasing its model after the close handshake.
                await asyncio.sleep(.2)
            else:
                yield socket
                return


async def run_case(
    client: aiohttp.ClientSession, case: EvaluationCase, publish_url: str, pipeline: str, *,
    settle_s: float, audio_dir: Path | None = None, viewer: EvaluationView | None = None,
    replay_options: dict | None = None, checkpoint_window: tuple[int, float] | None = None,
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
    image_payload_bytes = media_packet_bytes = 0
    error = None
    status = "completed"
    sent_end = False
    replay_settings = dict(replay_options or {})
    selection = {}
    if checkpoint_window is not None:
        replay_settings.setdefault("replay_mode", CHECKPOINT_MODE)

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
                async with connect_adapter(client, publish_url) as socket:
                    receiver = asyncio.create_task(receive(socket))
                    try:
                        window = pipeline == WINDOW_PIPELINE_ID
                        egostream = pipeline == EGOSTREAM_PIPELINE_ID
                        post_frame_query = window or egostream
                        unpaced_stream = replay_settings.get("replay_mode") == STREAM_MODE
                        if case.prompt and not post_frame_query:
                            await send_prompt(socket, case.start_s, case.prompt)
                        options = replay_settings.copy()
                        options.pop("replay_mode", None)
                        options.pop("group_by_video", None)
                        use_knowledge = bool(options.pop("proassist_knowledge", False))
                        playback_started_ns = monotonic_ns()
                        if checkpoint_window is not None:
                            window_frames, window_fps = checkpoint_window
                            if "frame_selector" in options:
                                samples = selection_samples(case, selection, options)
                            elif replay_settings["replay_mode"] == UNIFORM_MODE:
                                samples = uniform_samples(
                                    case.media, max_frame_bytes=4 * 1024 * 1024,
                                    start_s=case.start_s, stop_s=case.stop_s, **options,
                                )
                            else:
                                if replay_settings["replay_mode"] == LAST_FRAME_MODE:
                                    window_fps = None
                                samples = checkpoint_samples(
                                    case.media, max_frame_bytes=4 * 1024 * 1024, start_s=case.start_s,
                                    stop_s=case.stop_s, window_frames=window_frames, window_fps=window_fps, **options,
                                )
                        else:
                            if case.media_timeline == SOURCE_TIMELINE:
                                options["crop_video_side"] = options.pop("max_video_side", SOURCE_SIDE)
                            prompts = case.prompts
                            if use_knowledge and case.knowledge:
                                if prompts:
                                    first_time = prompts[0][0]
                                    prompts = (prompts[0], (first_time, case.knowledge), *prompts[1:])
                                else:
                                    prompts = ((case.start_s, case.knowledge),)
                            if post_frame_query and case.prompt and case.stop_s is not None:
                                prompts = (*prompts, (case.stop_s, case.prompt))
                            if prompts:
                                options["timed_prompts"] = prompts
                                if post_frame_query:
                                    options["prompts_after_frames"] = True
                            samples = replay_samples(
                                case.media, include_audio=pipeline == "openglass", max_frame_bytes=4 * 1024 * 1024,
                                start_s=case.start_s, stop_s=case.stop_s, paced=not unpaced_stream, **options,
                            )
                        async with aclosing(samples):
                            async for sample in samples:
                                if sample.kind == "text":
                                    await send_prompt(socket, (media_origin + sample.timestamp_ns) / NS,
                                                      sample.body.decode("utf-8"))
                                    continue
                                if sample.kind == "image":
                                    capture_times.append(monotonic_ns())
                                    frame_times.append(media_origin + sample.timestamp_ns)
                                    packet = encode_frame(stream_id, len(frame_times), sample.timestamp_ns, None, sample.body)
                                    image_payload_bytes += len(sample.body)
                                    upload_times.append(monotonic_ns())
                                else:
                                    sent_audio += 1
                                    packet = encode_audio(stream_id, sent_audio, sample.timestamp_ns, sample.body)
                                await socket.send_bytes(packet)
                                media_packet_bytes += len(packet)
                        playback_finished_ns = monotonic_ns()
                        if not frame_times and replay_settings.get("uniform_frames") != 0:
                            raise ValueError("Replay produced no video frames")
                        if checkpoint_window is not None:
                            await send_prompt(socket, case.stop_s, case.prompt)
                        elif post_frame_query and case.prompt and case.stop_s is None:
                            await send_prompt(socket, frame_times[-1] / NS, case.prompt)
                        if pipeline in ("dispider", "proassist", WINDOW_PIPELINE_ID, PROACTIVE_PIPELINE_ID,
                                        EGOSTREAM_PIPELINE_ID):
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
            status, error = "incomplete", "Adapter did not acknowledge end of stream"
    adapter_counts = next((item["payload"] for item in reversed(returned)
                           if item["type"] == "status" and item["payload"]["state"] == "stream_finished"
                           and item["payload"].get("scope") == "stream"), {})
    ready = adapter_ready(returned)
    if status == "completed" and checkpoint_window is not None:
        settings = ready.get("settings") or {}
        if (settings.get("window_frames"), settings.get("fps")) != checkpoint_window:
            status, error = "failed", "Adapter window settings changed after the checkpoint frames were selected"
        elif adapter_counts.get("frames_sampled") != len(frame_times):
            status, error = "failed", "Adapter did not sample all checkpoint frames"
        elif replay_settings["replay_mode"] == UNIFORM_MODE:
            used = [event["payload"]["frame_count"] for event in returned
                    if event["type"] == "status" and event["payload"]["state"] == "window_processed"]
            if used != [replay_settings["uniform_frames"]]:
                status, error = "failed", "Uniform replay requires one answer window containing all selected frames"
    if viewer is not None:
        viewer.state = status
    audio_path = None
    if audio and audio_dir is not None:
        audio_dir.mkdir(parents=True, exist_ok=True)
        path = audio_dir / f"{stream_id}.f32le"
        path.write_bytes(audio)
        audio_path = str(path)

    return {
        **case_metadata(case), "pipeline": pipeline, "stream_id": stream_id, "commands": commands,
        "status": status, "error": error, "frame_times_ns": frame_times, "events": returned,
        "replay_options": replay_settings, "playback_started_mono_ns": playback_started_ns,
        **({"selection": selection} if selection else {}),
        "adapter_mode": ready.get("mode"), "adapter_settings": ready.get("settings"),
        "frame_upload_offsets_ns": [value - playback_started_ns for value in upload_times],
        "audio_file": audio_path, "stats": {
            "frames_sent": len(frame_times), "audio_sent": sent_audio, "audio_received": received_audio,
            **({"selection_ms": selection["selection_ms"]} if selection else {}),
            "image_payload_bytes": image_payload_bytes, "media_packet_bytes": media_packet_bytes,
            "adapter_frames_received": adapter_counts.get("frames_received"),
            "adapter_frames_invalid": adapter_counts.get("frames_invalid"),
            "adapter_frames_dropped": adapter_counts.get("frames_dropped"),
            "adapter_max_queue_depth": adapter_counts.get("max_queue_depth"),
            "adapter_frames_processed": adapter_counts.get("frames_processed"),
            **({"adapter_frames_sampled": adapter_counts.get("frames_sampled")}
               if pipeline in (WINDOW_PIPELINE_ID, EGOSTREAM_PIPELINE_ID) else {}),
            **({"adapter_frames_ingested": adapter_counts.get("frames_ingested"),
                "adapter_cache_tokens": adapter_counts.get("cache_tokens"),
                "adapter_offloaded_tokens": adapter_counts.get("offloaded_tokens")}
               if pipeline == EGOSTREAM_PIPELINE_ID else {}),
            "adapter_windows": adapter_counts.get("windows"),
            "adapter_stream_ms": adapter_counts.get("adapter_stream_ms"),
            "events_dropped": events.ingest_dropped + events.subscriber_dropped, "invalid_events": events.invalid,
            "connect_and_prepare_ms": (playback_started_ns - before_connect_ns) / 1e6 if playback_started_ns else None,
            "replay_ms": (playback_finished_ns - playback_started_ns) / 1e6 if playback_finished_ns else None,
            "total_ms": (finished_ns - before_connect_ns) / 1e6,
        },
    }


async def selection_samples(case, metadata, options):
    samples, details = await asyncio.to_thread(
        selected_frames, case.media, start_s=case.start_s, stop_s=case.stop_s,
        max_frame_bytes=4 * 1024 * 1024, **options,
    )
    metadata.update(details)
    for sample in samples:
        yield sample


def selected_cases(args):
    split = getattr(args, "split", None)
    source_manifest = getattr(args, "proassist_source_manifest", None)
    if source_manifest is not None:
        videos = source_videos(source_manifest)
        cases = load_cases(args.dataset, args.manifest, split=split, proassist_clip_ids=videos)
        cases = (case for case in cases if case.subset == "holoassist")
    else:
        cases = load_cases(args.dataset, args.manifest, split=split) if split else load_cases(args.dataset, args.manifest)
    subset = getattr(args, "subset", None)
    if subset:
        cases = (case for case in cases if case.subset == subset)
    case_list = getattr(args, "case_list", None)
    if case_list is not None:
        ids = [line.partition("#")[0].strip()
               for line in case_list.expanduser().read_text(encoding="utf-8").splitlines()]
        ids = [case_id for case_id in ids if case_id]
        if not ids or len(ids) != len(set(ids)):
            raise ValueError("--case-list must contain unique case IDs, one per line")
        requested = set(ids)
        available = {}
        for case in cases:
            if case.id in requested:
                available[case.id] = case
                if len(available) == len(ids):
                    break
        missing = requested - available.keys()
        if missing:
            raise ValueError(f"Case IDs unavailable for this selection: {', '.join(sorted(missing))}")
        cases = (available[case_id] for case_id in ids)
    elif args.case_id:
        cases = (case for case in cases if case.id == args.case_id)
    if args.limit is not None:
        cases = islice(cases, args.limit)
    return use_source_videos(cases, videos) if source_manifest is not None else cases


def read_records(source):
    """Read JSONL, leaving the cursor at the start of an interrupted final write."""
    for line_number in count(1):
        offset = source.tell()
        line = source.readline()
        if not line:
            return
        try:
            record = json.loads(line)
        except ValueError as exc:
            if not line.endswith(b"\n"):
                source.seek(offset)
                return
            raise ValueError(f"Invalid JSONL record on line {line_number}") from exc
        if not isinstance(record, dict):
            raise ValueError(f"Expected a JSON object on line {line_number}")
        yield record


def resumable_attempts(output, cases, pipeline, replay_options=None):
    metadata = {case.id: json.loads(json.dumps(case_metadata(case))) for case in cases}
    attempts = {}
    completed_modes = set()
    completed_settings = set()
    output.seek(0)
    for record in read_records(output):
        case_id = record["id"]
        if record["dataset"] != cases[0].dataset or record["pipeline"] != pipeline:
            raise ValueError("Use a separate --output for a different dataset or pipeline")
        if cases[0].dataset == "proassist" and record.get("split") != cases[0].split:
            raise ValueError("Use a separate --output for a different ProAssist split")
        if record.get("media_timeline") != cases[0].media_timeline:
            raise ValueError("Use a separate --output for a different media timeline")
        if record.get("replay_options", {}) != (replay_options or {}):
            raise ValueError("Replay settings changed since the saved run. Use a new --output")
        if case_id in metadata and any(record.get(key) != value for key, value in metadata[case_id].items()):
            raise ValueError(f"Case {case_id} changed since the saved run. Use a new --output")
        attempts[case_id] = (record["status"], record["stream_id"])
        if record["status"] == "completed":
            ready = adapter_ready(record["events"])
            completed_modes.add(ready.get("mode"))
            completed_settings.add(json.dumps(ready.get("settings"), sort_keys=True))
    return attempts, completed_modes, completed_settings


async def check_adapter(client, publish_url, completed_modes, completed_settings, *, require_full, minimum_fps=None,
                        required_mode=None):
    url = urlsplit(publish_url)
    health_url = url._replace(scheme="https" if url.scheme == "wss" else "http",
                              path=url.path.rsplit("/", 1)[0] + "/health",
                              query=url.query if required_mode in (WINDOW_MODE, EGOSTREAM_MODE) else "",
                              fragment="").geturl()
    try:
        async with client.get(health_url, timeout=aiohttp.ClientTimeout(total=10), raise_for_status=True) as response:
            health = await response.json()
    except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
        raise ValueError(f"Could not check the adapter ({exc})") from exc
    current_mode = health.get("mode")
    if required_mode is not None and current_mode != required_mode:
        raise ValueError(f"This pipeline needs an adapter with mode={required_mode}")
    if require_full and current_mode != "full":
        raise ValueError("A named ProAssist split needs the full ProAssist model (mode=full)")
    if require_full and not health.get("settings"):
        raise ValueError("Update and restart the ProAssist adapter before running a named split")
    if minimum_fps is not None and health["settings"].get("fps", 0) < minimum_fps:
        raise ValueError(f"Restart the ProAssist adapter with --fps {minimum_fps:g} or higher for this replay")
    if completed_modes and completed_modes != {current_mode}:
        raise ValueError("The adapter mode differs from the saved run. Use a new --output for this mode")
    if completed_settings and completed_settings != {json.dumps(health.get("settings"), sort_keys=True)}:
        raise ValueError("The adapter settings differ from the saved run. Use a new --output")
    return health


async def run(args):
    cases = list(selected_cases(args))
    if not cases:
        raise ValueError("No evaluation cases matched")
    args.output.parent.mkdir(parents=True, exist_ok=True)
    timeout = aiohttp.ClientTimeout(total=None, connect=10)
    replay_options = video_options(args)
    if getattr(args, "proassist_knowledge", False):
        replay_options["proassist_knowledge"] = True
    window = args.pipeline == WINDOW_PIPELINE_ID
    proactive = args.pipeline == PROACTIVE_PIPELINE_ID
    egostream = args.pipeline == EGOSTREAM_PIPELINE_ID
    replay_mode = getattr(args, "replay_mode", "realtime")
    stream_unpaced = replay_mode == STREAM_MODE
    checkpoint = replay_mode not in ("realtime", STREAM_MODE)
    last_frame = replay_mode == LAST_FRAME_MODE
    uniform = replay_mode == UNIFORM_MODE
    if stream_unpaced:
        if not (egostream or window):
            raise ValueError("--replay-mode stream requires --pipeline egostream or --pipeline window")
        replay_options["replay_mode"] = STREAM_MODE
    if getattr(args, "group_by_video", False):
        if cases[0].dataset != "ovo-bench" or not (window or egostream) or checkpoint:
            raise ValueError("--group-by-video requires OVO-Bench, --pipeline window/egostream and realtime/stream replay")
        cases = list(group_ovo_by_video(cases))
        replay_options["group_by_video"] = True
    crop_side = getattr(args, "crop_video_side", None)
    if crop_side is not None:
        if not uniform or crop_side < 1 or "max_video_side" in replay_options:
            raise ValueError("--crop-video-side requires uniform replay, a positive side, and no --max-video-side")
        replay_options["crop_video_side"] = crop_side
    if checkpoint:
        if not window:
            raise ValueError(f"--replay-mode {replay_mode} requires --pipeline window")
        if any(case.stop_s is None or not case.prompt or case.prompts for case in cases):
            raise ValueError("Unpaced replay requires one question and a cutoff time per case")
        replay_options["replay_mode"] = replay_mode
    if last_frame:
        if "replay_fps" in replay_options or getattr(args, "window_fps", None) is not None:
            raise ValueError("--replay-mode last-frame uses native frame timestamps without FPS options")
        if getattr(args, "window_frames", None) not in (None, 1):
            raise ValueError("--replay-mode last-frame uses a one-frame window")
    if uniform:
        if "replay_fps" in replay_options:
            raise ValueError("--replay-mode uniform takes a fixed --window-frames count instead of --replay-fps")
        frames = getattr(args, "window_frames", None)
        replay_options["uniform_frames"] = 32 if frames is None else frames
    if getattr(args, "uniform_interior", False):
        if not uniform:
            raise ValueError("--uniform-interior requires --replay-mode uniform")
        replay_options["uniform_interior"] = True
    replay_options.update(selection_options(args, replay_options))
    publish_url = args.publish_url
    if window:
        url = urlsplit(publish_url)
        query = dict(parse_qsl(url.query, keep_blank_values=True))
        if last_frame:
            query["window_frames"] = 1
            query.pop("fps", None)
        elif getattr(args, "window_frames", None) is not None:
            query["window_frames"] = args.window_frames
        if uniform:
            query["window_frames"] = replay_options["uniform_frames"]
        if getattr(args, "window_fps", None) is not None:
            query["fps"] = args.window_fps
        elif "frame_selector" in replay_options:
            query.setdefault("fps", 30)
        publish_url = url._replace(query=urlencode(query)).geturl()
    async with AsyncExitStack() as stack:
        output = stack.enter_context(args.output.open("a+b"))
        try:
            fcntl.flock(output, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise ValueError("Another evaluation is writing to this --output") from exc
        if output.seek(0, 2) and not args.resume:
            raise ValueError("Output already contains records. Use --resume or choose a new --output")
        if args.resume:
            attempts, completed_modes, completed_settings = resumable_attempts(output, cases, args.pipeline, replay_options)
        else:
            attempts, completed_modes, completed_settings = {}, set(), set()
        pending = [case for case in cases if attempts.get(case.id, (None,))[0] != "completed"]
        if args.resume:
            print(f"Resuming: {len(cases) - len(pending)} completed, {len(pending)} to run", flush=True)
        if not pending:
            return
        client = await stack.enter_async_context(aiohttp.ClientSession(timeout=timeout))
        require_full = args.pipeline == "proassist" and cases[0].dataset == "proassist" and cases[0].split is not None
        checkpoint_window = None
        if completed_modes or require_full or window or proactive or egostream:
            minimum_fps = args.replay_fps if require_full and cases[0].media_timeline == SOURCE_TIMELINE else None
            required_mode = (WINDOW_MODE if window else PROACTIVE_MODE if proactive
                             else EGOSTREAM_MODE if egostream else None)
            health = await check_adapter(client, publish_url, completed_modes, completed_settings,
                                         require_full=require_full, minimum_fps=minimum_fps,
                                         required_mode=required_mode)
            if checkpoint:
                settings = health.get("settings") or {}
                if "high_frames" in replay_options and settings.get("window_input") == "video":
                    raise ValueError("Mixed quality requires --window-input image on the window adapter")
                frames, fps = settings.get("window_frames"), settings.get("fps")
                if (type(frames) is not int or frames < (0 if uniform else 1)
                        or type(fps) not in (int, float) or not math.isfinite(fps) or fps <= 0):
                    raise ValueError("The adapter did not report valid window settings")
                if uniform and frames != replay_options["uniform_frames"]:
                    raise ValueError("The adapter did not accept the requested uniform frame count")
                checkpoint_window = (frames, fps)
                query.update(window_frames=frames, fps=fps)
                publish_url = url._replace(query=urlencode(query)).geturl()
        # A killed writer can leave one partial JSON line. Keep all complete attempts.
        end = output.tell()
        output.truncate(end)
        if end:
            output.seek(end - 1)
            if output.read(1) != b"\n":
                output.write(b"\n")
        viewer = None
        if args.view_port is not None:
            viewer = EvaluationView()
            view_url = await stack.enter_async_context(viewer.running(args.view_port))
            print(f"Live evaluation view: {view_url}", flush=True)
        for case in pending:
            result = await run_case(client, case, publish_url, args.pipeline,
                                    settle_s=args.settle_seconds, audio_dir=args.audio_dir, viewer=viewer,
                                    replay_options=replay_options, checkpoint_window=checkpoint_window)
            if case.id in attempts:
                result["retry_of"] = attempts[case.id][1]
            output.write((json.dumps(result, ensure_ascii=False) + "\n").encode("utf-8"))
            output.flush()
            print(f"{case.id} {result['status']}", flush=True)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_subparsers(dest="mode", required=True)
    listing = modes.add_parser("list", help="List available evaluation case IDs")
    runner = modes.add_parser("run", help="Replay cases and save raw events and references")
    scorer = modes.add_parser("score", help="Compute scores and timings from a saved JSONL file")
    for mode in (listing, runner):
        mode.add_argument("--dataset", required=True, choices=DATASETS)
        mode.add_argument("--manifest", required=True, type=Path)
        selection = mode.add_mutually_exclusive_group()
        selection.add_argument("--case-id")
        selection.add_argument("--case-list", type=Path, help="Text file with one evaluation case ID per line")
        mode.add_argument("--limit", type=int)
        mode.add_argument("--split", choices=("train", "val", "test", "all"),
                          help="ProAssist dialogue split (default: test; all uses the legacy curated dialogues)")
        mode.add_argument("--subset", help="Limit ProAssist to one source dataset")
        mode.add_argument("--proassist-source-manifest", type=Path,
                          help="Use matching HoloAssist source videos and their presentation timestamps")
    runner.add_argument("--publish-url", required=True)
    runner.add_argument("--pipeline", required=True, choices=PIPELINES)
    runner.add_argument("--output", required=True, type=Path)
    runner.add_argument("--resume", action="store_true", help="Continue in the same JSONL, skipping completed cases")
    runner.add_argument("--replay-mode", choices=REPLAY_MODES, default="realtime",
                        help="Play at source speed, send a recent window or last frame, or sample the full interval")
    runner.add_argument("--group-by-video", action="store_true",
                        help="Play each OVO-Bench video once, submitting each question at its checkpoint")
    runner.add_argument("--uniform-interior", action="store_true",
                        help="Sample the internal boundaries of equal sections (two frames at one-third and two-thirds)")
    add_video_arguments(runner)
    runner.add_argument("--window-frames", type=int,
                        help="Override the frame count for --pipeline window (0 for text-only uniform evaluation)")
    runner.add_argument("--window-fps", type=float, help="Override the model-side sampling rate for --pipeline window")
    runner.add_argument("--crop-video-side", "--low-side", type=int,
                        help="Square crop side (default 128 for visual selection)")
    add_selection_arguments(runner)
    runner.add_argument("--proassist-knowledge", action="store_true",
                        help="Inject ProAssist inferred task knowledge after the first user turn")
    runner.add_argument("--audio-dir", type=Path, help="Save returned 24 kHz mono float32 PCM here")
    runner.add_argument("--settle-seconds", type=float, default=5.0, help="Time to wait for final replies")
    runner.add_argument("--view-port", type=int, help="Serve a read-only live view on localhost (0 picks a port)")
    scorer.add_argument("records", type=Path)
    scorer.add_argument("--output", type=Path)
    scorer.add_argument("--proassist-repo", type=Path, help="Official ProAssist checkout for offline scoring")
    scorer.add_argument("--sts-model", help="Local semantic similarity weights or model identifier")
    scorer.add_argument("--quick", action="store_true", help="Use lightweight lexical diagnostics for ProAssist")
    args = parser.parse_args()
    try:
        if args.mode == "score":
            from .evaluation_score import score_records

            with args.records.expanduser().open("rb") as source:
                records = list(read_records(source))
            replaced = {record["retry_of"] for record in records if "retry_of" in record}
            records = [record for record in records if record.get("stream_id") not in replaced]
            proassist = [record for record in records if record["dataset"] == "proassist"]
            if proassist and not args.quick:
                if any(not record.get("split") for record in proassist):
                    raise ValueError("ProAssist official scoring needs a named split, or use --quick for legacy records")
                if args.proassist_repo is None:
                    raise ValueError("ProAssist scoring needs --proassist-repo, or --quick for lexical diagnostics")
                from .proassist_score import score_proassist

                options = {"sts_model": args.sts_model} if args.sts_model is not None else {}
                proassist_scores = score_proassist(proassist, repo=args.proassist_repo, **options)
            else:
                proassist_scores = None
            report = score_records(records)
            if proassist_scores is not None:
                key = "proassist_source" if proassist_scores.get("timeline") == SOURCE_TIMELINE else "proassist_official"
                report[key] = proassist_scores
            report = json.dumps(report, indent=2, ensure_ascii=False)
            if args.output is None:
                print(report)
            else:
                args.output.expanduser().write_text(report + "\n", encoding="utf-8")
            return
        if args.limit is not None and args.limit < 1:
            raise ValueError("--limit must be positive")
        if args.proassist_source_manifest is not None and (
            args.dataset != "proassist" or args.split == "all" or args.subset not in (None, "holoassist")
        ):
            raise ValueError("--proassist-source-manifest needs a named ProAssist split and the HoloAssist subset")
        if args.dataset == "proassist":
            args.split = None if args.split == "all" else args.split or "test"
        elif args.split is not None or args.subset is not None:
            raise ValueError("--split and --subset apply to ProAssist only")
        args.manifest = args.manifest.expanduser()
        if args.mode == "list":
            for case in selected_cases(args):
                duration = f"\t{case.stop_s - case.start_s:.3f}s" if case.media_timeline else ""
                print(f"{case.id}\t{case.clip_id}\t{len(case.targets)}{duration}")
        else:
            parsed = urlsplit(args.publish_url)
            if parsed.scheme not in ("ws", "wss") or not parsed.hostname:
                raise ValueError("--publish-url must be a WebSocket URL")
            if not math.isfinite(args.settle_seconds) or args.settle_seconds < 0:
                raise ValueError("--settle-seconds must be finite and nonnegative")
            if args.view_port is not None and not 0 <= args.view_port <= 65535:
                raise ValueError("--view-port must be between 0 and 65535")
            if args.pipeline in (WINDOW_PIPELINE_ID, EGOSTREAM_PIPELINE_ID) and args.dataset == "proassist":
                raise ValueError("The ProAssist benchmark requires proactive replies")
            if args.dataset == "egoschema" and args.pipeline not in (WINDOW_PIPELINE_ID, EGOSTREAM_PIPELINE_ID):
                raise ValueError("EgoSchema evaluation requires --pipeline window or --pipeline egostream")
            if args.window_frames is not None or args.window_fps is not None:
                if args.pipeline != WINDOW_PIPELINE_ID:
                    raise ValueError("--window-frames and --window-fps require --pipeline window")
                minimum_frames = 0 if args.replay_mode == UNIFORM_MODE else 1
                if args.window_frames is not None and args.window_frames < minimum_frames:
                    raise ValueError("--window-frames must be positive (0 is allowed in uniform replay)")
                if args.window_fps is not None and (not math.isfinite(args.window_fps) or args.window_fps <= 0):
                    raise ValueError("--window-fps must be finite and positive")
            if args.proassist_source_manifest is not None and args.replay_fps is None:
                args.replay_fps = float(PROASSIST_FPS)
            if (args.dataset == "proassist" and args.proassist_source_manifest is None
                    and args.replay_fps is not None and args.replay_fps > PROASSIST_FPS):
                raise ValueError("ProAssist Arrow only contains 2 fps. Use --proassist-source-manifest for higher fps")
            args.output = args.output.expanduser()
            if args.audio_dir is not None:
                args.audio_dir = args.audio_dir.expanduser()
            asyncio.run(run(args))
    except (OSError, ValueError) as exc:
        parser.error(str(exc))


if __name__ == "__main__":
    main()
