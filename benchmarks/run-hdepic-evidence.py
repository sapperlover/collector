#!/usr/bin/env python3
"""EgoStream HD-EPIC E0..E6. Run with the collector-egostream Python environment."""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
import fcntl
import hashlib
import io
import json
from pathlib import Path
import re
import statistics
import sys
import time
import zipfile

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
HOME = Path.home()
DATA = HOME / "datasets/egostream"
MODEL = HOME / "models/Qwen3-VL-8B-Instruct"
MANIFEST = DATA / "hd_epic_full/manifest_all316.json"
ORDER = MANIFEST.with_name("egostream_option_order.json")
# End-aligned grid. Each extra phase shifts sampling back by a quarter period.
PERIOD_MS = {"E2": 4000, "E3": 2000, "E4": 1000, "E5": 500, "E6": 250}
MAIN = ["E0", "E1", *PERIOD_MS]
RUNS = MAIN + [f"{e}_p{p}" for e in ("E2", "E3", "E4") for p in (1, 2, 3)]


def atomic(path, obj):
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(obj, ensure_ascii=False, indent=2) + "\n")
    tmp.replace(path)


def questions():
    order = json.loads(ORDER.read_text())
    result = {}
    for q in json.loads(MANIFEST.read_text()):
        key = str(q["annotation_id"])
        video, offset, stop = q["video_id"].split("_")
        window = q["absolute_moments"]["M1"]["Moment_timespan"]
        assert q["absolute_question_times"]["instant_recall"] == window["end_second"]
        start, end = [round(window[k]*1000) for k in ("start_second", "end_second")]
        file = MANIFEST.parent / "videos/HD-EPIC" / (q["video_id"] + ".mp4")
        # A few instant queries are after the nominal clip ends. Use raw media
        # only for those windows, never beyond the annotated instant query.
        if end > round((float(stop)-float(offset))*1000):
            file = DATA / "raw_videos" / video[:3] / (video + ".mp4")
            start += round(float(offset)*1000)
            end += round(float(offset)*1000)
        assert file.is_file() and key not in result and 0 <= start < end, (key, file)
        opts = order[key]
        correct = q["correct_answer"].strip()
        assert len(set(opts)) == len(opts) == 5 and correct in opts
        choices = "\n".join(f"{letter}. {text}" for letter, text in zip("ABCDE", opts))
        prompt = f"Question: {q['question'].strip()}\nOptions:\n{choices}\nOnly give the best option's letter directly."
        result[key] = (file, start, end, prompt, "ABCDE"[opts.index(correct)])
    assert len(result) == 316
    return result


def source_rate(file):
    return 4 if file.parent.name == "HD-EPIC" else 30


def grid(start, end, run, fps):
    if run == "E0":
        return []
    period = PERIOD_MS.get(run[:2])
    if not period:
        return [end * fps // 1000]
    phase = int(run[-1]) if "_p" in run else 0
    ticks = range(end - phase * period // 4, start - 1, -period)
    return [t*fps//1000 for t in reversed(ticks) if (t*fps//1000)*1000 >= start*fps]


def prepare(path, file, start, end):
    """Seek to the evidence and cache only the 4 Hz samples, once per question."""
    import av
    import cv2
    fps = source_rate(file)
    wanted = set(grid(start, end, "E6", fps))
    assert all(wanted.issuperset(grid(start, end, r, fps)) for r in RUNS)
    first, last = min(wanted), max(wanted)
    assert first*1000 >= start*fps and last*1000 <= end*fps
    tmp = path.with_suffix(".part")
    with av.open(str(file)) as src, zipfile.ZipFile(tmp, "w") as archive:
        stream = src.streams.video[0]
        assert stream.average_rate == fps and stream.start_time == 0, file
        stream.codec_context.thread_count = 3
        src.seek(int(first / (fps*stream.time_base)), stream=stream, backward=True)
        for frame in src.decode(stream):
            pos = frame.pts * stream.time_base * fps
            i = round(pos)
            assert abs(pos-i) < 0.001, (file, pos)
            if i > last:
                break
            if i not in wanted:
                continue
            assert frame.width == frame.height
            img = cv2.resize(frame.to_ndarray(format="bgr24"), (256, 256), interpolation=cv2.INTER_AREA)
            ok, jpg = cv2.imencode(".jpg", img, [cv2.IMWRITE_JPEG_QUALITY, 60])
            assert ok
            archive.writestr(str(i), jpg.tobytes())
            wanted.remove(i)
            if not wanted:
                break
        if wanted:
            raise RuntimeError(f"{file}: missing frames {sorted(wanted)}")
    tmp.replace(path)


def read_frames(path, ids):
    from PIL import Image
    if not ids:
        return []
    with zipfile.ZipFile(path) as archive:
        return [Image.open(io.BytesIO(archive.read(str(i)))).convert("RGB") for i in ids]


def parse(text):
    m = re.fullmatch(r"[\s*(]*([A-E])[\s.)*。]*", text.upper())
    return m[1] if m else None


def load_records(path):
    if not path.exists():
        return {}
    # Recover only a partially written final line after interruption.
    raw = path.read_bytes()
    if not raw.endswith(b"\n"):
        with path.open("r+b") as f:
            f.truncate(raw.rfind(b"\n") + 1)
    with path.open() as f:
        return {r["id"]: r for r in map(json.loads, f)}


def load_predictor():
    import torch
    from esp32_collector.qwen_window import load_checkpoint
    model, processor, device = load_checkpoint(MODEL, device="cuda:0")

    @torch.inference_mode()
    def predict(images, question):
        content = [{"type": "image", "image": im} for im in images]
        content.append({"type": "text", "text": question})
        prompt = processor.apply_chat_template(
            [{"role": "user", "content": content}], tokenize=False,
            add_generation_prompt=True, add_vision_id=True,
        )
        inputs = processor(text=[prompt], images=images or None, return_tensors="pt").to(device)
        output = model.generate(**inputs, max_new_tokens=8, do_sample=False, num_beams=1,
                                temperature=1.0, top_p=1.0, top_k=50)
        return processor.decode(output[0, inputs["input_ids"].shape[1]:], skip_special_tokens=True).strip()
    return predict


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, default=HOME/"hdepic-e0-e6")
    parser.add_argument("--smoke", action="store_true", help="Test typical, shortest and longest windows separately")
    parser.add_argument("--phases", action="store_true", help="Append 3 offsets for E2/E3/E4")
    args = parser.parse_args()
    stages = RUNS if args.phases else MAIN
    base = args.out / ("smoke_greedy" if args.smoke else "full")
    cache = base/"jpeg"
    cache.mkdir(parents=True, exist_ok=True)
    lock = (base/"lock").open("a")
    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    started = time.monotonic()
    qs = questions()
    if args.smoke:
        qs = {k: qs[k] for k in ("1501", "1775", "1915", "1936", "1591", "1605")}
    config = {"model": str(MODEL), "runs": RUNS, "n": len(qs), "fps_max": 4,
              "sha256": {p.name: hashlib.sha256(p.read_bytes()).hexdigest()
                         for p in (Path(__file__), MANIFEST, ORDER)}}
    cfg = base/"config.json"
    if cfg.exists() and json.loads(cfg.read_text()) != config:
        raise RuntimeError("Configuration changed. Choose a new --out directory.")
    atomic(cfg, config)
    records = {r:load_records(base/(r+".jsonl")) for r in stages}
    print(f"START {len(qs)} questions, {len(stages)} stages, {base}", flush=True)
    import cv2
    import torch
    torch.set_num_threads(2)
    cv2.setNumThreads(1)
    if any(len(v)<len(qs) for v in records.values()):
        predict = load_predictor()
        print(f"Model loaded in {time.monotonic()-started:.1f}s", flush=True)
    summary = {}
    for run in stages:
        rows = records[run]
        now = time.monotonic()
        with (base/(run+".jsonl")).open("a", buffering=1) as out, ThreadPoolExecutor(3) as pool:
            pending = {}
            if run == "E1":
                for key, (src, lo, hi, _, _) in qs.items():
                    dest = cache/(key+".zip")
                    if key not in rows and not dest.exists():
                        pending[key] = pool.submit(prepare, dest, src, lo, hi)
            for k, (file, start, end, prompt, expected) in qs.items():
                if k in rows:
                    continue
                t0 = time.monotonic()
                fps = source_rate(file)
                ids = grid(start, end, run, fps)
                z = cache/(k+".zip")
                if k in pending:
                    pending[k].result()
                elif ids and not z.exists():
                    prepare(z, file, start, end)
                t1 = time.monotonic()
                # Identical samples for a phase can reuse the deterministic prediction.
                same = next((r for r in RUNS[:RUNS.index(run)] if records[r][k]["frame_ids"] == ids), None)
                if same:
                    text = records[same][k]["text"]
                else:
                    text = predict(read_frames(z, ids), prompt)
                answer = parse(text)
                row = dict(id=k, stage=run, video=file.stem, source_fps=fps, start_ms=start, end_ms=end,
                           frame_ids=ids, n_frames=len(ids), text=text, answer=answer,
                           expected=expected, correct=answer==expected, reused=same,
                           prep_wait_s=round(t1-t0,4), inference_s=round(time.monotonic()-t1,4))
                print(json.dumps(row,ensure_ascii=False),file=out)
                rows[k] = row
                if args.smoke or len(rows)%25==0:
                    print(f"{run} {len(rows)}/{len(qs)} id={k} n={len(ids)} prep={row['prep_wait_s']} infer={row['inference_s']} answer={answer}",flush=True)
        assert set(rows)==set(qs)
        summary[run] = dict(n=len(rows), accuracy=statistics.mean(r["correct"] for r in rows.values()),
                            unparsed=sum(r["answer"] is None for r in rows.values()),
                            empty=sum(r["n_frames"]==0 for r in rows.values()),
                            frames=sum(r["n_frames"] for r in rows.values()))
        atomic(base/("summary_phases.json" if args.phases else "summary.json"),summary)
        print(f"DONE {run} {time.monotonic()-now:.1f}s {summary[run]}",flush=True)
    for r in (("E2","E3","E4") if args.phases else ()):
        summary[r+"_phase_mean"] = statistics.mean(summary[s]["accuracy"] for s in RUNS if s[:2]==r)
    atomic(base/("summary_phases.json" if args.phases else "summary.json"),summary)
    print(f"FINISHED {time.monotonic()-started:.1f}s peak_GiB={torch.cuda.max_memory_allocated()/2**30:.2f}",flush=True)


if __name__ == "__main__":
    main()
