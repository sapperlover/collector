import json
from pathlib import Path
import tempfile
import unittest

from esp32_collector.evaluation_data import load_cases


class OvoPromptAlignmentTests(unittest.TestCase):
    def test_ovo_prompts_match_simplestream_templates(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            media = root / "videos" / "clip.mp4"
            media.parent.mkdir(parents=True, exist_ok=True)
            media.write_bytes(b"")
            manifest = root / "manifest.json"
            manifest.write_text(json.dumps([{
                "video": "clip.mp4",
                "rel_path": "videos/clip.mp4",
                "ffprobe": {"duration_s": 120.0},
                "questions": [
                    {
                        "id": 10,
                        "task": "HLD",
                        "realtime": 30.0,
                        "question": "What color is the door?",
                        "options": ["Black", "Unable to answer", "Blue", "White"],
                        "gt": 1,
                    },
                    {
                        "id": 11,
                        "task": "REC",
                        "activity": "open the fridge",
                        "test_info": [{"realtime": 20.0, "count": 2}],
                    },
                    {
                        "id": 12,
                        "task": "SSR",
                        "test_info": [{"realtime": 40.0, "step": "wash hands", "type": 1}],
                    },
                    {
                        "id": 13,
                        "task": "CRR",
                        "question": "What happened next?",
                        "test_info": [{"realtime": 50.0, "type": 0}],
                    },
                ],
            }]), encoding="utf-8")

            cases = {case.id: case for case in load_cases("ovo-bench", manifest)}
            self.assertEqual(
                cases["ovo-bench:HLD:10"].prompt,
                "What color is the door?\n"
                "Options: A. Black; B. Unable to answer; C. Blue; D. White;\n"
                "Only give the best option's letter directly.",
            )
            self.assertEqual(
                cases["ovo-bench:REC:11:0"].prompt,
                "How many times did they open the fridge?\n"
                "Only give a number as answer.",
            )
            self.assertEqual(
                cases["ovo-bench:SSR:12:0"].prompt,
                "Is this person performing the tutorial step: wash hands\n"
                "Answer Yes or No only.",
            )
            self.assertEqual(
                cases["ovo-bench:CRR:13:0"].prompt,
                "What happened next?\n"
                "Is there enough information in the provided video to answer the question? "
                "Answer Yes or No only.",
            )


if __name__ == "__main__":
    unittest.main()
