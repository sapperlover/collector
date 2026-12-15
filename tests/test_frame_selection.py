from argparse import Namespace
from importlib.util import find_spec
import unittest

from esp32_collector.frame_selection import _cluster, _motion, _select, _upgrades, selection_options
from esp32_collector.replay import NS


class SelectionOptionsTests(unittest.TestCase):
    def test_existing_uniform_and_text_only_runs_keep_their_metadata(self):
        for count in (0, 16):
            self.assertEqual(selection_options(Namespace(), {"uniform_frames": count}), {})

    def test_invalid_budget_and_incompatible_settings(self):
        for settings in (dict(high_frames=0), dict(high_frames=4), dict(high_side=64),
                         dict(candidate_fps=float("nan")), dict(quality_policy="fixed")):
            args = Namespace(**{"quality_policy": "diff", "high_frames": 1, **settings})
            with self.subTest(settings=settings), self.assertRaises(ValueError):
                selection_options(args, {"uniform_frames": 4})
        for options in ({}, {"uniform_frames": 0}, {"uniform_frames": 2, "uniform_interior": True}):
            with self.subTest(options=options), self.assertRaises(ValueError):
                selection_options(Namespace(frame_selector="diff"), options)


@unittest.skipUnless(find_spec("numpy") and find_spec("cv2"), "requires selection extra")
class SelectionTests(unittest.TestCase):
    def test_threshold_uses_first_change_and_falls_back_to_deadline(self):
        import numpy as np

        times = [i * NS // 4 for i in range(40)]
        diff = np.zeros(40)
        diff[10], diff[15] = .25, .75
        args = times, {"diff": diff}, None, 2
        self.assertEqual(_select(*args, "diff-trigger", 10 * NS, 4), [10, 39])
        self.assertEqual(_select(*args, "diff", 10 * NS, 4)[0], 15)
        with self.assertRaisesRegex(ValueError, "candidates"):
            _select(times, {}, None, 41, "diff", 10 * NS, 4)

    def test_residual_suppresses_a_global_translation(self):
        import numpy as np

        rng = np.random.default_rng(42)
        image = rng.integers(0, 256, (128, 128), dtype=np.uint8)
        scores = _motion(image, np.roll(image, 3, axis=1), {"flow", "flow-residual"})
        self.assertAlmostEqual(scores["flow"], 3, delta=.25)
        self.assertLess(scores["flow-residual"], .25)

    def test_repeated_features_still_produce_distinct_clusters_and_novel_frames(self):
        import numpy as np

        features = np.array([[0], [0], [0], [0], [0], [0], [255], [0]], dtype=np.float32)
        chosen = _cluster(features, 4)
        self.assertIn(6, chosen)
        self.assertEqual(chosen, sorted(set(chosen)))
        self.assertEqual(len(chosen), 4)
        times = [i * NS for i in range(8)]
        self.assertEqual(_select(times, {}, features, 2, "diversity", 8 * NS, 1), [2, 6])

    def test_upgrades_are_distributed_across_the_selected_frames(self):
        import numpy as np

        selected = [1, 2, 4, 6, 8]
        scores = {"diff": np.array([99, 2, 8, 77, 9, 0, 3, 0, 1])}
        self.assertEqual(_upgrades(selected, scores, None, "diff", 2), {4, 6})
        self.assertEqual(_upgrades(selected, scores, None, "uniform", 2), {2, 8})
        self.assertEqual(_upgrades(selected, scores, None, "fixed", 0), set())
