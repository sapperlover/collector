from argparse import Namespace
from importlib.util import find_spec
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from aiohttp.test_utils import TestServer

from esp32_collector.evaluation import run
from esp32_collector.evaluation_score import score_records
from esp32_collector.window_adapter import create_app
from test_replay import make_clip


NS = 1_000_000_000
SELECTORS = ("uniform", "diff", "diff-trigger", "flow", "flow-residual", "diversity", "kmeans")
POLICIES = ("uniform", "diff", "flow", "flow-residual", "diversity")


def mean_luma(image):
    histogram = image.convert("L").histogram()
    return sum(value * count for value, count in enumerate(histogram)) / sum(histogram)


@unittest.skipUnless(all(find_spec(name) for name in ("av", "PIL", "numpy", "cv2")),
                     "requires av, Pillow, numpy and OpenCV")
class SelectionEvaluationTests(unittest.IsolatedAsyncioTestCase):
    async def test_frame_selectors_and_quality_policies(self):
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "videos").mkdir()
            make_clip(root / "videos" / "public.mp4", with_audio=False)
            manifest = root / "questions.json"
            manifest.write_text(json.dumps([{
                "q_uid": "public", "question": "What happened?",
                **{f"option {index}": str(index) for index in range(5)},
            }]))
            (root / "subset_answers.json").write_text('{"public": 0}')

            for index, selector in enumerate(SELECTORS):
                policy = POLICIES[index % len(POLICIES)]
                with self.subTest(frame_selector=selector, quality_policy=policy):
                    requests = []

                    def answer(images, question):
                        requests.append(([image.size for image in images],
                                         [mean_luma(image) for image in images], question))
                        return "A"

                    output = root / f"{selector}-{policy}.jsonl"
                    async with TestServer(create_app(answer, window_frames=2, fps=30)) as server:
                        args = Namespace(
                            dataset="egoschema", manifest=manifest, case_id=None, case_list=None,
                            limit=None, output=output, resume=False, pipeline="window",
                            replay_mode="uniform", window_fps=30, window_frames=2,
                            candidate_fps=10, crop_video_side=32, high_side=64, high_frames=1,
                            jpeg_quality=60, frame_selector=selector, quality_policy=policy,
                            settle_seconds=2, audio_dir=None, view_port=None,
                            publish_url=str(server.make_url("/ingest").with_scheme("ws")),
                        )
                        await run(args)

                    row = json.loads(output.read_text())
                    self.assertEqual(row["status"], "completed", row.get("error"))
                    self.assertEqual(row["replay_options"]["frame_selector"], selector)
                    self.assertEqual(row["replay_options"]["quality_policy"], policy)
                    self.assertEqual(len(row["commands"]), 1)
                    self.assertEqual(len(requests), 1)
                    sizes, luma, question = requests[0]
                    self.assertIn("What happened?", question)
                    self.assertEqual(sorted(max(size) for size in sizes), [32, 64])
                    self.assertEqual(row["selection"]["sides"], [width for width, _ in sizes])
                    self.assertEqual(sum(row["selection"]["jpeg_bytes"]), row["stats"]["image_payload_bytes"])
                    self.assertEqual(row["stats"]["adapter_frames_sampled"], 2)
                    self.assertEqual(len(row["frame_times_ns"]), 2)
                    self.assertEqual(row["frame_times_ns"], sorted(row["frame_times_ns"]))
                    self.assertLess(luma[0], luma[1])
                    if selector == "uniform":
                        self.assertEqual(row["frame_times_ns"], [0, 2 * NS // 10])
                    self.assertEqual(score_records([row])["predictions"][0]["score"], 1.0)
                    last_args = args

            changed = Namespace(**vars(last_args))
            changed.resume = True
            changed.frame_selector = "uniform" if last_args.frame_selector != "uniform" else "kmeans"
            with self.assertRaisesRegex(ValueError, "Replay settings changed"):
                await run(changed)
