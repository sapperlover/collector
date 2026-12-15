"""Run B0–B8 on one host. Decode each clip once, then answer nine independent prompts."""

import argparse
from collections import deque
from concurrent.futures import ProcessPoolExecutor
from contextlib import ExitStack
from dataclasses import dataclass
import fcntl
from fractions import Fraction
from heapq import merge
from itertools import groupby, islice, tee
import json
import multiprocessing
from pathlib import Path
from statistics import mean, median
from time import perf_counter
from uuid import uuid4

from .evaluation import case_metadata, read_records
from .evaluation_data import load_cases
from .evaluation_score import score_records
from .frame_selection import MOTION, _select, _upgrades, scored_frames
from .model_adapter import Frame, MAX_JPEG_BYTES
from .protocol import encode_frame
from .qwen_window import load_model
from .replay import NS, ReplaySample, _uniform_frames, center_crop, encode_jpeg, frame_interval_ns, video_frames
from .window_adapter import answer_frames


FPS = 4
QUALITY = 60
HIGH_SIDE = 384


@dataclass(frozen=True)
class Baseline:
    selector: str
    count: int = 8
    side: int = 256
    policy: str = "fixed"
    high: int = 0

    def options(self):
        options = dict(replay_mode="uniform", frame_selector=self.selector, candidate_fps=FPS,
                       uniform_frames=self.count, crop_video_side=self.side, jpeg_quality=QUALITY,
                       quality_policy=self.policy)
        if self.high:
            options.update(high_side=HIGH_SIDE, high_frames=self.high)
        return options


BASELINES = {
    "B0": Baseline("uniform"),
    "B1": Baseline("diff"),
    "B2": Baseline("flow"),
    "B3": Baseline("flow-residual"),
    "B4": Baseline("diversity"),
    "B5": Baseline("uniform", 16, 64, "uniform", 2),
    "B6": Baseline("uniform", 16, 64, "diff", 2),
    "B7": Baseline("uniform", 16, 64, "flow", 2),
    "B8": Baseline("uniform", 16, 128, "diff", 2),
}


def _streams(source, duration):
    # Consume the three iterators in time order so tee only buffers the distance
    # to the next uniform target. Keep the 4 Hz originals until choices are known.
    native8, native16, dense = tee(source, 3)
    interval = frame_interval_ns(FPS)
    slots = (next(slot) for _, slot in groupby(dense, key=lambda x: x[1] // interval))
    uniform8 = ((frame, ts, {}, None) for frame, ts in _uniform_frames(native8, duration, 8))
    uniform16 = scored_frames(native16, {"diff", "flow"}, False, FPS, uniform=(duration, 16, False))
    candidates = scored_frames(slots, set(MOTION), True, FPS)
    groups = {"u8": [], "u16": [], "dense": []}

    def tagged(key, rows):
        for row in rows:
            yield key, row

    for key, row in merge(tagged("u8", uniform8), tagged("u16", uniform16),
                          tagged("dense", candidates), key=lambda x: x[1][1]):
        groups[key].append(row)
    return groups


def prepare_video(path, duration_s):
    """Build model-independent JPEG inputs from PTS. No access to prompts or labels."""
    import av
    import numpy as np

    duration = round(duration_s * NS)
    with av.open(str(path)) as video:
        stream = video.streams.video[0]
        origin = Fraction(video.start_time or 0, av.time_base)
        groups = _streams(video_frames(video, stream, origin, 0, duration, None, None), duration)

    outputs, cache = {}, {}
    for name, config in BASELINES.items():
        key = f"u{config.count}" if config.selector == "uniform" else "dense"
        rows = groups[key]
        times = [r[1] for r in rows]
        scores = {m: np.array([r[2][m] for r in rows]) for m in rows[0][2]}
        features = np.array([r[3] for r in rows], dtype=np.float32) if key == "dense" else None
        indices = _select(times, scores, features, config.count, config.selector, duration, FPS)
        high = _upgrades(indices, scores, features, config.policy, config.high)
        sides = [HIGH_SIDE if i in high else config.side for i in indices]
        samples = []
        for i, side in zip(indices, sides):
            frame, ts, _, _ = rows[i]
            if (ts, side) not in cache:
                with frame.to_image() as image, center_crop(image, side) as crop:
                    cache[ts, side] = encode_jpeg(crop, MAX_JPEG_BYTES, None, jpeg_quality=QUALITY)
            samples.append(ReplaySample("image", ts, cache[ts, side]))
        selected = [s.timestamp_ns for s in samples]
        if len(set(selected)) != config.count or selected != sorted(selected) or sides.count(HIGH_SIDE) != config.high:
            raise ValueError(f"{path.name} {name}: invalid timestamps or resolution budget")
        outputs[name] = samples, dict(candidate_count=len(rows), sides=sides,
                                     scores={m: values[indices].tolist() for m, values in scores.items()},
                                     jpeg_bytes=[len(sample.body) for sample in samples])
    return outputs


def _answer(answer, case, name, prepared, settings):
    samples, selection = prepared
    stream_id = uuid4().hex
    packets = [encode_frame(stream_id, i, s.timestamp_ns, None, s.body) for i, s in enumerate(samples, 1)]
    frames = [Frame.from_packet(packet) for packet in packets]
    started = perf_counter()
    text = answer_frames(answer, frames, case.prompt)
    elapsed = (perf_counter() - started) * 1000
    if not text:
        raise ValueError(f"No response for {case.id} {name}")
    return {
        **case_metadata(case), "pipeline": "window", "baseline": name, "stream_id": stream_id,
        "status": "completed", "adapter_mode": "in-process", "adapter_settings": settings,
        "replay_options": BASELINES[name].options(), "selection": selection,
        "frame_times_ns": [s.timestamp_ns for s in samples],
        "events": [{"type": "message", "frame_end_id": len(frames), "payload": {"text": text}}],
        "stats": {"inference_ms": elapsed, "frames_sent": len(frames),
                  "image_payload_bytes": sum(selection["jpeg_bytes"]),
                  "media_packet_bytes": sum(map(len, packets))},
    }


def _open_results(stack, output, cases, settings):
    output.mkdir(parents=True, exist_ok=True)
    lock = stack.enter_context((output / "run.lock").open("a"))
    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    config = dict(settings=settings, baselines={k: v.options() for k, v in BASELINES.items()},
                  ids=[c.id for c in cases], root=str(cases[0].media.parent.parent))
    manifest = output / "run.json"
    if manifest.exists() and json.loads(manifest.read_text()) != config:
        raise ValueError("Run settings changed. Choose a separate output directory.")
    if not manifest.exists():
        manifest.write_text(json.dumps(config, indent=2) + "\n")
    files, records = {}, {}
    by_id = {c.id: c for c in cases}
    for name, baseline in BASELINES.items():
        directory = output / name
        directory.mkdir(exist_ok=True)
        handle = stack.enter_context((directory / "records.jsonl").open("a+b"))
        handle.seek(0)
        rows = {}
        for row in read_records(handle):
            case = by_id.get(row["id"])
            if (not case or row["id"] in rows or row["status"] != "completed" or row["baseline"] != name
                    or row["adapter_settings"] != settings or row["replay_options"] != baseline.options()
                    or row["prompt"] != case.prompt or row["targets"] != list(case.targets)):
                raise ValueError(f"Incompatible saved record in {name}")
            rows[case.id] = row
        # Drop only a torn final write. A complete line missing its newline is valid.
        end = handle.tell()
        handle.truncate(end)
        if end:
            handle.seek(end - 1)
            if handle.read(1) != b"\n":
                handle.write(b"\n")
        files[name], records[name] = handle, rows
    return files, records


def _prepare(case):
    import cv2
    cv2.setNumThreads(1)
    start = perf_counter()
    return prepare_video(case.media, case.stop_s), perf_counter() - start


def _run_pending(pending, answer, files, records, settings, workers):
    # Spawn after model loading to avoid inheriting CUDA state. Only the parent
    # touches the model or result files. Bound queued JPEGs even for the full run.
    workers = min(workers, len(pending))
    with ProcessPoolExecutor(max_workers=workers, mp_context=multiprocessing.get_context("spawn")) as pool:
        remaining = iter(pending)
        queue = deque(pool.submit(_prepare, case) for case in islice(remaining, 2 * workers))
        last = perf_counter()
        for i, case in enumerate(pending):
            prepared, prep_s = queue.popleft().result()
            following = next(remaining, None)
            if following is not None:
                queue.append(pool.submit(_prepare, following))
            count = 0
            for name in BASELINES:
                if case.id in records[name]:
                    continue
                row = _answer(answer, case, name, prepared[name], settings)
                row["shared_prepare_s"] = prep_s
                files[name].write((json.dumps(row, ensure_ascii=False) + "\n").encode())
                files[name].flush()
                records[name][case.id] = row
                count += 1
            now = perf_counter()
            print(f"[{i+1}/{len(pending)}] {case.clip_id} +{count} answers "
                  f"prepare={prep_s:.2f}s wall={now-last:.2f}s", flush=True)
            last = now


def _reports(output, records):
    result = {}
    for name, cases in records.items():
        rows = list(cases.values())
        report = score_records(rows)
        ms = [r["stats"]["inference_ms"] for r in rows]
        packet_bytes = [r["stats"]["media_packet_bytes"] for r in rows]
        report["transport"] = [dict(mode="in-process", cases=len(rows), media_bytes_per_question=mean(packet_bytes),
                                    replay_options=BASELINES[name].options())]
        (output / name / "report.json").write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n")
        predictions = report["predictions"]
        summary = dict(cases=len(rows), correct=int(sum(p["score"] for p in predictions)),
                       unparsed=sum(p["parsed_answer"] not in ("A", "B", "C", "D", "E") for p in predictions),
                       accuracy=report["quality"][0]["accuracy"], mean_kb=mean(packet_bytes)/1000,
                       inference_p50_ms=median(ms), inference_mean_ms=mean(ms))
        result[name] = summary
        print(name, json.dumps(summary), flush=True)
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path.home() / "datasets/egoschema")
    parser.add_argument("--model", type=Path, default=Path.home() / "models/Qwen3-VL-8B-Instruct")
    parser.add_argument("--device", default="cuda:0")
    parser.add_argument("--workers", type=int, default=4, help="CPU video preparation processes (default 4)")
    parser.add_argument("--output", type=Path)
    size = parser.add_mutually_exclusive_group()
    size.add_argument("--limit", type=int, default=3, help="Smoke sample count (default 3)")
    size.add_argument("--full", action="store_true", help="Run all nine baselines on the public 500")
    args = parser.parse_args()
    if not args.full and not 1 <= args.limit < 500:
        parser.error("Use --limit 1..499 for a sample, or --full for 500")
    if args.workers < 1:
        parser.error("--workers must be positive")
    start = perf_counter()
    source = load_cases("egoschema", args.root / "questions.json")
    cases = list(source if args.full else islice(source, args.limit))
    expected = 500 if args.full else args.limit
    if len(cases) != expected or len({c.id for c in cases}) != expected:
        raise ValueError(f"Expected {expected} unique public cases")
    output = args.output or Path("logs") / ("egoschema-B0-B8-full" if args.full else f"egoschema-B0-B8-smoke-{expected}")
    settings = dict(model=str(args.model.expanduser().resolve()), device=args.device,
                    input_format="image", max_new_tokens=128)
    with ExitStack() as stack:
        files, records = _open_results(stack, output, cases, settings)
        pending = [c for c in cases if any(c.id not in rows for rows in records.values())]
        print(f"Output: {output.resolve()} | pending videos: {len(pending)}/{len(cases)}", flush=True)
        load_s = work_s = 0
        if pending:
            before = perf_counter()
            answer = load_model(Path(settings["model"]), device=args.device, max_new_tokens=settings["max_new_tokens"])
            load_s = perf_counter() - before
            print(f"Model loaded in {load_s:.2f}s", flush=True)
            before = perf_counter()
            _run_pending(pending, answer, files, records, settings, args.workers)
            work_s = perf_counter() - before
        results = _reports(output, records)
        summary = dict(baselines=results, mean_shared_prepare_s=mean(r["shared_prepare_s"] for r in records["B0"].values()))
        if pending or not (output / "timing.json").exists():
            timing = dict(model_load_s=load_s, work_s=work_s, wall_s=perf_counter()-start,
                          pending_videos=len(pending), workers=args.workers)
            (output / "timing.json").write_text(json.dumps(timing, indent=2) + "\n")
            print(timing)
        (output / "summary.json").write_text(json.dumps(summary, indent=2) + "\n")
        if any(s["unparsed"] for s in results.values()):
            print("Warning: inspect unparsed responses in each report.json")


if __name__ == "__main__":
    main()
