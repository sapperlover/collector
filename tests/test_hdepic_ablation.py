"""Small deterministic tests without GPU, videos or model weights."""

import csv
import importlib.util
import itertools
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

path = Path(__file__).resolve().parents[1] / "benchmarks/run-hdepic-ablation.py"
spec = importlib.util.spec_from_file_location("ablation", path)
a = importlib.util.module_from_spec(spec)
spec.loader.exec_module(a)


class AblationTests(unittest.TestCase):
    def test_offsets(self):
        for fps in (4, 30):
            lo, hi = 1194, 3931
            base = a.ev.grid(lo, hi, "E6", fps)
            tests = list(a.phase_trials(base))
            self.assertEqual(len(tests), 31)
            for rate in a.RATES:
                steps = int(4 / rate)
                ids = [part[1] for (_, hz, _), _, part in tests if hz == rate]
                self.assertEqual(len(ids), steps)
                self.assertEqual(sorted(itertools.chain.from_iterable(ids)), base)
                for j, seq in enumerate(ids):
                    ticks = range(hi - 250 * j, lo - 1, -250 * steps)
                    self.assertEqual(
                        list(seq),
                        [t * fps // 1000 for t in reversed(ticks) if t * fps // 1000 * 1000 >= lo * fps],
                    )

    def test_triplets(self):
        self.assertEqual(len(a.read_matches()), 182)
        self.assertEqual(len(set(a.POLICIES)), 42)
        parts = a.split_raw((3010, 5010, 5300, 7300), 300)
        trials = list(a.segment_trials(parts))
        self.assertEqual(len(trials), 242)
        self.assertEqual(len(list(a.contrasts())), 66)
        for policy, phase, seqs in trials:
            for i, rate in enumerate(policy):
                self.assertEqual(
                    seqs[i],
                    tuple(n for tick, n in parts[i] if rate and (tick - phase) % int(4 / rate) == 0),
                )
            ids = sum(seqs, ())
            self.assertEqual(list(ids), sorted(set(ids)))
            self.assertTrue(all(3010 * 30 <= n * 1000 < 7300 * 30 for n in ids))
            self.assertTrue(all(5010 * 30 <= n * 1000 < 5300 * 30 for n in seqs[1]))
        self.assertFalse(a.split_raw((0, 1000, 2000, 4000), 60)[2])

    def test_quick(self):
        phases = a.recording_phases({i: {"video_id": f"v{i}_0_3"} for i in range(108)})
        self.assertEqual([list(phases.values()).count(p) for p in range(4)], [27] * 4)
        parts = a.split_raw((3100, 5100, 5480, 7480), 300)
        self.assertEqual(len(list(a.contrasts(True))), 12)
        for offset in range(4):
            ts = list(a.segment_trials(parts, offset))
            self.assertEqual([p for p, _, _ in ts], list(itertools.product((1, 4), repeat=3)))
            for policy, _, segments in ts:
                for i, rate in enumerate(policy):
                    self.assertEqual(
                        segments[i], tuple(n for tick, n in parts[i] if rate == 4 or tick % 4 == offset)
                    )
            for _, x, y in a.contrasts(True):
                self.assertEqual(sum(m != n for m, n in zip(x, y)), 1)
                self.assertTrue(all(m <= n for m, n in zip(x, y)))

    def test_quick_report_groups_different_recordings(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp) / "questions"
            d.mkdir()
            ids = ["1", "2", "3"]
            for k, phase in zip(ids, [0, 3, 3]):
                trials = list(a.segment_trials(a.split_raw((0, 2000, 2250, 4250), 128), phase))
                plan = (Path("mock.mp4"), trials, {}, dict(id=k, short=True), (30, 2000, 2250))
                with patch.object(a, "raw_images", lambda src, ns: {n: n for n in ns}):
                    result = a.run_question(plan, "", "A" if phase else "B", lambda ims, p: "A")
                a.ev.atomic(d / (k + ".json"), result)
            for section in ("action182", "offline316"):
                with patch("builtins.print"):
                    a.report(d, section, ids, quick=True)
                with (d.parent / "by_phase.csv").open() as f:
                    rows = list(csv.DictReader(f))
                self.assertEqual(len(rows), 15)
                counts = {
                    (r["pre"] + r["mid"] + r["post"], int(r["phase_ms"])): int(r["n"]) for r in rows
                }
                self.assertEqual(counts["111", 0], 1)
                self.assertEqual(counts["111", 750], 2)
                self.assertEqual(counts["444", 0], 3)
                with (d.parent / "summary.csv").open() as f:
                    totals = [r for r in csv.DictReader(f) if r["subset"] == "all"]
                self.assertEqual(len(totals), 8)
                for r in totals:
                    self.assertAlmostEqual(float(r["accuracy_pct"]), 200 / 3, places=4)
            result["results"].pop()
            a.ev.atomic(d / "3.json", result)
            with self.assertRaises(ValueError):
                a.report(d, "action182", ids, quick=True)

    def test_config_compatibility(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "config.json"
            original = {"sha256": {path.name: a.PRE_REPORT_FIX}, "model": "v1"}
            a.ev.atomic(p, original)
            changed = {"sha256": {path.name: "new"}, "model": "v2"}
            with self.assertRaises(RuntimeError):
                a.save_settings(p, changed)
            changed["model"] = "v1"
            a.save_settings(p, changed)
            self.assertEqual(json.loads(p.read_text()), changed)
            self.assertEqual(
                json.loads(p.with_name("config.before-report-fix.json").read_text()), original
            )

    def test_reporting(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for section in ("phase", "action182", "offline316"):
                d = root / section / "questions"
                d.mkdir(parents=True)
                ts = (
                    list(a.phase_trials(list(range(10))))
                    if section == "phase"
                    else list(a.segment_trials(a.split_raw((0, 2000, 2250, 4250), 128)))
                )
                for k, short in [("1", True), ("2", False)]:
                    plan = (
                        Path("mock.mp4"),
                        ts,
                        {(): ("B", "E0")},
                        dict(id=k, short=short),
                        (30, 2000, 2250),
                    )
                    with patch.object(a, "raw_images", lambda src, ns: {n: n for n in ns}):
                        result = a.run_question(plan, "", "A", lambda ims, p: "A")
                    a.ev.atomic(d / (k + ".json"), result)
                with patch("builtins.print"):
                    a.report(d, section, ["1", "2"])
                with (d.parent / "summary.csv").open() as f:
                    rows = list(csv.DictReader(f))
                self.assertEqual(len(rows), 15 if section == "phase" else 126)
                for r in rows:
                    self.assertAlmostEqual(float(r["accuracy_pct"]) + float(r["empty_pct"]), 100)
                if section != "phase":
                    with (d.parent / "effects.csv").open() as f:
                        self.assertEqual(len(list(csv.DictReader(f))), 198)
