"""Full-clip STC replay. A=1/1, B=4/1, C=4/4 (recent/history fps)."""
import argparse
import copy
import csv
import fcntl
import hashlib
import io
import json
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from esp32_collector import egostream_adapter as adapter, evaluation_data as data, evaluation_score as score

HOME = Path.home()
REPO = HOME / "EgoStream"
MODEL = HOME / "models/Qwen3-VL-8B-Instruct"
MANIFEST = HOME / "datasets/egostream/hd_epic_full/manifest_5h106.json"
ORDER = MANIFEST.with_name("egostream_option_order.json")
TASKS = data.EGOSTREAM_RECALL_ORDER[:5]
BATCH = 16
RECENT_TICKS = 16   # (query - 4 seconds, query] on a 4 Hz PTS grid


def atomic(path, obj):
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(obj, ensure_ascii=False, indent=2) + "\n")
    tmp.replace(path)


def jobs():
    order = json.loads(ORDER.read_text())
    clips = []
    ids = set()
    for case in data.load_cases("egostream", MANIFEST):
        queries = []
        for (t, prompt), target in zip(case.prompts, case.targets, strict=True):
            if target["task"] not in TASKS:
                continue
            assert order[target["annotation_id"]] == target["options"]
            assert len(set(target["options"])) == 5 and target["id"] not in ids
            ids.add(target["id"])
            queries.append((t, prompt, target))
        clips.append((case.media, queries))
    assert len(clips) == 100 and len(ids) == 530
    assert Counter(k.split(":")[1] for k in ids) == Counter({k:106 for k in TASKS})
    return clips


def load_clip(job):
    """Decode once to compressed RAM. Only expose causal slices to inference."""
    import av
    import cv2
    path, queries = job
    stop = int(queries[-1][0] * 4)
    frames = []
    started = time.monotonic()
    with av.open(str(path)) as src:
        stream = src.streams.video[0]
        stream.codec_context.thread_count = 4
        for frame in src.decode(stream):
            tick = frame.pts * stream.time_base * 4
            if tick > stop:
                break
            if tick != len(frames) or frame.width != frame.height:
                raise ValueError(f"{path}: unexpected frame {tick} at {len(frames)}")
            small = cv2.resize(frame.to_ndarray(format="bgr24"), (256, 256), interpolation=cv2.INTER_AREA)
            ok, jpg = cv2.imencode(".jpg", small, [cv2.IMWRITE_JPEG_QUALITY, 60])
            assert ok
            frames.append(jpg.tobytes())
    # End-of-clip queries can be exactly on the excluded final timestamp.
    if not frames or stop + 1 - len(frames) > 2:
        raise ValueError(f"{path}: need through tick {stop}, found {len(frames)} frames")
    return frames, time.monotonic() - started


def images(frames, ticks):
    from PIL import Image
    return [Image.open(io.BytesIO(frames[i])).convert("RGB") for i in ticks]


def split_ticks(t, n, stride):
    # A tick at t-4 belongs to history, never counted twice.
    stop = int(t * 4) + 1
    cut = max(0, stop - RECENT_TICKS)
    return range(0, min(cut, n), stride), range(cut, min(stop, n))


def replay(runtime, job, frames, stride):
    path, queries = job
    session = runtime.create_session(path.stem)
    results = []
    cursor = 0
    try:
        for t, prompt, target in queries:
            history, recent = split_ticks(t, len(frames), stride)
            # Fixed full batches on master. Commit partial history on a fork
            # so query timing never changes later ingestion or batch boundaries.
            while cursor + BATCH <= len(history):
                session.ingest_frames(images(frames, history[cursor:cursor+BATCH]))
                cursor += BATCH
            view = session
            if cursor < len(history):
                view = copy.copy(session)
                view._cache = copy.deepcopy(session._cache)
                view.ingest_frames(images(frames, history[cursor:]))
            for arm in ("AB" if stride == 4 else "C"):
                tail = [i for i in recent if arm != "A" or i % 4 == 0]
                assert all(t - 4 < i/4 <= t for i in tail)
                assert not history or history[-1]/4 <= t - 4
                # answer() appends only to its private cache copy.
                text, stats = view.answer(prompt, images(frames, tail))
                prediction = score.classify(text, target)
                results.append(dict(arm=arm, id=target["id"], task=target["task"],
                                    query_s=t, delay_s=target["delay_s"], history=len(history),
                                    last_history_tick=history[-1] if history else None,
                                    recent_ticks=tail, expected=target["expected"], text=text,
                                    prediction=prediction, correct=prediction == target["expected"],
                                    cache_tokens=stats["cache_tokens"]))
            del view
    finally:
        session.close()
    return results


def validate(record, job):
    path, queries = job
    assert record["clip"] == path.stem
    rows = record["rows"]
    lookup = {(r["arm"], r["id"]): r for r in rows}
    assert len(lookup) == len(rows) == 3 * len(queries)
    for t, _, q in queries:
        a, b, c = [lookup[k, q["id"]] for k in "ABC"]
        assert a["history"] == b["history"] and b["recent_ticks"] == c["recent_ticks"]
        assert a["recent_ticks"] == [i for i in c["recent_ticks"] if i%4 == 0]
        for r in [a,b,c]:
            assert r["expected"] == q["expected"] and r["query_s"] == t
            h, tail = split_ticks(t, record["frames4"], 1 if r is c else 4)
            assert len(h) == r["history"] and r["recent_ticks"] == [i for i in tail if r is not a or i%4 == 0]
            assert r["correct"] == (r["prediction"] == r["expected"])


def report(base, records):
    rows = [r for d in records for r in d["rows"]]
    print("arm", *TASKS, "unparsed")
    tmp = base / "summary.tmp"
    with tmp.open("w", newline="") as f:
        out = csv.writer(f)
        out.writerow(["arm", "task", "correct", "n", "accuracy", "unparsed"])
        for arm in "ABC":
            group = [r for r in rows if r["arm"] == arm]
            fields = []
            for task in TASKS:
                sub = [r for r in group if r["task"] == task]
                hits, n = sum(r["correct"] for r in sub), len(sub)
                assert n and len({r["id"] for r in sub}) == n
                out.writerow([arm, task, hits, n, hits/n, sum(r["prediction"] is None for r in sub)])
                fields.append(f"{hits}/{n}({hits/n:.1%})")
            print(arm, *fields, sum(r["prediction"] is None for r in group))
    tmp.replace(base / "summary.csv")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--smoke", action="store_true", help="Run the shortest clip in a separate folder")
    args = parser.parse_args()
    base = HOME / "hdepic-abc" / ("smoke" if args.smoke else "full")
    folder = base / "clips"
    folder.mkdir(parents=True, exist_ok=True)
    lock = (base / "lock").open("a")
    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    start = time.monotonic()
    clips = jobs()
    total = sum(q[-1][0] for _,q in clips)
    policy, cfg = adapter.resolve_config_path(REPO, policy="stc", config=None)
    sources = [Path(__file__), MANIFEST, ORDER, cfg, REPO/"prompts/ingestion_prompt.txt",
               REPO/"src/model_operations.py", REPO/"src/stc_pruner.py", REPO/"src/generation_sw.py",
               Path(adapter.__file__), Path(data.__file__), Path(score.__file__)]
    config = dict(model=str(MODEL), mutable=4096, stc=0.5, recent_s=4, batch=BATCH, top_k=1,
                  arms={"A":[1,1],"B":[4,1],"C":[4,4]}, tasks=list(TASKS),
                  hashes={p.name:hashlib.sha256(p.read_bytes()).hexdigest() for p in sources})
    config_path = base / "config.json"
    if config_path.exists() and config != json.loads(config_path.read_text()):
        raise RuntimeError(f"Run configuration changed in {base}")
    atomic(config_path, config)
    if args.smoke:
        clips = [min(clips, key=lambda x:x[1][-1][0])]
    done, todo = [], []
    for job in clips:
        path = folder / (job[0].stem + ".json")
        if path.exists():
            record = json.loads(path.read_text())
            validate(record, job)
            done.append(record)
        else:
            todo.append(job)
    print(f"START {base} full_media_s={total:.1f} resumed={len(done)} remaining={len(todo)}")
    if todo:
        import cv2
        import torch
        cv2.setNumThreads(1)
        torch.set_num_threads(2)
        torch.manual_seed(42)
        runtime = adapter.EgoStreamRuntime(model_path=MODEL, egostream_repo=REPO, policy=policy,
                                           config_path=cfg, mutable_tokens=4096, stc_pruning_ratio=0.5,
                                           max_new_tokens=16, top_k=1)
        print(f"READY model_load_s={time.monotonic()-start:.1f}", runtime.settings())
        t0 = time.monotonic()
        media = 0
        remaining = sum(q[-1][0] for _,q in todo)
        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(load_clip, todo[0])
            for i, job in enumerate(todo):
                frames, decode = future.result()
                if i+1 < len(todo):
                    future = pool.submit(load_clip, todo[i+1])
                name, duration = job[0].stem, job[1][-1][0]
                print(f"CLIP {len(done)+1}/{len(clips)} {name} seconds={duration:.2f} frames={len(frames)} decode={decode:.1f}s")
                t1 = time.monotonic()
                rows = replay(runtime, job, frames, 4)
                t2 = time.monotonic()
                rows.extend(replay(runtime, job, frames, 1))
                t3 = time.monotonic()
                record = dict(clip=name, seconds=duration, frames4=len(frames), frames1=len(frames[::4]),
                              jpeg_bytes4=sum(map(len, frames)), jpeg_bytes1=sum(map(len, frames[::4])),
                              decode_s=decode, ab_s=t2-t1, c_s=t3-t2, rows=rows)
                validate(record, job)
                atomic(folder / (name+".json"), record)
                done.append(record)
                del frames
                media += duration
                elapsed = time.monotonic() - t0
                print(f"DONE {len(done)}/{len(clips)} AB={t2-t1:.1f}s C={t3-t2:.1f}s "
                      f"elapsed={elapsed:.1f}s ETA={(remaining-media)*elapsed/media/3600:.2f}h")
                if args.smoke:
                    print(f"Single-clip extrapolation={(t3-t1)*total/media/3600:.2f}h excluding overlapped decode")
    report(base, done)
    print(f"COMPLETE {len(done)} clips {sum(len(r['rows']) for r in done)} answers {time.monotonic()-start:.1f}s")


if __name__ == "__main__":
    main()
