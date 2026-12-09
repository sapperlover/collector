#!/usr/bin/env python3
"""Sweep upload resolution on the fixed OVO-Bench subset."""

import argparse
import fcntl
import json
from pathlib import Path
import subprocess
import sys
from urllib.parse import urlsplit
from urllib.request import urlopen

from esp32_collector.evaluation import CHECKPOINT_MODE, LAST_FRAME_MODE, REPLAY_MODES, read_records
from esp32_collector.evaluation_data import load_cases
from esp32_collector.evaluation_score import score_records


ROOT = Path(__file__).resolve().parents[1]
MODEL = "Qwen3-VL-8B-Instruct"
FPS = 2
WINDOW_FRAMES = 4
MAX_NEW_TOKENS = 128
CASE_IDS = (
    "ovo-bench:ACR:1239",
    "ovo-bench:OJR:958",
    "ovo-bench:ASI:488",
    "ovo-bench:FPD:1141",
    "ovo-bench:ACR:1298",
    "ovo-bench:ASI:486",
    "ovo-bench:OJR:934",
    "ovo-bench:ATR:1018",
    "ovo-bench:STU:751",
    "ovo-bench:OCR:1343",
)


def verify_adapter(publish_url):
    endpoint = urlsplit(publish_url)
    if endpoint.scheme not in ("ws", "wss") or not endpoint.hostname:
        raise ValueError("--publish-url must be a WebSocket URL")
    health_url = endpoint._replace(
        scheme="https" if endpoint.scheme == "wss" else "http",
        path=endpoint.path.rsplit("/", 1)[0] + "/health", fragment="",
    ).geturl()
    with urlopen(health_url, timeout=5) as response:
        health = json.load(response)
    if not health.get("ready") or health.get("mode") != "recent-window":
        raise ValueError("The recent-window adapter is not ready")
    if health.get("connected"):
        raise ValueError("The adapter is busy. Finish the current evaluation before starting this sweep.")
    settings = health["settings"]
    if Path(settings.get("model", "")).name != MODEL or settings.get("max_new_tokens") != MAX_NEW_TOKENS:
        raise ValueError(f"Start {MODEL} with the default token limit ({MAX_NEW_TOKENS})")


def write_json(path, data):
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    temporary.replace(path)


def run_condition(args, cases_path, side):
    directory = args.output_dir / f"side-{side}"
    directory.mkdir(exist_ok=True)
    recordings = directory / "records.jsonl"
    last_frame = args.replay_mode == LAST_FRAME_MODE
    window_frames = 1 if last_frame else WINDOW_FRAMES
    fps_options = [] if last_frame else ["--replay-fps", str(FPS), "--window-fps", str(FPS)]
    subprocess.run([
        sys.executable, "-m", "esp32_collector.evaluation", "run",
        "--dataset", "ovo-bench", "--manifest", str(args.manifest),
        "--case-list", str(cases_path), "--pipeline", "window", "--publish-url", args.publish_url,
        *fps_options, "--window-frames", str(window_frames),
        "--replay-mode", args.replay_mode,
        "--max-video-side", str(side), "--output", str(recordings), "--resume",
    ], check=True)
    with recordings.open("rb") as source:
        latest = {record["id"]: record for record in read_records(source)}
    pending = [case_id for case_id in CASE_IDS if latest.get(case_id, {}).get("status") != "completed"]
    if pending:
        raise ValueError(f"{side}px still has incomplete cases in {recordings}: {', '.join(pending)}. "
                         "Run the same command to resume.")

    records = [latest[case_id] for case_id in CASE_IDS]
    expected_options = {"max_video_side": side}
    if not last_frame:
        expected_options["replay_fps"] = FPS
    if args.replay_mode != "realtime":
        expected_options["replay_mode"] = args.replay_mode
    for record in records:
        settings = record["adapter_settings"] or {}
        if (record["replay_options"] != expected_options
                or Path(settings.get("model", "")).name != MODEL
                or settings.get("window_frames") != window_frames
                or settings.get("max_new_tokens") != MAX_NEW_TOKENS
                or (not last_frame and settings.get("fps") != FPS)):
            raise ValueError(f"Unexpected settings for {record['id']} in {recordings}. Use a new --output-dir.")
    report = score_records(records)
    write_json(directory / "report.json", report)
    predictions = report["predictions"]
    transport, = report["transport"]
    measures = {
        ("model", "window_inference"): "inference",
        ("message", "submit_to_return_ms"): "question_to_answer",
        ("message", "capture_to_return_ms"): "last_frame_to_answer",
        ("adapter", "queue_wait_ms"): "model_queue_wait",
        ("replay", "upload_schedule_delay_ms"): "upload_schedule_delay",
    }
    return {
        "max_video_side": side,
        "fps": None if last_frame else FPS,
        "window_frames": window_frames,
        "correct": sum(int(prediction["score"]) for prediction in predictions),
        "answered": sum(bool(prediction["answer"]) for prediction in predictions),
        "questions": len(predictions),
        "accuracy": sum(prediction["score"] for prediction in predictions) / len(predictions),
        "transport": transport,
        "mean_jpeg_bytes": transport["image_payload_bytes"] / transport["frames_sent"],
        "latency_ms": {
            measures[row["stage"], row["name"]]: {key: row[key] for key in ("samples", "p50", "p95")}
            for row in report["telemetry"] if (row["stage"], row["name"]) in measures
        },
    }


def sweep(args):
    cases = {case.id: case for case in load_cases("ovo-bench", args.manifest)}
    for case_id in CASE_IDS:
        if case_id not in cases or not cases[case_id].media.is_file():
            raise ValueError(f"Missing case or video: {case_id}")
    duration = sum(cases[case_id].stop_s - cases[case_id].start_s for case_id in CASE_IDS)
    verify_adapter(args.publish_url)
    last_frame = args.replay_mode == LAST_FRAME_MODE
    window_frames = 1 if last_frame else WINDOW_FRAMES

    args.output_dir.mkdir(parents=True, exist_ok=True)
    with (args.output_dir / ".run.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise ValueError("A sweep is already running in this output directory") from error
        cases_path = args.output_dir / "cases.txt"
        summary_path = args.output_dir / "summary.json"
        config_path = args.output_dir / "sweep.json"
        config = {
            "model": MODEL, "manifest": str(args.manifest), "case_ids": list(CASE_IDS),
            "fps": None if last_frame else FPS, "window_frames": window_frames, "max_new_tokens": MAX_NEW_TOKENS,
            "jpeg_quality": None, "max_video_sides": list(args.sides),
        }
        if args.replay_mode != "realtime":
            config["replay_mode"] = args.replay_mode
        case_text = "\n".join(CASE_IDS) + "\n"
        if cases_path.exists() and cases_path.read_text(encoding="utf-8") != case_text:
            raise ValueError("The case list differs from this sweep. Use a new --output-dir.")
        if config_path.exists():
            if json.loads(config_path.read_text(encoding="utf-8")) != config:
                raise ValueError("The saved sweep settings differ. Use a new --output-dir.")
        elif summary_path.exists():
            raise ValueError("This directory contains a different benchmark summary. Use a new --output-dir.")
        else:
            write_json(config_path, config)
        if not cases_path.exists():
            cases_path.write_text(case_text, encoding="utf-8")
        summary = {}
        if summary_path.exists():
            summary = {row["max_video_side"]: row for row in json.loads(summary_path.read_text(encoding="utf-8"))}
        media = (f"up to {window_frames} frames per question" if args.replay_mode != "realtime"
                 else f"{duration:.2f} s of replay per resolution")
        print(f"{len(CASE_IDS)} questions, {media}. Output: {args.output_dir}", flush=True)
        for side in args.sides:
            sampling = "with the final source frame" if last_frame else f"at {FPS} fps"
            print(f"Starting {side}px longest side {sampling}", flush=True)
            row = run_condition(args, cases_path, side)
            summary[side] = row
            write_json(summary_path, [summary[key] for key in args.sides if key in summary])
            transport = row["transport"]
            if args.replay_mode != "realtime":
                transfer = f"{transport['media_bytes_per_question'] / 1024:.1f} KiB/question"
            else:
                transfer = f"{transport['media_packet_bps'] / 1e6:.3f} Mb/s"
            print(f"{side}px  {row['correct']}/{row['questions']} correct  "
                  f"{transfer}  "
                  f"{transport['adapter_frames_dropped']} frames dropped", flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--manifest", type=Path,
                        default=Path("/media/lc/T7/datasets/ovo-bench/curated_manifest.json"))
    parser.add_argument("--publish-url", default="ws://127.0.0.1:28144/ingest")
    parser.add_argument("--output-dir", type=Path)
    parser.add_argument("--replay-mode", choices=REPLAY_MODES, default="realtime")
    parser.add_argument("--sides", nargs="+", type=int, metavar="PIXELS", help="Longest-side limits to sweep")
    args = parser.parse_args()
    if args.sides is None:
        args.sides = (256, 192, 128, 96) if args.replay_mode == LAST_FRAME_MODE else (256, 384, 512, 640, 768)
    if len(set(args.sides)) != len(args.sides) or min(args.sides) < 1:
        parser.error("--sides must contain distinct positive lengths")
    args.manifest = args.manifest.expanduser().resolve()
    if args.output_dir is None:
        name = "qwen3-vl-8b-ovo-resolution-2fps"
        if args.replay_mode == CHECKPOINT_MODE:
            name += "-checkpoint"
        elif args.replay_mode == LAST_FRAME_MODE:
            name = "qwen3-vl-8b-ovo-last-frame-resolution"
        args.output_dir = ROOT / "logs" / name
    args.output_dir = args.output_dir.expanduser().resolve()
    try:
        sweep(args)
    except (OSError, ValueError, subprocess.CalledProcessError) as error:
        parser.exit(1, f"{error}\n")


if __name__ == "__main__":
    main()
