import asyncio
from argparse import Namespace
from importlib.util import find_spec
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

import aiohttp
from aiohttp.test_utils import TestServer

from esp32_collector.evaluation import run, run_case
from esp32_collector.evaluation_data import load_cases
from esp32_collector.evaluation_score import score_records
from esp32_collector.window_adapter import create_app
from test_replay import make_clip


@unittest.skipUnless(find_spec("av") and find_spec("PIL"), "requires the replay extra")
class EgoSchemaTests(unittest.IsolatedAsyncioTestCase):
    async def test_eval_scores_the_same_question_with_zero_one_and_two_frames(self):
        frames_per_question = []

        def answer(images, question):
            frames_per_question.append(len(images))
            return "A"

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
            async with TestServer(create_app(answer, fps=30)) as server:
                conditions = (
                    (0, False, []), (1, False, [100_000_000]), (2, False, [0, 200_000_000]),
                    (2, True, [100_000_000, 200_000_000]),
                )
                for count, interior, timestamps in conditions:
                    with self.subTest(count=count, interior=interior):
                        args = Namespace(dataset="egoschema", manifest=manifest, case_id=None, limit=None,
                                         output=root / f"{count}-{interior}.jsonl", pipeline="window",
                                         replay_mode="uniform", uniform_interior=interior,
                                         window_frames=count, window_fps=30, settle_seconds=2, resume=True,
                                         audio_dir=None, view_port=None,
                                         publish_url=str(server.make_url("/ingest").with_scheme("ws")))
                        await run(args)
                        row = json.loads(args.output.read_text())
                        self.assertEqual(row["status"], "completed")
                        self.assertEqual(row["frame_times_ns"], timestamps)
                        self.assertEqual(row["stats"]["frames_sent"], count)
                        self.assertEqual(row["stats"]["adapter_frames_sampled"], count)
                        self.assertEqual(row["replay_options"].get("uniform_interior", False), interior)
                        self.assertEqual(score_records([row])["predictions"][0]["score"], 1.0)
        self.assertEqual(frames_per_question, [0, 1, 2, 2])

    async def test_uniform_replay_uploads_whole_clip_sample_then_scores_one_choice(self):
        requests = []

        def answer(images, question):
            requests.append(([image.size for image in images], question))
            return "E"

        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "videos").mkdir()
            make_clip(root / "videos" / "public.mp4", with_audio=False)
            options = {f"option {index}": f"Option {index} " + "Detail. " * 30 for index in range(5)}
            manifest = root / "questions.json"
            manifest.write_text(json.dumps([
                {"q_uid": "held-out", "question": "Hidden answer?", **options},
                {"q_uid": "public", "question": "What happened?", **options},
            ]), encoding="utf-8")
            (root / "subset_answers.json").write_text('{"public": 4}', encoding="utf-8")
            case, = load_cases("egoschema", manifest)
            self.assertEqual(case.id, "egoschema:public")
            self.assertAlmostEqual(case.stop_s, 0.3)
            async with TestServer(create_app(answer, window_frames=3, fps=30)) as server:
                url = str(server.make_url("/ingest").with_scheme("ws"))
                async with aiohttp.ClientSession() as client:
                    row = await asyncio.wait_for(run_case(
                        client, case, url, "window", settle_s=2, checkpoint_window=(3, 30),
                        replay_options={"replay_mode": "uniform", "uniform_frames": 3,
                                        "crop_video_side": 32, "jpeg_quality": 60},
                    ), 5)

        self.assertEqual(row["status"], "completed")
        self.assertEqual(row["frame_times_ns"], [0, 100_000_000, 200_000_000])
        self.assertEqual(row["stats"]["adapter_frames_sampled"], 3)
        self.assertEqual(len(row["commands"]), 1)
        self.assertEqual(requests[0][0], [(32, 32)] * 3)
        self.assertIn("E. Option 4", requests[0][1])
        self.assertGreater(len(requests[0][1]), 1000)
        self.assertEqual(score_records([row])["quality"][0]["accuracy"], 1.0)
