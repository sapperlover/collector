#!/usr/bin/env python3
"""Run OVO-Bench information-supply sweeps (quality, time span, frame density).

Three orthogonal slices on the 9-task RT+BW manifest (rt_bw_10g_manifest.json):
  1. quality : fixed checkpoint 4f @ 1 fps, sweep --max-video-side and --jpeg-quality
  2. span    : fixed N=8 frames (plus last-frame W=0s), sweep time span W (4s..32s & full-prefix uniform)
  3. fps     : fixed physical window W=8s (N = W*fps + 1), sweep FPS (0.25..2.0 fps)

Each condition writes into its own subdirectory with --resume and generates
summary.json, summary.csv, and summary.md across all completed runs.
"""

from __future__ import annotations

import argparse
import csv
from dataclasses import dataclass
import fcntl
import json
from pathlib import Path
import subprocess
import sys
from urllib.parse import urlsplit
from urllib.request import urlopen


ROOT = Path(__file__).resolve().parents[1]
DEFAULT_MANIFEST = Path("/media/lc/T7/datasets/ovo-bench/rt_bw_10g_manifest.json")
DEFAULT_PUBLISH_URL = "ws://127.0.0.1:28144/ingest"
DEFAULT_OUTPUT_DIR = ROOT / "logs" / "ovo950-supply-sweep"

RT_TASKS = ("OCR", "ACR", "ATR", "STU", "FPD", "OJR")
BW_TASKS = ("EPM", "ASI", "HLD")
ALL_TASKS = RT_TASKS + BW_TASKS


@dataclass(frozen=True)
class Condition:
    slice_name: str
    name: str
    replay_mode: str
    window_frames: int
    replay_fps: float | None
    window_fps: float | None
    max_video_side: int | None
    jpeg_quality: int | None
    note: str = ""


def build_conditions(*, span_side: int, span_quality: int, fps_side: int, fps_quality: int) -> list[Condition]:
    conditions: list[Condition] = []

    # Slice 1: Quality (resolution & JPEG quality) at SimpleStream anchor (checkpoint 4f @ 1 fps)
    for side in (96, 128, 192, 256, 384, 512):
        conditions.append(Condition(
            slice_name="quality",
            name=f"q-side{side}-q60",
            replay_mode="checkpoint",
            window_frames=4,
            replay_fps=1.0,
            window_fps=1.0,
            max_video_side=side,
            jpeg_quality=60,
            note=f"4f@1fps, max_side={side}, Q60",
        ))
    conditions.append(Condition(
        slice_name="quality",
        name="q-native-q85",
        replay_mode="checkpoint",
        window_frames=4,
        replay_fps=1.0,
        window_fps=1.0,
        max_video_side=None,
        jpeg_quality=85,
        note="4f@1fps, native resolution, Q85 (spatial upper bound)",
    ))
    for quality in (20, 40, 85):
        conditions.append(Condition(
            slice_name="quality",
            name=f"q-side256-q{quality}",
            replay_mode="checkpoint",
            window_frames=4,
            replay_fps=1.0,
            window_fps=1.0,
            max_video_side=256,
            jpeg_quality=quality,
            note=f"4f@1fps, max_side=256, Q{quality} (compression Pareto)",
        ))

    # Slice 2: Time span W at fixed N=8 frames (plus W=0s last-frame)
    conditions.append(Condition(
        slice_name="span",
        name="span-W0-last1f",
        replay_mode="last-frame",
        window_frames=1,
        replay_fps=None,
        window_fps=None,
        max_video_side=span_side,
        jpeg_quality=span_quality,
        note=f"W=0s (1f), side={span_side}, Q{span_quality}",
    ))
    for w_label, fps in (("W4", 2.0), ("W8", 1.0), ("W16", 0.5), ("W32", 0.25)):
        fps_tag = str(fps).rstrip("0").rstrip(".")
        conditions.append(Condition(
            slice_name="span",
            name=f"span-{w_label}-8f-{fps_tag}fps",
            replay_mode="checkpoint",
            window_frames=8,
            replay_fps=fps,
            window_fps=fps,
            max_video_side=span_side,
            jpeg_quality=span_quality,
            note=f"8f@{fps_tag}fps (~{w_label}), side={span_side}, Q{span_quality}",
        ))
    # Full prefix [0, realtime] uniform sampling (keeps start & realtime endpoints, no --uniform-interior).
    conditions.append(Condition(
        slice_name="span",
        name="span-full-uniform8f",
        replay_mode="uniform",
        window_frames=8,
        replay_fps=None,
        window_fps=60.0,
        max_video_side=span_side,
        jpeg_quality=span_quality,
        note=f"Full prefix [0,t] uniform 8f, side={span_side}, Q{span_quality}",
    ))

    # Slice 3: Frame density (FPS) at fixed physical window W=8s (N = W*fps + 1)
    for fps, frames in ((0.25, 3), (0.5, 5), (1.0, 9), (2.0, 17)):
        fps_tag = str(fps).rstrip("0").rstrip(".")
        conditions.append(Condition(
            slice_name="fps",
            name=f"fps-W8-{fps_tag}fps-{frames}f",
            replay_mode="checkpoint",
            window_frames=frames,
            replay_fps=fps,
            window_fps=fps,
            max_video_side=fps_side,
            jpeg_quality=fps_quality,
            note=f"W=8s, {fps_tag}fps ({frames}f), side={fps_side}, Q{fps_quality}",
        ))

    return conditions


def verify_adapter(publish_url: str) -> dict:
    endpoint = urlsplit(publish_url)
    if endpoint.scheme not in ("ws", "wss") or not endpoint.hostname:
        raise ValueError("--publish-url must be a WebSocket URL")
    health_url = endpoint._replace(
        scheme="https" if endpoint.scheme == "wss" else "http",
        path=endpoint.path.rsplit("/", 1)[0] + "/health",
        fragment="",
    ).geturl()
    with urlopen(health_url, timeout=5) as response:
        health = json.load(response)
    if not health.get("ready") or health.get("mode") != "recent-window":
        raise ValueError(f"Window adapter not ready at {health_url}: {health}")
    if health.get("connected"):
        raise ValueError("Window adapter is currently busy; finish the active run first.")
    return health


def build_eval_command(cond: Condition, args: argparse.Namespace, records_path: Path) -> list[str]:
    cmd = [
        sys.executable, "-m", "esp32_collector.evaluation", "run",
        "--dataset", "ovo-bench",
        "--manifest", str(args.manifest),
        "--pipeline", "window",
        "--publish-url", args.publish_url,
        "--replay-mode", cond.replay_mode,
        "--window-frames", str(cond.window_frames),
        "--settle-seconds", str(args.settle_seconds),
        "--output", str(records_path),
        "--resume",
    ]
    if cond.replay_fps is not None:
        cmd += ["--replay-fps", str(cond.replay_fps)]
    if cond.window_fps is not None:
        cmd += ["--window-fps", str(cond.window_fps)]
    if cond.max_video_side is not None:
        cmd += ["--max-video-side", str(cond.max_video_side)]
    if cond.jpeg_quality is not None:
        cmd += ["--jpeg-quality", str(cond.jpeg_quality)]
    if args.limit is not None:
        cmd += ["--limit", str(args.limit)]
    return cmd


def build_score_command(records_path: Path, report_path: Path) -> list[str]:
    return [
        sys.executable, "-m", "esp32_collector.evaluation", "score",
        str(records_path), "--output", str(report_path),
    ]


def summarize_report(cond: Condition, report_path: Path) -> dict | None:
    if not report_path.is_file():
        return None
    report = json.loads(report_path.read_text(encoding="utf-8"))
    by_task = {row["task"]: row for row in report.get("quality", [])}
    task_acc: dict[str, float | None] = {}
    for task in ALL_TASKS:
        row = by_task.get(task)
        task_acc[task] = round(row["accuracy"] * 100.0, 2) if row else None

    rt_vals = [task_acc[t] for t in RT_TASKS if task_acc[t] is not None]
    bw_vals = [task_acc[t] for t in BW_TASKS if task_acc[t] is not None]
    rt_avg = round(sum(rt_vals) / len(rt_vals), 2) if rt_vals else None
    bw_avg = round(sum(bw_vals) / len(bw_vals), 2) if bw_vals else None
    overall = round((rt_avg + bw_avg) / 2.0, 2) if (rt_avg is not None and bw_avg is not None) else None

    transport = (report.get("transport") or [{}])[0]
    media_bytes = transport.get("media_bytes_per_question")
    kb_per_q = round(media_bytes / 1024.0, 1) if media_bytes is not None else None

    inf_p50 = None
    for tel in report.get("telemetry", []):
        if tel.get("stage") == "model" and tel.get("name") == "window_inference":
            inf_p50 = round(tel["p50"], 1)
            break

    status = report.get("case_status", {})
    return {
        "slice": cond.slice_name,
        "name": cond.name,
        "replay_mode": cond.replay_mode,
        "frames": cond.window_frames,
        "fps": cond.replay_fps if cond.replay_fps is not None else "-",
        "max_side": cond.max_video_side if cond.max_video_side is not None else "native",
        "jpeg_q": cond.jpeg_quality if cond.jpeg_quality is not None else "-",
        "completed": status.get("completed", 0),
        "failed": status.get("failed", 0),
        "kb_per_q": kb_per_q,
        "inf_p50_ms": inf_p50,
        **task_acc,
        "RT_Avg": rt_avg,
        "BW_Avg": bw_avg,
        "Overall": overall,
    }


def write_summaries(output_dir: Path, all_conditions: list[Condition]) -> None:
    rows = []
    for cond in all_conditions:
        row = summarize_report(cond, output_dir / cond.name / "report.json")
        if row is not None:
            rows.append(row)

    (output_dir / "summary.json").write_text(
        json.dumps(rows, indent=2, ensure_ascii=False) + "\n", encoding="utf-8",
    )

    if not rows:
        return

    fields = [
        "slice", "name", "replay_mode", "frames", "fps", "max_side", "jpeg_q",
        "completed", "failed", "kb_per_q", "inf_p50_ms",
        *RT_TASKS, "RT_Avg", *BW_TASKS, "BW_Avg", "Overall",
    ]
    with (output_dir / "summary.csv").open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=fields)
        writer.writeheader()
        writer.writerows(rows)

    md_cols = [
        "slice", "name", "kb_per_q", "completed",
        *RT_TASKS, "RT_Avg", *BW_TASKS, "BW_Avg", "Overall",
    ]
    lines = [
        "| " + " | ".join(md_cols) + " |",
        "| " + " | ".join("---" for _ in md_cols) + " |",
    ]
    for row in rows:
        vals = ["-" if row[c] is None else str(row[c]) for c in md_cols]
        lines.append("| " + " | ".join(vals) + " |")
    (output_dir / "summary.md").write_text("\n".join(lines) + "\n", encoding="utf-8")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--manifest", type=Path, default=DEFAULT_MANIFEST)
    parser.add_argument("--publish-url", default=DEFAULT_PUBLISH_URL)
    parser.add_argument("--output-dir", type=Path, default=DEFAULT_OUTPUT_DIR)
    parser.add_argument(
        "--slices", nargs="+", choices=("quality", "span", "fps"), default=("quality", "span", "fps"),
        help="Which experimental slices to execute (default: quality span fps)",
    )
    parser.add_argument("--only", nargs="+", help="Run only specific condition names")
    parser.add_argument("--span-side", type=int, default=512, help="Max video side for span slice (default: 512)")
    parser.add_argument("--span-quality", type=int, default=60, help="JPEG quality for span slice (default: 60)")
    parser.add_argument("--fps-side", type=int, default=512, help="Max video side for fps slice (default: 512)")
    parser.add_argument("--fps-quality", type=int, default=60, help="JPEG quality for fps slice (default: 60)")
    parser.add_argument("--settle-seconds", type=float, default=120.0)
    parser.add_argument("--limit", type=int, help="Optional case limit for smoke testing")
    parser.add_argument("--score-only", action="store_true", help="Re-score existing records and rebuild summary")
    parser.add_argument("--dry-run", action="store_true", help="Print planned commands without running")
    args = parser.parse_args()

    args.manifest = args.manifest.expanduser().resolve()
    args.output_dir = args.output_dir.expanduser().resolve()

    all_conditions = build_conditions(
        span_side=args.span_side,
        span_quality=args.span_quality,
        fps_side=args.fps_side,
        fps_quality=args.fps_quality,
    )
    selected = [c for c in all_conditions if c.slice_name in args.slices]
    if args.only:
        only_set = set(args.only)
        unknown = only_set - {c.name for c in all_conditions}
        if unknown:
            parser.error(f"Unknown condition(s): {', '.join(sorted(unknown))}")
        selected = [c for c in all_conditions if c.name in only_set]

    if args.dry_run:
        for idx, cond in enumerate(selected, 1):
            run_dir = args.output_dir / cond.name
            cmd = build_eval_command(cond, args, run_dir / "records.jsonl")
            print(f"[{idx:02d}/{len(selected):02d}] ({cond.slice_name}) {cond.name}  # {cond.note}")
            print("  " + " ".join(cmd))
        return

    if not args.manifest.is_file():
        parser.error(f"Manifest not found: {args.manifest}")

    args.output_dir.mkdir(parents=True, exist_ok=True)
    with (args.output_dir / ".run.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            parser.exit(1, f"Another sweep is already running in {args.output_dir}\n")

        if not args.score_only:
            health = verify_adapter(args.publish_url)
            model_name = Path(health.get("settings", {}).get("model", "")).name
            print(f"Adapter ready: model={model_name}, url={args.publish_url}", flush=True)

        for idx, cond in enumerate(selected, 1):
            run_dir = args.output_dir / cond.name
            run_dir.mkdir(parents=True, exist_ok=True)
            records_path = run_dir / "records.jsonl"
            report_path = run_dir / "report.json"

            print(f"\n[{idx:02d}/{len(selected):02d}] {cond.slice_name} / {cond.name} ({cond.note})", flush=True)
            if not args.score_only:
                subprocess.run(build_eval_command(cond, args, records_path), check=True)
            if records_path.is_file():
                subprocess.run(build_score_command(records_path, report_path), check=True)
                write_summaries(args.output_dir, all_conditions)
                row = summarize_report(cond, report_path)
                if row:
                    print(
                        f"  => RT={row['RT_Avg']}%  BW={row['BW_Avg']}%  Overall={row['Overall']}%  "
                        f"KB/q={row['kb_per_q']}  completed={row['completed']} failed={row['failed']}",
                        flush=True,
                    )

        write_summaries(args.output_dir, all_conditions)
        print(f"\nSummaries written to {args.output_dir}/summary.{{json,csv,md}}", flush=True)


if __name__ == "__main__":
    main()
