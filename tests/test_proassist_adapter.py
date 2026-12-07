import asyncio
from importlib.util import find_spec
from io import BytesIO
from types import SimpleNamespace
import unittest

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from esp32_collector.collector import Settings, create_app as create_collector
from esp32_collector.model_adapter import Frame, InferenceResult
from esp32_collector.proassist_adapter import ProAssistStream, create_app as create_adapter
from esp32_collector.protocol import TextInput, encode_audio, encode_frame


@unittest.skipUnless(find_spec("torch") and find_spec("torchvision"), "requires CPU PyTorch")
class ProAssistStreamTests(unittest.TestCase):
    def test_user_turn_keeps_history_and_overflow_carries_generated_summary(self):
        import torch
        from PIL import Image

        class Processor:
            tokenizer = SimpleNamespace(img_sep_token_id=88, decode=lambda _: "answer")
            chat_formatter = SimpleNamespace(apply_chat_template=lambda messages: messages[0]["content"])

            def get_input_sequence(self, images, messages, first_turn=False):
                ids = [11 if msg["role"] == "system" else 22 for msg in messages]
                return torch.tensor([ids + [99] * images]), ""

            def add_last_assistant_message(self, inputs, last_message):
                if isinstance(last_message, str):
                    self.summary_prompt = last_message
                    last_message = torch.tensor([[77]])
                if last_message is not None:
                    return {"input_ids": torch.cat((last_message, inputs["input_ids"]), dim=-1)}
                return inputs

            def cleanup_text(self, text):
                return text, "assistant"

        class Model:
            device = "cpu"

            def __init__(self):
                self.frames = []

            def joint_embed(self, *, input_ids, image_embeds):
                return input_ids

            def fast_greedy_generate(self, inputs, cache, **kwargs):
                self.frames.append((inputs.tolist()[0], cache))
                self.last_not_talk_prob = torch.tensor(0.1)
                size = cache.get_seq_length() if cache is not None else 0
                cache = SimpleNamespace(get_seq_length=lambda: size + inputs.shape[-1] + 5)
                return torch.tensor([[1, 88]]), cache

        cfg = SimpleNamespace(img_token_id=99, num_tokens_per_img=1, vision_hidden_size=3, w2t_target_id=88)
        model = Model()
        encoder = SimpleNamespace(encode=lambda _: torch.zeros((1, 1, 3)))
        processor = Processor()
        summaries = []

        def summarize(inputs, cache, *, max_length):
            summaries.append((inputs["input_ids"].tolist()[0], cache.get_seq_length()))
            return "The user opened the box."

        stream = ProAssistStream(
            cfg, processor, encoder, model, fps=2, prompt="", threshold=0.3,
            max_new_tokens=5, context_tokens=140, summarize_progress=summarize,
            summary_query={"role": "system", "content": "Please summarize the progress."},
        )
        buf = BytesIO()
        with Image.new("RGB", (4, 4)) as image:
            image.save(buf, format="JPEG")

        def push(frame_id, time_s):
            return stream.push(Frame("camera", frame_id, round(time_s * 1e9), memoryview(buf.getvalue())), time_s)

        self.assertEqual(push(1, 0).answer, "answer")
        initial_cache = stream.cache
        stream.append_user_message("What is in it?")
        stream.append_user_message("Tell me when it's ready.")
        self.assertIsNone(push(2, 0.4))
        self.assertEqual(push(3, 0.6).answer, "answer")
        self.assertEqual(model.frames[:2], [([11, 99], None), ([88, 22, 22, 99], initial_cache)])
        self.assertEqual(summaries, [([11, 99], 16)])
        self.assertEqual(push(4, 1.0).answer, "answer")
        self.assertEqual(model.frames[2], ([77, 99], None))
        self.assertIn("The user opened the box.", processor.summary_prompt)


class ProAssistAdapterTests(unittest.IsolatedAsyncioTestCase):
    async def test_text_updates_prompt_before_frame_and_ignores_audio(self):
        class Model:
            prompt = "initial"

            def push(self, frame, timestamp_s):
                return InferenceResult(
                    frame.frame_id, frame.frame_id, timestamp_s, None, True, 1.0, self.prompt,
                )

            def set_prompt(self, text):
                self.prompt = text

            def reset(self):
                pass

        async with TestClient(TestServer(create_adapter(Model()))) as client:
            async with client.ws_connect("/ingest") as socket:
                await socket.send_str(TextInput("camera", "prompt-1", "新任务").encode())
                await socket.send_bytes(encode_audio("camera", 1, 0, b"\0\0" * 320))
                await socket.send_bytes(encode_frame("camera", 1, 0, None, b"\xff\xd8test"))
                ready, applied, _, _, answer = [await socket.receive_json(timeout=2) for _ in range(5)]
                self.assertEqual(applied["payload"]["request_id"], "prompt-1")
                self.assertEqual(applied["payload"]["state"], "input_applied")
                self.assertNotEqual(applied["session_id"], ready["session_id"])
                self.assertEqual(answer["payload"]["text"], "新任务")
                self.assertEqual(answer["frame_id"], 1)

    async def test_generated_message_round_trip_and_context_reset(self):
        start_capture = asyncio.Event()

        async def capture(_request):
            await start_capture.wait()
            return web.Response(body=b"\xff\xd8mock jpeg\xff\xd9", content_type="image/jpeg")

        class Model:
            def push(self, frame, timestamp_s):
                return InferenceResult(
                    frame.frame_id, frame.frame_id, timestamp_s,
                    0.1, True, 10.0, "The user picked up a cup.", reset_required=True,
                )

            def reset(self):
                pass

        camera = web.Application()
        camera.router.add_get("/capture", capture)
        async with TestServer(camera) as device, TestServer(create_adapter(Model())) as cloud:
            settings = Settings(
                str(device.make_url("/capture")), fps=30,
                publish_url=str(cloud.make_url("/ingest").with_scheme("ws")),
            )
            async with TestClient(TestServer(create_collector(settings))) as collector:
                async with collector.ws_connect("/events") as receiver:
                    start_capture.set()
                    events = [await receiver.receive_json(timeout=2) for _ in range(7)]
                    ready, processed, latency, probability, answer, reset, next_frame = events
                    self.assertEqual(ready["payload"], {"state": "ready", "mode": "full"})
                    self.assertEqual(processed["payload"]["state"], "frame_processed")
                    self.assertEqual(latency["payload"]["name"], "frame_inference")
                    self.assertEqual(probability["payload"]["name"], "not_talk_probability")
                    self.assertEqual(answer["type"], "message")
                    self.assertEqual(answer["payload"]["text"], "The user picked up a cup.")
                    self.assertEqual(answer["pipeline_id"], "proassist")
                    self.assertGreaterEqual(answer["capture_to_return_ms"], 0)
                    self.assertTrue(all(event["frame_id"] == answer["frame_id"] for event in events[1:5]))
                    self.assertEqual(reset["payload"]["state"], "session_reset")
                    self.assertNotEqual(reset["session_id"], answer["session_id"])
                    self.assertEqual(reset["session_id"], next_frame["session_id"])
                    self.assertEqual(next_frame["payload"]["timestamp_s"], 0.0)
