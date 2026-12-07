from argparse import Namespace
from contextlib import redirect_stdout
from io import StringIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from aiohttp import web
from aiohttp.test_utils import TestServer

from esp32_collector.evaluation import case_metadata, main, run
from esp32_collector.evaluation_data import EvaluationCase


class EvaluationResumeTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.output = Path(directory.name) / "records.jsonl"
        self.cases = [EvaluationCase("ovo-bench", name, "clip", Path("clip.mp4"), "Question", ())
                      for name in ("done", "failed", "pending")]
        self.args = Namespace(output=self.output, resume=True, pipeline="dispider", view_port=None,
                              audio_dir=None, settle_seconds=0)

    def record(self, case, status, stream_id):
        return {**case_metadata(case), "pipeline": "dispider", "stream_id": stream_id, "status": status,
                "events": [{"type": "status", "payload": {"state": "ready", "mode": "ovo-bench"}}],
                "frame_times_ns": []}

    def write_previous_attempts(self, *, append_partial=False):
        records = [self.record(self.cases[0], "completed", "done-first"),
                   self.record(self.cases[1], "failed", "failed-first")]
        with self.output.open("w", encoding="utf-8") as output:
            for record in records:
                output.write(json.dumps(record) + "\n")
            if append_partial:
                output.write('{"id":"pending"')

    async def test_resume_skips_completed_cases_and_scores_retries_once(self):
        self.write_previous_attempts(append_partial=True)
        calls = []

        async def replay(_client, case, *_args, **_kwargs):
            calls.append(case.id)
            return self.record(case, "completed", "new-" + case.id)

        async def health(_request):
            return web.json_response({"ready": True, "mode": "ovo-bench"})

        app = web.Application()
        app.router.add_get("/health", health)
        async with TestServer(app) as adapter:
            self.args.publish_url = str(adapter.make_url("/ingest").with_scheme("ws"))
            with patch("esp32_collector.evaluation.selected_cases", return_value=self.cases), \
                    patch("esp32_collector.evaluation.run_case", replay), redirect_stdout(StringIO()):
                await run(self.args)
                await run(self.args)

        self.assertEqual(calls, ["failed", "pending"])
        rows = [json.loads(line) for line in self.output.read_text().splitlines()]
        self.assertEqual([row["id"] for row in rows], ["done", "failed", "failed", "pending"])
        self.assertEqual(rows[2]["retry_of"], "failed-first")
        with patch("sys.argv", ["esp32-eval", "score", str(self.output)]), redirect_stdout(StringIO()) as stdout:
            main()
        self.assertEqual(json.loads(stdout.getvalue())["case_status"], {"completed": 3})

    async def test_resume_rejects_an_adapter_in_a_different_mode(self):
        self.write_previous_attempts()
        previous = self.output.read_bytes()

        async def health(_request):
            return web.json_response({"ready": True})

        app = web.Application()
        app.router.add_get("/health", health)
        async with TestServer(app) as adapter:
            self.args.publish_url = str(adapter.make_url("/ingest").with_scheme("ws"))
            with patch("esp32_collector.evaluation.selected_cases", return_value=self.cases), redirect_stdout(StringIO()):
                with self.assertRaisesRegex(ValueError, "adapter mode differs"):
                    await run(self.args)
        self.assertEqual(self.output.read_bytes(), previous)
