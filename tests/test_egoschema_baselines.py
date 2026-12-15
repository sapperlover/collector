from contextlib import ExitStack
from fractions import Fraction
from importlib.util import find_spec
import json
from pathlib import Path
import tempfile
import unittest


DURATION_S = 5.0
MAX_FRAME_BYTES = 4 * 1024 * 1024
CANDIDATE_FPS = 4.0
JPEG_QUALITY = 60
SELECTION_RUNTIME = all(
    find_spec(module) is not None for module in ("av", "PIL", "numpy", "cv2")
)


def make_textured_clip(path: Path) -> None:
    import av
    import numpy as np

    width, height, fps = 96, 72, 10
    x, y = np.meshgrid(np.arange(width), np.arange(height))
    checker = (((x // 8 + y // 8) % 2) * 180 + 35).astype(np.uint8)

    with av.open(str(path), "w") as output:
        stream = output.add_stream("mpeg4", rate=fps)
        stream.width = width
        stream.height = height
        stream.pix_fmt = "yuv420p"

        for index in range(round(DURATION_S * fps)):
            rgb = np.empty((height, width, 3), dtype=np.uint8)
            rgb[..., 0] = checker
            rgb[..., 1] = np.roll(checker, index, axis=1)
            rgb[..., 2] = np.roll(255 - checker, index // 2, axis=0)
            left = (index * 3) % (width - 24)
            top = (index * 2) % (height - 24)
            rgb[top:top + 24, left:left + 24] = (
                40 + index * 4 % 216,
                220 - index * 3 % 180,
                80 + index * 5 % 175,
            )
            frame = av.VideoFrame.from_ndarray(np.ascontiguousarray(rgb), format="rgb24")
            frame = frame.reformat(format="yuv420p")
            frame.pts = index
            frame.time_base = Fraction(1, fps)
            for packet in stream.encode(frame):
                output.mux(packet)
        for packet in stream.encode(None):
            output.mux(packet)


BASELINES = {
    "B0": dict(uniform_frames=8, crop_video_side=256, frame_selector="uniform",
               quality_policy="fixed"),
    "B1": dict(uniform_frames=8, crop_video_side=256, frame_selector="diff",
               quality_policy="fixed"),
    "B2": dict(uniform_frames=8, crop_video_side=256, frame_selector="flow",
               quality_policy="fixed"),
    "B3": dict(uniform_frames=8, crop_video_side=256, frame_selector="flow-residual",
               quality_policy="fixed"),
    "B4": dict(uniform_frames=8, crop_video_side=256, frame_selector="diversity",
               quality_policy="fixed"),
    "B5": dict(uniform_frames=16, crop_video_side=64, frame_selector="uniform",
               quality_policy="uniform", high_frames=2, high_side=384),
    "B6": dict(uniform_frames=16, crop_video_side=64, frame_selector="uniform",
               quality_policy="diff", high_frames=2, high_side=384),
    "B7": dict(uniform_frames=16, crop_video_side=64, frame_selector="uniform",
               quality_policy="flow", high_frames=2, high_side=384),
    "B8": dict(uniform_frames=16, crop_video_side=128, frame_selector="uniform",
               quality_policy="diff", high_frames=2, high_side=384),
}


@unittest.skipUnless(SELECTION_RUNTIME, "requires av, Pillow, numpy, and OpenCV")
class EgoSchemaBaselineTests(unittest.TestCase):
    def test_resume_after_one_answer_and_torn_write(self):
        from esp32_collector.egoschema_baselines import _open_results, _run_pending
        from esp32_collector.evaluation_data import load_cases

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "videos").mkdir()
            make_textured_clip(root / "videos" / "public.mp4")
            manifest = root / "questions.json"
            manifest.write_text(json.dumps([{"q_uid": "public", "question": "What happened?",
                                             **{f"option {i}": str(i) for i in range(5)}}]))
            (root / "subset_answers.json").write_text('{"public": 0}')
            cases = list(load_cases("egoschema", manifest))
            calls = []

            def answer(images, question):
                calls.append(len(images))
                if len(calls) == 2:
                    raise RuntimeError("interrupted")
                return "A"

            with ExitStack() as stack:
                files, rows = _open_results(stack, root, cases, {})
                with self.assertRaisesRegex(RuntimeError, "interrupted"):
                    _run_pending(cases, answer, files, rows, {}, 1)
                files["B1"].write(b'{"id":')
                saved = rows["B0"][cases[0].id]["stream_id"]
            with ExitStack() as stack:
                files, rows = _open_results(stack, root, cases, {})
                _run_pending(cases, answer, files, rows, {}, 1)
                self.assertEqual(len(calls), 10)
                self.assertEqual(rows["B0"][cases[0].id]["stream_id"], saved)
            for name in BASELINES:
                record = json.loads((root / name / "records.jsonl").read_text())
                self.assertEqual(record["id"], cases[0].id)

    def test_baselines_match_frame_selection_byte_for_byte(self):
        from esp32_collector.egoschema_baselines import prepare_video
        from esp32_collector.frame_selection import selected_frames

        with tempfile.TemporaryDirectory() as directory:
            clip = Path(directory) / "textured.mp4"
            make_textured_clip(clip)
            prepared = prepare_video(clip, DURATION_S)

            self.assertEqual(set(prepared), set(BASELINES))
            for name, options in BASELINES.items():
                with self.subTest(baseline=name):
                    samples, _ = prepared[name]
                    expected, _ = selected_frames(
                        clip,
                        start_s=0.0,
                        stop_s=DURATION_S,
                        max_frame_bytes=MAX_FRAME_BYTES,
                        candidate_fps=CANDIDATE_FPS,
                        jpeg_quality=JPEG_QUALITY,
                        **options,
                    )
                    self.assertEqual(len(samples), len(expected))
                    for index, (sample, reference) in enumerate(zip(samples, expected)):
                        self.assertEqual(sample.timestamp_ns, reference.timestamp_ns,
                                         f"{name} frame {index} timestamp")
                        self.assertEqual(sample.body, reference.body, f"{name} frame {index} JPEG")


if __name__ == "__main__":
    unittest.main()
