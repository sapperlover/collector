"""Fixed phase sweep over the cached E0–E6 experiment. Run with collector-egostream Python."""
import argparse
import csv
import fcntl
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import statistics
import time
import zipfile

os.environ.setdefault("HF_HUB_OFFLINE", "1")
os.environ.setdefault("TOKENIZERS_PARALLELISM", "false")
os.environ.setdefault("PYTORCH_CUDA_ALLOC_CONF", "expandable_segments:True")
source = Path(__file__).with_name("run-hdepic-evidence.py")
spec = importlib.util.spec_from_file_location("evidence", source)
ev = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ev)
base = Path.home() / "hdepic-e0-e6/full"
out = base.parent / "phases"
# p2 means two quarters of the sampling period, so E5_p2 is shifted 250 ms.
groups = {s: [r for r in ev.RUNS if r[:2] == s] for s in ev.PERIOD_MS}
groups["E5"].append("E5_p2")
extra = [r for stages in groups.values() for r in stages[1:]]


def check():
    cfg = json.loads((base / "config.json").read_text())
    for path in (source, ev.MANIFEST, ev.ORDER):
        assert hashlib.sha256(path.read_bytes()).hexdigest() == cfg["sha256"][path.name]
    qs = ev.questions()
    assert cfg["n"] == len(qs) == 316 and cfg["model"] == str(ev.MODEL)
    rows = {}
    for run in ev.MAIN:
        with (base / (run + ".jsonl")).open() as f:
            entries = [json.loads(line) for line in f]
        rows[run] = {r["id"]: r for r in entries}
        assert len(entries) == len(qs) and rows[run].keys() == qs.keys()
    for k, (src, lo, hi, _, expected) in qs.items():
        fps = ev.source_rate(src)
        with zipfile.ZipFile(base/"jpeg"/(k+".zip")) as z:
            available = {int(n) for n in z.namelist()}
        for run in ev.MAIN + extra:
            ids = ev.grid(lo, hi, run, fps)
            assert available.issuperset(ids), (k, run)
            if run in rows:
                old = rows[run][k]
                assert old["frame_ids"] == ids and old["expected"] == expected
            elif ids:
                assert ids[-1] < rows["E1"][k]["frame_ids"][-1]
        assert sorted(rows["E5"][k]["frame_ids"] + ev.grid(lo, hi, "E5_p2", fps)) == rows["E6"][k]["frame_ids"]
    print(f"Verified {len(qs)} caches and all phase grids. Extra stages: {extra}")
    return qs, rows


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args()
    start = time.monotonic()
    qs, rows = check()
    if args.check:
        return
    out.mkdir(exist_ok=True)
    lock = (out/"lock").open("a")
    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    config = dict(groups=groups, base=json.loads((base/"config.json").read_text()),
                  script=hashlib.sha256(Path(__file__).read_bytes()).hexdigest())
    meta = out/"config.json"
    if meta.exists() and json.loads(meta.read_text()) != config:
        raise RuntimeError("Experiment configuration changed")
    ev.atomic(meta, config)
    predictor = None
    summary = {}
    for run in ev.MAIN + extra:
        if run in extra:
            file = out/(run+".jsonl")
            current = ev.load_records(file)
            with file.open("a", buffering=1) as f:
                for k, (src, lo, hi, prompt, expected) in qs.items():
                    if k in current:
                        continue
                    fps = ev.source_rate(src)
                    ids = ev.grid(lo, hi, run, fps)
                    same = next((s for s in rows if rows[s][k]["frame_ids"] == ids), None)
                    if same:
                        text = rows[same][k]["text"]
                    else:
                        if predictor is None:
                            import torch
                            torch.set_num_threads(2)
                            predictor = ev.load_predictor()
                        text = predictor(ev.read_frames(base/"jpeg"/(k+".zip"), ids), prompt)
                    answer = ev.parse(text)
                    row = dict(id=k, stage=run, offset_ms=int(run[-1])*ev.PERIOD_MS[run[:2]]//4,
                               video=src.stem, source_fps=fps, start_ms=lo, end_ms=hi,
                               frame_ids=ids, n_frames=len(ids), text=text, answer=answer,
                               correct=answer==expected, expected=expected, reused=same)
                    print(json.dumps(row, ensure_ascii=False), file=f)
                    current[k] = row
                    if len(current)%50 == 0:
                        print(run, len(current), "/", len(qs))
            assert current.keys() == qs.keys()
            rows[run] = current
        recs = list(rows[run].values())
        summary[run] = dict(n=len(recs), accuracy=statistics.mean(r["correct"] for r in recs),
                            empty=sum(not r["frame_ids"] for r in recs),
                            unparsed=sum(r["answer"] is None for r in recs))
        print(run, summary[run])
        ev.atomic(out/"by_stage.json", summary)
    means = {k: {s:statistics.mean(rows[r][k]["correct"] for r in stages)
                 for s, stages in groups.items()} for k in qs}
    with (out/"paired316.csv").open("w", newline="") as f:
        writer = csv.writer(f)
        writer.writerow(["id", *groups])
        for k, scores in means.items():
            writer.writerow([k, *scores.values()])
    result = {f"{1000/ev.PERIOD_MS[s]:g} fps":dict(
        offsets_ms=[0]+[int(r[-1])*ev.PERIOD_MS[s]//4 for r in stages[1:]],
        aligned_pct=round(100*summary[s]["accuracy"], 3),
        phase_mean_pct=round(100*statistics.mean(a[s] for a in means.values()), 3)
    ) for s, stages in groups.items()}
    ev.atomic(out/"summary.json", result)
    print(json.dumps(result, indent=2))
    print(f"FINISHED {time.monotonic()-start:.1f}s")


if __name__ == "__main__":
    main()
