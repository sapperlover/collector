#!/usr/bin/env python3
"""Complete the cached evidence sweep and compare pre/mid/post inputs on raw videos."""
from __future__ import annotations

import argparse
import csv
import fcntl
import hashlib
import importlib.util
import itertools
import json
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import statistics
import time
import zipfile

HERE = Path(__file__).resolve().parent
MATCHES = HERE / "hdepic-action-times.csv"
spec = importlib.util.spec_from_file_location("phase_v1", HERE / "run-hdepic-phases.py")
old = importlib.util.module_from_spec(spec)
spec.loader.exec_module(old)
ev = old.ev
RATES = (0.25, 0.5, 1, 2, 4)
SECTIONS = ("phase", "action182", "offline316")
QUICK = list(itertools.product((1, 4), repeat=3))


def recording_phases(ann):
    """Assign one balanced, repeatable 1 Hz offset per recording, independent of labels."""
    vids = {q["video_id"].split("_")[0] for q in ann.values()}
    order = sorted(vids, key=lambda vid: hashlib.sha256(("epic14-v1/" + vid).encode()).digest())
    return {vid: i % 4 for i, vid in enumerate(order)}


# A zero in a policy masks the entire section, even if its grid has samples.
POLICIES = (
    [(0, 0, 0)]
    + [
        tuple(rate * on for on in mask)
        for rate in RATES
        for mask in itertools.product((0, 1), repeat=3)
        if any(mask)
    ]
    + [tuple(high if i == j else 1 for i in range(3)) for high in (2, 4) for j in range(3)]
)


def read_matches():
    with MATCHES.open() as f:
        rows = {r["id"]: r for r in csv.DictReader(f)}
    assert len(rows) == 182
    return rows


def write_csv(path, rows):
    tmp = path.with_suffix(".tmp")
    with tmp.open("w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=list(rows[0]))
        w.writeheader()
        w.writerows(rows)
    tmp.replace(path)


def raw_window(q, match, section):
    """Integer milliseconds relative to the original recording; intervals are [start,end)."""
    vid, offset, _ = q["video_id"].split("_")
    start = round(float(offset) * 1000)
    m = q["absolute_moments"]["M1"]["Moment_timespan"]
    a = start + round(m["start_second"] * 1000)
    query = start + round(q["absolute_question_times"]["instant_recall"] * 1000)
    assert query == start + round(m["end_second"] * 1000)
    if section == "action182":
        assert match["action_id"].startswith(vid + "-")
        assert a == start + int(match["start_ms"])
        b = start + int(match["end_ms"])
        assert b + 2000 == query
    else:
        assert section == "offline316"
        b = query
    assert a >= 2000 and a < b
    return vid, (a - 2000, a, b, b + 2000), query


def split_raw(bounds, frame_count):
    """A single clock per recording, independent of questions. Mid does not reset phase."""
    parts = [[], [], []]
    lo, a, b, hi = bounds
    for tick in range(lo // 250, (hi + 249) // 250 + 1):
        frame = tick * 30 // 4
        pts = frame * 1000
        if frame < frame_count and lo * 30 <= pts < hi * 30:
            part = 0 if pts < a * 30 else 1 if pts < b * 30 else 2
            parts[part].append((tick, frame))
    return parts


def segment_trials(parts, recording_phase=None):
    for policy in POLICIES if recording_phase is None else QUICK:
        steps = [int(4 / rate) if rate else 0 for rate in policy]
        for phase in (
            range(max(steps) or 1) if recording_phase is None else [recording_phase % max(steps)]
        ):
            ids = tuple(
                tuple(frame for tick, frame in part if step and tick % step == phase % step)
                for part, step in zip(parts, steps)
            )
            yield policy, phase, ids


def phase_trials(frames):
    """Index the original end-aligned grid backwards. Offset 0 is the old aligned result."""
    for rate in RATES:
        stride = int(4 / rate)
        for phase in range(stride):
            yield (0, rate, 0), phase, ((), tuple(frames[::-1][phase::stride][::-1]), ())


def raw_images(path, wanted):
    import av
    import cv2
    from PIL import Image
    import io

    found = {}
    with av.open(str(path)) as src:
        stream = src.streams.video[0]
        assert stream.start_time == 0 and stream.average_rate == 30
        stream.codec_context.thread_count = 3
        src.seek(int(min(wanted) / (30 * stream.time_base)), stream=stream, backward=True)
        for f in src.decode(stream):
            pos = f.pts * stream.time_base * 30
            n = round(pos)
            assert abs(pos - n) < 0.001
            if n > max(wanted):
                break
            if n not in wanted:
                continue
            assert f.width == f.height
            img = cv2.resize(f.to_ndarray(format="bgr24"), (256, 256), interpolation=cv2.INTER_AREA)
            ok, jpg = cv2.imencode(".jpg", img, [cv2.IMWRITE_JPEG_QUALITY, 60])
            assert ok
            found[n] = Image.open(io.BytesIO(jpg.tobytes())).convert("RGB")
            if len(found) == len(wanted):
                break
    if set(found) != wanted:
        raise RuntimeError(f"{path}: missing {wanted-set(found)}")
    return found


def old_results():
    config = json.loads((old.out / "config.json").read_text())
    assert config["base"] == json.loads((old.base / "config.json").read_text())
    assert config["script"] == hashlib.sha256(Path(old.__file__).read_bytes()).hexdigest()
    assert config["groups"] == old.groups
    for p in (old.source, ev.MANIFEST, ev.ORDER):
        assert config["base"]["sha256"][p.name] == hashlib.sha256(p.read_bytes()).hexdigest()
    qs = ev.questions()
    assert config["base"]["model"] == str(ev.MODEL)
    records = {}
    for run in ev.MAIN + old.extra:
        directory = old.base if run in ev.MAIN else old.out
        with (directory / (run + ".jsonl")).open() as f:
            data = [json.loads(line) for line in f]
        records[run] = {r["id"]: r for r in data}
        assert len(data) == len(qs) and records[run].keys() == qs.keys()
        for k, (src, lo, hi, _, expected) in qs.items():
            r = records[run][k]
            assert r["expected"] == expected and r["correct"] == (r["answer"] == expected)
            assert r["frame_ids"] == ev.grid(lo, hi, run, ev.source_rate(src))
    return qs, records


def cached_answers(records, k):
    frame_ids = records["E6"][k]["frame_ids"]
    cache = {}
    for run, data in records.items():
        row = data[k]
        key = tuple(row["frame_ids"])
        if run[:2] in ev.PERIOD_MS:
            step = ev.PERIOD_MS[run[:2]] // 250
            phase = int(run[-1]) * step // 4 if "_p" in run else 0
            assert key == tuple(frame_ids[::-1][phase::step][::-1])
        if key in cache:
            assert cache[key][0] == row["text"]
        cache[key] = (row["text"], run)
    return cache


def info_for_trial(ids, meta):
    fps, a, b = meta
    return sum(a * fps <= n * 1000 < b * fps for n in ids) if a is not None else None


def plan(section, k, q, match, records, lengths, phases=None):
    oldrow = records["E6"][k]
    if section == "phase":
        frames = oldrow["frame_ids"]
        src = old.base / "jpeg" / (k + ".zip")
        with zipfile.ZipFile(src) as z:
            assert set(frames) == set(map(int, z.namelist()))
        offset = 0 if oldrow["source_fps"] == 4 else round(float(q["video_id"].split("_")[1]) * 1000)
        bounds = [oldrow["start_ms"], oldrow["end_ms"]]
        trials = list(phase_trials(frames))
        cache = cached_answers(records, k)
        fps, query = oldrow["source_fps"], bounds[-1]
        assert max(frames) * 1000 <= query * fps
        clipped = False
    else:
        vid, bounds, query = raw_window(q, match, section)
        src = ev.DATA / "raw_videos" / vid[:3] / (vid + ".mp4")
        assert src.is_file()
        if vid not in lengths:
            import av

            with av.open(str(src)) as f:
                stream = f.streams.video[0]
                assert stream.average_rate == 30 and stream.start_time == 0 and stream.frames > 0
                lengths[vid] = stream.frames
        parts = split_raw(bounds, lengths[vid])
        trials = list(segment_trials(parts, phases[vid] if phases is not None else None))
        cache = {(): (records["E0"][k]["text"], "E0")}
        fps, offset = 30, round(float(q["video_id"].split("_")[1]) * 1000)
        clipped = bounds[-1] * 30 > lengths[vid] * 1000
        if section == "action182":
            assert all(n * 1000 < query * 30 for part in parts for _, n in part)
    action = (
        (fps, int(match["start_ms"]) + offset, int(match["end_ms"]) + offset)
        if match
        else (fps, None, None)
    )
    meta = dict(
        id=k,
        source=src.name,
        fps=fps,
        bounds_ms=bounds,
        instant_ms=query,
        truncated_post=clipped,
        short=(action[2] - action[1] < 1000 if match else None),
    )
    return src, trials, cache, meta, action


def run_question(plan_data, prompt, expected, predictor, smoke=False, prefetched=None):
    src, trials, cache, meta, action = plan_data
    keys = [sum(parts, ()) for _, _, parts in trials]
    needed = set(keys) - cache.keys()
    if smoke:
        # Exercise the largest context and a sparse input with actual inference.
        selected = {max(needed, key=len), min(needed, key=len)} if needed else set()
        trials = [t for t, key in zip(trials, keys) if key in selected or key in cache]
        needed = selected
    wanted = {n for key in needed for n in key}
    if prefetched is not None:
        images = prefetched.result()
    elif not wanted:
        images = {}
    elif src.suffix == ".zip":
        images = dict(zip(sorted(wanted), ev.read_frames(src, sorted(wanted)), strict=True))
    else:
        images = raw_images(src, wanted)
    results = []
    for policy, phase, parts in trials:
        ids = sum(parts, ())
        assert tuple(sorted(set(ids))) == ids
        if ids not in cache:
            cache[ids] = (predictor([images[i] for i in ids], prompt), "inferred")
        text, origin = cache[ids]
        answer = ev.parse(text)
        results.append(
            dict(
                policy=policy,
                phase_ms=phase * 250,
                frames=ids,
                counts=list(map(len, parts)),
                action_hits=info_for_trial(ids, action),
                text=text,
                answer=answer,
                correct=answer == expected,
                origin=origin,
            )
        )
    return dict(**meta, expected=expected, forward_calls=len(needed), results=results)


def contrasts(quick=False):
    """Change one segment at a time. The other segments keep the same clock."""
    if quick:
        for i, part in enumerate(("pre", "mid", "post")):
            for before in QUICK:
                if before[i] == 1:
                    yield part, before, tuple(4 if j == i else x for j, x in enumerate(before))
        return
    for rate in RATES:
        for i, part in enumerate(("pre", "mid", "post")):
            for mask in itertools.product((0, 1), repeat=3):
                if mask[i]:
                    continue
                before = tuple(v * rate for v in mask)
                after = tuple(rate if j == i else x for j, x in enumerate(before))
                yield part, before, after
    for rate in (2, 4):
        for i, part in enumerate(("pre", "mid", "post")):
            yield part, (1, 1, 1), tuple(rate if j == i else 1 for j in range(3))


def report(base, section, ids, quick=False):
    paired = []
    phase_rows = defaultdict(list)
    for k in ids:
        q = json.loads((base / (k + ".json")).read_text())
        groups = defaultdict(list)
        for row in q["results"]:
            p = tuple(row["policy"])
            groups[p].append(row)
            phase_rows[p, row["phase_ms"]].append(dict(row, id=k))
        if quick:
            # One assigned phase per recording and policy, not one row per possible phase.
            if q["id"] != k or set(groups) != set(QUICK) or any(len(rs) != 1 for rs in groups.values()):
                raise ValueError(f"{section}/{k}: expected one result for each of the 8 policies")
            offset = groups[1, 1, 1][0]["phase_ms"]
            if offset not in (0, 250, 500, 750) or any(
                rs[0]["phase_ms"] != (0 if p == (4, 4, 4) else offset) for p, rs in groups.items()
            ):
                raise ValueError(f"{section}/{k}: inconsistent phase assignment")
        for p, rows in groups.items():
            n = len(rows)
            count = [sum(bool(r["counts"][i]) for r in rows) for i in range(3)]
            paired.append(
                dict(
                    id=k,
                    pre=p[0],
                    mid=p[1],
                    post=p[2],
                    short=q["short"],
                    n_phases=n,
                    correct=sum(r["correct"] for r in rows) / n,
                    avg_frames=sum(len(r["frames"]) for r in rows) / n,
                    empty=sum(not r["frames"] for r in rows) / n,
                    unparsed=sum(r["answer"] is None for r in rows) / n,
                    pre_present=count[0] / n,
                    mid_present=count[1] / n,
                    post_present=count[2] / n,
                    action_hit=(
                        sum(bool(r["action_hits"]) for r in rows) / n if q["short"] is not None else None
                    ),
                )
            )
    write_csv(base.parent / "paired.csv", paired)
    phase_table = []
    for (p, phase), rs in phase_rows.items():
        if not quick:
            assert len(rs) == len(ids)
        phase_table.append(
            dict(
                pre=p[0],
                mid=p[1],
                post=p[2],
                phase_ms=phase,
                n=len(rs),
                accuracy_pct=100 * statistics.mean(r["correct"] for r in rs),
                empty=sum(not r["frames"] for r in rs),
            )
        )
    write_csv(base.parent / "by_phase.csv", phase_table)
    table = []
    effects = []
    for subset, value in (("all", None), ("short40", True), ("long142", False)):
        by_policy = defaultdict(list)
        for r in paired:
            if value is None or value == r["short"]:
                by_policy[r["pre"], r["mid"], r["post"]].append(r)
        if section != "phase" and by_policy:
            for part, before, after in contrasts(quick):
                pairs = list(zip(by_policy[before], by_policy[after], strict=True))
                assert all(a["id"] == b["id"] for a, b in pairs)
                diff = [b["correct"] - a["correct"] for a, b in pairs]
                effects.append(
                    dict(
                        subset=subset,
                        changed=part,
                        pre=before[0],
                        mid=before[1],
                        post=before[2],
                        new_rate=max(y for x, y in zip(before, after) if x != y),
                        n=len(diff),
                        delta_pp=round(100 * statistics.mean(diff), 4),
                        improved=sum(x > 0 for x in diff),
                        worse=sum(x < 0 for x in diff),
                        extra_frames=round(
                            statistics.mean(b["avg_frames"] - a["avg_frames"] for a, b in pairs), 4
                        ),
                    )
                )
        for p, items in by_policy.items():
            subset_ids = {r["id"] for r in items}
            phase_samples = [
                r
                for (pol, _), rs in phase_rows.items()
                if pol == p
                for r in rs
                if r["frames"] and (value is None or r["id"] in subset_ids)
            ]
            avg = lambda metric: round(100 * statistics.mean(r[metric] for r in items), 4)
            table.append(
                dict(
                    subset=subset,
                    pre=p[0],
                    mid=p[1],
                    post=p[2],
                    n=len(items),
                    phases=items[0]["n_phases"],
                    accuracy_pct=avg("correct"),
                    mean_frames=round(statistics.mean(r["avg_frames"] for r in items), 4),
                    empty_pct=avg("empty"),
                    unparsed_pct=avg("unparsed"),
                    nonempty_accuracy_pct=(
                        round(100 * statistics.mean(r["correct"] for r in phase_samples), 4)
                        if phase_samples
                        else None
                    ),
                    pre_present_pct=avg("pre_present"),
                    mid_present_pct=avg("mid_present"),
                    post_present_pct=avg("post_present"),
                    action_hit_pct=avg("action_hit") if value is not None else None,
                )
            )
    write_csv(base.parent / "summary.csv", table)
    if effects:
        write_csv(base.parent / "effects.csv", effects)
    for r in table:
        if r["subset"] == "all" and (section == "phase" or r["pre"] == r["mid"] == r["post"]):
            print(section, r)


# Only the report and resume checks changed from this revision. Preserve its config
# alongside the new one; never accept changes to sampling, inputs or model.
PRE_REPORT_FIX = "fad7f2a8bc7896724bae3d5770c786710bba264a882aae16ef56ccccc6b894e3"


def save_settings(config, settings):
    if config.exists():
        previous = json.loads(config.read_text())
        current = json.loads(json.dumps(settings))
        if previous == current:
            return
        current["sha256"][Path(__file__).name] = PRE_REPORT_FIX
        if previous != current:
            raise RuntimeError(f"Different experiment settings in {config}")
        ev.atomic(config.with_name("config.before-report-fix.json"), previous)
    ev.atomic(config, settings)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--sections", nargs="+", choices=SECTIONS)
    parser.add_argument("--full", action="store_true", help="Original complete phase and mask sweep")

    flags = parser.add_mutually_exclusive_group()
    flags.add_argument("--check", action="store_true")
    flags.add_argument("--smoke", action="store_true")
    args = parser.parse_args()
    quick = not args.full
    if not args.sections:
        args.sections = SECTIONS[1:] if quick else SECTIONS
    if quick and "phase" in args.sections:
        parser.error("Use --full --sections phase for the separate phase sweep")
    root = Path.home() / ("hdepic-14" if quick else "hdepic-ablation")
    if args.smoke:
        root = root / "smoke" / str(time.time_ns())
    root.mkdir(parents=True, exist_ok=True)
    guard = (root / "lock").open("a")
    fcntl.flock(guard, fcntl.LOCK_EX | fcntl.LOCK_NB)
    start = time.monotonic()
    qs, records = old_results()
    ann = {str(q["annotation_id"]): q for q in json.loads(ev.MANIFEST.read_text())}
    matches = read_matches()
    assert matches.keys() <= qs.keys()
    phases = recording_phases(ann) if quick else None
    settings = dict(
        sha256={
            p.name: hashlib.sha256(p.read_bytes()).hexdigest()
            for p in (Path(__file__), MATCHES, old.source, ev.MANIFEST, ev.ORDER)
        },
        model=str(ev.MODEL),
        policies=QUICK if quick else POLICIES,
        recording_phase_ms={v: 250 * p for v, p in phases.items()} if quick else None,
    )
    config = root / "config.json"
    if not args.check:
        save_settings(config, settings)
    model = None

    def predict(images, prompt):
        nonlocal model
        if model is None:
            import cv2, torch

            cv2.setNumThreads(1)
            torch.set_num_threads(2)
            model = ev.load_predictor()
        return model(images, prompt)

    lengths = {}
    for section in args.sections:
        ids = [k for k in qs if section != "action182" or k in matches]
        if args.smoke:
            ids = [k for k in ids if k in {"1591", "1579", "1589", "1538", "1775"}]
        directory = root / section / "questions"
        if not args.check:
            directory.mkdir(parents=True, exist_ok=True)
        started = time.monotonic()
        calls = frames = total = peak = 0
        clipped = []
        print(f"START {section} {len(ids)} questions")

        def jobs():
            for i, k in enumerate(ids, 1):
                dest = directory / (k + ".json")
                if not args.check and dest.exists():
                    continue
                yield i, k, dest, plan(section, k, ann[k], matches.get(k), records, lengths, phases)

        def ready():
            if args.check or not quick:
                for job in jobs():
                    yield (*job, None)
                return
            import cv2

            cv2.setNumThreads(1)
            pending = []
            with ThreadPoolExecutor(max_workers=3) as pool:
                for job in jobs():
                    src, trials, *_ = job[-1]
                    wanted = {n for _, _, parts in trials for part in parts for n in part}
                    pending.append((*job, pool.submit(raw_images, src, wanted)))
                    if len(pending) >= 4:
                        yield pending.pop(0)
                yield from pending

        for i, k, dest, plan_data, prefetched in ready():
            _, trials, cache, meta, _ = plan_data
            new = {sum(parts, ()) for _, _, parts in trials} - cache.keys()
            calls += len(new)
            frames += sum(map(len, new))
            peak = max(peak, max(map(len, new), default=0))
            total += len(trials)
            if meta["truncated_post"]:
                clipped.append(k)
            if not args.check:
                result = run_question(
                    plan_data, qs[k][3], qs[k][4], predict, args.smoke and not quick, prefetched
                )
                ev.atomic(dest, result)
                if i % 10 == 0 or args.smoke or i == len(ids):
                    print(
                        f"{section} {i}/{len(ids)} id={k} last_calls={result['forward_calls']} elapsed={time.monotonic()-started:.1f}s"
                    )
        print(
            f"{section} planned new trials={total} unique forwards={calls} frames={frames} max_frames={peak} clipped_post={clipped}"
        )
        if not args.check and (quick or not args.smoke):
            report(directory, section, ids, quick)
        print(f"DONE {section} {time.monotonic()-started:.1f}s")
    print(f"FINISHED {time.monotonic()-start:.1f}s", root)


if __name__ == "__main__":
    main()
