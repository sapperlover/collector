from argparse import Namespace
from importlib.util import find_spec
from io import BytesIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from aiohttp.test_utils import TestClient, TestServer

from esp32_collector.egostream_adapter import (
    PRESET_CONFIGS,
    clean_generated_answer,
    create_app,
    extract_retrieval_question,
    parse_resolution,
    resolve_config_path,
    split_same_size_batches,
)
from esp32_collector.evaluation import run
from esp32_collector.evaluation_data import EvaluationCase, load_cases
from esp32_collector.protocol import TextInput, encode_frame, encode_stream_end
from esp32_collector.replay import NS, ReplaySample


def make_jpeg(level: int, size: tuple[int, int] = (16, 16)) -> bytes:
    from PIL import Image

    with Image.new("RGB", size, (level, level, level)) as image, BytesIO() as data:
        image.save(data, format="JPEG")
        return data.getvalue()


class FakeSession:
    def __init__(self, stream_id: str, tracker: dict):
        self.stream_id = stream_id
        self.tracker = tracker
        self.levels: list[int] = []
        self.batch_sizes: list[int] = []
        self.closed = False
        tracker["sessions"].append(self)

    def ingest_frames(self, images):
        self.batch_sizes.append(len(images))
        for img in images:
            self.levels.append(img.getpixel((0, 0))[0])
        return {
            "cache_tokens": len(self.levels) * 16,
            "offloaded_tokens": max(0, len(self.levels) - 2) * 16,
            "ingest_ms": 1.5,
        }

    def answer(self, question: str, tail_images=()):
        tail_levels = [img.getpixel((0, 0))[0] for img in tail_images]
        visible = [*self.levels, *tail_levels]
        text = f"{question}:{','.join(str(v) for v in visible)}"
        return text, {
            "cache_tokens": len(visible) * 16,
            "offloaded_tokens": max(0, len(visible) - 2) * 16,
            "retrieved": True,
        }

    def close(self) -> None:
        self.closed = True


class EgoStreamHelpersTests(unittest.TestCase):
    def test_clean_generated_answer_strips_special_tokens(self):
        self.assertEqual(clean_generated_answer("  B<|im_end|>\n"), "B")
        self.assertEqual(clean_generated_answer("2<|endoftext|>"), "2")

    def test_extract_retrieval_question_strips_options_and_instructions(self):
        prompt = (
            "Question: Where did I put the scissors?\n"
            "Options:\n"
            "A. On the table\n"
            "B. In the drawer\n"
            "Only give the best option's letter directly."
        )
        self.assertEqual(extract_retrieval_question(prompt), "Where did I put the scissors?")
        self.assertEqual(
            extract_retrieval_question("What color is the mug?\nA. Red\nB. Blue"),
            "What color is the mug?",
        )

    def test_load_egostream_groups_recall_horizons_chronologically(self):
        with TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            vid = root / "videos" / "HD-EPIC" / "P01_0_300.mp4"
            vid.parent.mkdir(parents=True)
            vid.write_bytes(b"mp4")
            manifest = root / "manifest.json"
            manifest.write_text(json.dumps([{
                "dataset": "HD-EPIC",
                "subfolder": "HD-EPIC",
                "video_id": "P01_0_300",
                "annotation_id": 42,
                "question": "Where is the pan?",
                "correct_answer": "On the stove",
                "wrong_answers": ["In the sink", "On the floor", "In the oven"],
                "categories": ["Spatial Memory"],
                "absolute_question_times": {
                    "instant_recall": 10.0,
                    "short_term_recall": 14.0,
                    "mid_term_recall": 120.0,
                    "mid_long_term_recall": 280.0,
                },
                "relative_question_times": {
                    "instant_recall": 0.0,
                    "short_term_recall": 4.0,
                    "mid_term_recall": 110.0,
                    "mid_long_term_recall": 270.0,
                },
            }]), encoding="utf-8")
            (root / "egostream_option_order.json").write_text(
                json.dumps({"42": ["In the sink", "On the stove", "On the floor", "In the oven"]}),
                encoding="utf-8",
            )
            cases = list(load_cases("egostream", manifest))
        self.assertEqual(len(cases), 1)
        case = cases[0]
        self.assertEqual(case.stop_s, 280.0)
        self.assertEqual([t for t, _ in case.prompts], [10.0, 14.0, 120.0, 280.0])
        self.assertEqual([t["task"] for t in case.targets], [
            "instant_recall", "short_term_recall", "mid_term_recall", "mid_long_term_recall",
        ])
        self.assertTrue(all(t["expected"] == "B" for t in case.targets))
        self.assertEqual([t["request_id"] for t in case.targets], ["1", "2", "3", "4"])

    def test_parse_resolution(self):
        self.assertEqual(parse_resolution("896x512"), (896, 512))
        self.assertEqual(parse_resolution("256,192"), (256, 192))

    @unittest.skipUnless(find_spec("PIL"), "Pillow is required")
    def test_split_same_size_batches(self):
        from PIL import Image

        imgs = [
            Image.new("RGB", (16, 16)),
            Image.new("RGB", (16, 16)),
            Image.new("RGB", (32, 32)),
            Image.new("RGB", (16, 16)),
        ]
        batches = split_same_size_batches(imgs)
        self.assertEqual([len(b) for b in batches], [2, 1, 1])
        for img in imgs:
            img.close()

    def test_preset_configs_exist_when_repo_is_present(self):
        repo = Path(__file__).resolve().parents[1] / "EgoStream"
        if not repo.is_dir():
            self.skipTest("EgoStream checkout not present")
        for policy in PRESET_CONFIGS:
            name, path = resolve_config_path(repo, policy=policy, config=None)
            self.assertEqual(name, policy)
            self.assertTrue(path.is_file(), f"Missing config for {policy}: {path}")
        with self.assertRaises(ValueError):
            resolve_config_path(repo, policy="unknown-policy", config=None)


@unittest.skipUnless(find_spec("PIL"), "Pillow is required to decode frames")
class EgoStreamAdapterTests(unittest.IsolatedAsyncioTestCase):
    async def test_stateful_streaming_flushes_before_queries_and_preserves_order(self):
        tracker = {"sessions": []}
        app = create_app(
            lambda sid: FakeSession(sid, tracker),
            fps=1.0,
            batch_frames=2,
            settings={"policy": "stc"},
        )
        async with TestClient(TestServer(app)) as client:
            async with client.ws_connect("/ingest?fps=1&batch_frames=2") as socket:
                # 0.0s (sampled), 0.3s (skipped by 1fps grid), 1.0s (sampled -> batch flush 2), 2.0s (pending 1)
                for fid, (ts, lvl) in enumerate(((0.0, 20), (0.3, 30), (1.0, 60), (2.0, 100)), 1):
                    await socket.send_bytes(encode_frame("clip", fid, round(ts * NS), None, make_jpeg(lvl)))
                await socket.send_str(TextInput("clip", "q1", "Q1").encode())
                # Continue streaming same video before second question
                await socket.send_bytes(encode_frame("clip", 5, round(3.0 * NS), None, make_jpeg(140)))
                await socket.send_str(TextInput("clip", "q2", "Q2").encode())
                await socket.send_str(encode_stream_end("clip"))

                messages = []
                finished = None
                async for msg in socket:
                    event = msg.json()
                    if event["type"] == "message":
                        messages.append(event)
                    elif event["type"] == "status" and event["payload"].get("state") == "stream_finished":
                        finished = event

            async with client.get("/health") as resp:
                health = await resp.json()

        self.assertEqual(len(tracker["sessions"]), 1)
        session = tracker["sessions"][0]
        self.assertTrue(session.closed)
        # Master cache only commits full 2-frame batches; Q1 saw the pending tail frame via clone without mutating master!
        self.assertEqual(session.batch_sizes, [2, 2])
        self.assertEqual(
            [(m["frame_start_id"], m["frame_end_id"], m["payload"]["request_id"], m["payload"]["text"]) for m in messages],
            [
                (1, 4, "q1", "Q1:20,60,100"),
                (1, 5, "q2", "Q2:20,60,100,140"),
            ],
        )
        self.assertIsNotNone(finished)
        self.assertEqual(finished["payload"]["frames_received"], 5)
        self.assertEqual(finished["payload"]["frames_sampled"], 4)
        self.assertEqual(finished["payload"]["frames_ingested"], 4)
        self.assertEqual(finished["payload"]["batches_ingested"], 2)
        self.assertEqual(finished["payload"]["answers"], 2)
        self.assertEqual(health["mode"], "egostream")
        self.assertEqual(health["settings"]["policy"], "stc")

    async def test_rejects_question_before_any_frame(self):
        tracker = {"sessions": []}
        app = create_app(lambda sid: FakeSession(sid, tracker), fps=1.0, batch_frames=2)
        async with TestClient(TestServer(app)) as client:
            async with client.ws_connect("/ingest") as socket:
                await socket.send_str(TextInput("clip", "q0", "TooEarly").encode())
                await socket.send_str(encode_stream_end("clip"))
                states = []
                async for msg in socket:
                    event = msg.json()
                    if event["type"] == "status":
                        states.append(event["payload"]["state"])
        self.assertIn("input_rejected", states)
        self.assertIn("stream_finished", states)

    async def test_evaluation_pipeline_egostream_stream_mode(self):
        tracker = {"sessions": []}
        case = EvaluationCase(
            "ovo-bench",
            "ovo-bench:OCR:1",
            "clip.mp4",
            Path("clip.mp4"),
            "What text?",
            ({"id": "1", "task": "OCR", "kind": "choice", "expected": "A", "start_s": 0.0, "end_s": 2.0},),
            stop_s=2.0,
        )
        replay = (
            sample
            for sample in (
                ReplaySample("image", 0, make_jpeg(40)),
                ReplaySample("image", 1 * NS, make_jpeg(80)),
                ReplaySample("image", 2 * NS, make_jpeg(120)),
            )
        )

        class AnswerASession(FakeSession):
            def answer(self, question: str, tail_images=()):
                _, meta = super().answer(question, tail_images=tail_images)
                return "A", meta

        app = create_app(
            lambda sid: AnswerASession(sid, tracker),
            fps=1.0,
            batch_frames=2,
            settings={"policy": "streamingtom"},
        )
        async with TestServer(app) as adapter:
            with TemporaryDirectory() as directory:
                options = Namespace(
                    publish_url=str(adapter.make_url("/ingest").with_scheme("ws")),
                    pipeline="egostream",
                    replay_mode="stream",
                    replay_fps=1.0,
                    max_video_side=16,
                    jpeg_quality=60,
                    resume=False,
                    settle_seconds=5,
                    audio_dir=None,
                    view_port=None,
                    output=Path(directory) / "record.jsonl",
                )
                with patch("esp32_collector.evaluation.selected_cases", return_value=[case]), \
                        patch("esp32_collector.replay.read_media", return_value=replay):
                    await run(options)
                result = json.loads(options.output.read_text())

        self.assertEqual(result["status"], "completed")
        self.assertEqual(result["adapter_mode"], "egostream")
        self.assertEqual(result["adapter_settings"]["policy"], "streamingtom")
        self.assertEqual(result["stats"]["adapter_frames_sampled"], 3)
        self.assertEqual(result["stats"]["adapter_frames_ingested"], 2)
        self.assertEqual(result["stats"]["adapter_cache_tokens"], 48)
        msg = next(e for e in result["events"] if e["type"] == "message")
        self.assertEqual(msg["payload"]["text"], "A")
        self.assertTrue(tracker["sessions"][0].closed)


if __name__ == "__main__":
    unittest.main()
