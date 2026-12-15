import math
from contextlib import contextmanager
from pathlib import Path
import sys
from types import ModuleType, SimpleNamespace
import unittest
from unittest.mock import patch

from esp32_collector.qwen_kv import QwenVisualCache


class Tensor:
    """Enough tensor shape/arithmetic behavior for the cache's pure-Python tests."""

    def __init__(self, data, shape):
        self.data = list(data) if isinstance(data, (list, tuple)) else data
        self.shape = tuple(shape)

    def to(self, device):
        return self

    def view(self, *shape):
        if -1 in shape:
            known = math.prod(size for size in shape if size != -1)
            shape = tuple(len(self.data) // known if size == -1 else size for size in shape)
        return Tensor(self.data, shape)

    def expand(self, *sizes):
        shape = list(self.shape)
        offset = len(sizes) - len(shape)
        for index, size in enumerate(sizes):
            position = index - offset
            shape[position] = shape[position] if size == -1 else size
        return Tensor(self.data, shape)

    def eq(self, value):
        return Tensor([int(item == value) for item in self.data], self.shape)

    def int(self):
        return Tensor([int(item) for item in self.data], self.shape)

    def float(self):
        return self

    def __add__(self, value):
        return Tensor([item + value for item in self.data], self.shape)

    def __sub__(self, other):
        if isinstance(self.data, list):
            other = other.item() if isinstance(other, Tensor) else other
            return Tensor([item - other for item in self.data], self.shape)
        other = other.item() if isinstance(other, Tensor) else other
        return Tensor(self.item() - other, ())

    def __mul__(self, value):
        return Tensor([item * value for item in self.data], self.shape)

    def __getitem__(self, key):
        if isinstance(key, tuple):
            if key == (0, -1):
                return Tensor(self.data, (len(self.data),))
            if isinstance(key[0], slice) and key[1] == slice(-1, None):
                return Tensor(self.data, (1, 1, len(self.data)))
        if isinstance(key, list):
            return Tensor([self.data[index] for index in key], (len(key),))
        return self.data[key]

    def argmax(self, dim=-1):
        return Tensor([max(range(len(self.data)), key=lambda index: self.data[index])], (1, 1))

    def item(self):
        return self.data[0] if isinstance(self.data, list) else self.data


class FakeCache:
    def __init__(self):
        self.length = 0

    def get_seq_length(self):
        return self.length

    def crop(self, length):
        self.length = min(self.length, length)


class FakeInputs(SimpleNamespace):
    def to(self, device):
        self.device = device
        return self


class FakeTokenizer:
    def __init__(self):
        self.vocab = {
            "Yes": [3], "yes": [3], " YES": [4], " yes": [5],
            "No": [6], "no": [6], " NO": [7], " no": [8],
        }
        self.input_length = 2
        self.prompts = []
        self.decoded = None

    def encode(self, word, add_special_tokens=False):
        return list(self.vocab.get(word, [0]))

    def __call__(self, prompt, add_special_tokens=False, return_tensors="pt"):
        self.prompts.append(prompt)
        return SimpleNamespace(input_ids=Tensor(list(range(self.input_length)), (1, self.input_length)))

    def decode(self, ids, skip_special_tokens=True):
        self.decoded = list(ids)
        return " reply "


class FakeProcessor:
    def __init__(self, tokenizer, *, video_tokens=15, image_tokens=7, mm_token_types=True,
                 video_token_id=99, image_token_id=98):
        self.tokenizer = tokenizer
        self.video_tokens = video_tokens
        self.image_tokens = image_tokens
        self.mm_token_types = mm_token_types
        self.video_token_id = video_token_id
        self.image_token_id = image_token_id
        self.calls = []
        self.template_calls = []

    def apply_chat_template(self, messages, tokenize=False, add_generation_prompt=False, **kwargs):
        self.template_calls.append(messages)
        return "PROMPT"

    def __call__(self, text, images=None, videos=None, video_metadata=None, do_sample_frames=None, return_tensors=None):
        self.calls.append({"text": text, "images": images, "videos": videos, "video_metadata": video_metadata,
                           "do_sample_frames": do_sample_frames, "return_tensors": return_tensors})
        if videos is not None:
            ids = [0] * self.video_tokens
            ids[1] = self.video_token_id
            token_types = [0] * self.video_tokens
            token_types[1:] = [2] * (self.video_tokens - 1)
            fields = {
                "input_ids": Tensor(ids, (1, self.video_tokens)),
                "pixel_values_videos": Tensor([1.0], (1,)),
                "video_grid_thw": Tensor([1, 1, 1], (1, 3)),
            }
            if self.mm_token_types:
                fields["mm_token_type_ids"] = Tensor(token_types, (1, self.video_tokens))
        else:
            ids = [0] * self.image_tokens
            ids[0] = self.image_token_id
            token_types = [0] * self.image_tokens
            token_types[0] = 1
            fields = {
                "input_ids": Tensor(ids, (1, self.image_tokens)),
                "pixel_values": Tensor([1.0], (1,)),
                "image_grid_thw": Tensor([1, 1, 1], (1, 3)),
            }
            if self.mm_token_types:
                fields["mm_token_type_ids"] = Tensor(token_types, (1, self.image_tokens))
        return FakeInputs(**fields)


class FakeInnerModel:
    def __init__(self):
        self.calls = []
        self.rope_calls = []

    def get_rope_index(self, input_ids, token_types, **kwargs):
        length = input_ids.shape[1]
        self.rope_calls.append(SimpleNamespace(input_ids=input_ids, token_types=token_types, kwargs=kwargs))
        return Tensor([0] * (3 * length), (3, 1, length)), Tensor(0, ())

    def __call__(self, **kwargs):
        self.calls.append(kwargs)
        kwargs["past_key_values"].length += kwargs["input_ids"].shape[1]
        return SimpleNamespace(past_key_values=kwargs["past_key_values"])


class FakeModel:
    def __init__(self):
        self.config = SimpleNamespace(
            image_token_id=98,
            video_token_id=99,
            get_text_config=lambda: SimpleNamespace(max_position_embeddings=128),
        )
        self.generation_config = SimpleNamespace(eos_token_id=2)
        self.model = FakeInnerModel()
        self.logit_rows = []
        self.logits_calls = []
        self.raise_logits = False

    def __call__(self, **kwargs):
        self.logits_calls.append(kwargs)
        if self.raise_logits:
            raise RuntimeError("probe failure")
        kwargs["past_key_values"].length += kwargs["input_ids"].shape[1]
        row = self.logit_rows.pop(0)
        return SimpleNamespace(past_key_values=kwargs["past_key_values"], logits=Tensor(row, (1, 1, len(row))))


@contextmanager
def inference_mode():
    yield


def torch_module():
    module = ModuleType("torch")
    module.arange = lambda start, end, device=None: Tensor(list(range(start, end)), (end - start,))

    def cat(tensors, dim=0):
        shape = list(tensors[0].shape)
        shape[0] = sum(tensor.shape[0] for tensor in tensors)
        return Tensor([item for tensor in tensors for item in tensor.data], shape)

    def logsumexp(tensor, dim=0):
        values = tensor.data
        peak = max(values)
        return Tensor(peak + math.log(sum(math.exp(value - peak) for value in values)), ())

    module.cat = cat
    module.logsumexp = logsumexp
    module.sigmoid = lambda tensor: Tensor(1 / (1 + math.exp(-tensor.item())), ())
    module.inference_mode = inference_mode
    return module


def transformers_module():
    module = ModuleType("transformers")
    module.DynamicCache = FakeCache
    return module


def make_cache(*, token_budget=64, max_new_tokens=8, video_tokens=15, mm_token_types=True):
    tokenizer = FakeTokenizer()
    processor = FakeProcessor(tokenizer, video_tokens=video_tokens, mm_token_types=mm_token_types)
    model = FakeModel()
    with patch.dict(sys.modules, {"torch": torch_module(), "transformers": transformers_module()}):
        cache = QwenVisualCache(model, processor, "cpu", system_prompt="system", token_budget=token_budget,
                                max_new_tokens=max_new_tokens)
    return cache, model, processor, tokenizer


class VideoClipTests(unittest.TestCase):
    def test_video_clip_prefills_native_video_and_counts_each_frame(self):
        cache, model, processor, _ = make_cache()
        images = ["first", "second"]

        rolled_over = cache.append_video_clip(images, [0.0, 1.234])

        self.assertFalse(rolled_over)
        self.assertEqual(cache.frames_prefilled, 2)
        self.assertEqual((cache.tokens, cache.next_position, cache.rollovers), (17, 17, 0))
        call = processor.calls[-1]
        self.assertEqual(call["videos"], [images])
        self.assertIs(call["do_sample_frames"], False)
        self.assertEqual(call["text"], ["PROMPT"])
        content = processor.template_calls[-1][0]["content"]
        self.assertEqual(content, [{"type": "video"},
                                   {"type": "text", "text": "Source video clip: 0.000s to 1.234s."}])
        rope = model.model.rope_calls[-1]
        self.assertNotIn("image_grid_thw", rope.kwargs)
        self.assertIn("video_grid_thw", rope.kwargs)
        self.assertEqual(rope.token_types.data, [0] + [2] * 14)
        prefill = model.model.calls[-1]
        self.assertIn("pixel_values_videos", prefill)
        self.assertIn("video_grid_thw", prefill)
        self.assertNotIn("pixel_values", prefill)

    def test_video_clip_derives_token_types_when_processor_omits_them(self):
        cache, model, _, _ = make_cache(mm_token_types=False)

        cache.append_video_clip(["first", "second"], [0.0, 1.0])

        rope = model.model.rope_calls[-1]
        self.assertEqual(rope.token_types.data, [0, 2] + [0] * 13)

    def test_video_clip_rollover_restarts_the_segment(self):
        cache, model, _, _ = make_cache(token_budget=20, video_tokens=15)
        cache.cache.length = 10
        cache.next_position = 10

        rolled_over = cache.append_video_clip(["first", "second"], [0.0, 1.0])

        self.assertTrue(rolled_over)
        self.assertEqual((cache.tokens, cache.next_position, cache.rollovers, cache.frames_prefilled),
                         (17, 17, 1, 2))
        self.assertEqual(len(model.model.calls), 2)

    def test_video_clip_requires_matching_non_empty_inputs(self):
        cache, _, _, _ = make_cache()

        for images, timestamps in (([], []), (["image"], [1.0, 2.0]), (["image"], []), ([], [1.0])):
            with self.assertRaises(ValueError):
                cache.append_video_clip(images, timestamps)

    def test_single_frame_clip_delegates_to_append_frame(self):
        cache, _, processor, _ = make_cache()
        with patch.object(cache, "append_frame", return_value=True) as append:
            rolled_over = cache.append_video_clip(["image"], [2.5])

        self.assertTrue(rolled_over)
        append.assert_called_once_with("image", 2.5)
        self.assertEqual(processor.calls, [])


class ProbeTests(unittest.TestCase):
    def test_probe_uses_one_forward_and_returns_exact_probability(self):
        cache, model, processor, _ = make_cache()
        row = [0.25, -0.5, 0.75, 1.5, 0.25, -0.75, 0.5, 1.0, -0.25,
               0.0, 0.1, 0.2, 0.3, 0.4, 0.5, 0.6]
        model.logit_rows = [row]
        cache.cache.length = 5
        cache.next_position = 42

        probability = cache.probe_yes_no("box is open", prompt="Is it open?")

        def logsumexp(values):
            peak = max(values)
            return peak + math.log(sum(math.exp(value - peak) for value in values))

        delta = logsumexp([row[index] for index in cache.yes_ids]) - logsumexp([row[index] for index in cache.no_ids])
        self.assertAlmostEqual(probability, 1 / (1 + math.exp(-delta)))
        self.assertEqual(len(model.logits_calls), 1)
        self.assertEqual((cache.tokens, cache.next_position), (5, 42))
        self.assertEqual(processor.template_calls[-1][0]["content"], "Is it open?\nContext:\nbox is open")

    def test_probe_rolls_back_cache_when_forward_raises(self):
        cache, model, _, _ = make_cache()
        model.raise_logits = True
        cache.cache.length = 7
        cache.next_position = 11

        with self.assertRaises(RuntimeError):
            cache.probe_yes_no("context", prompt="Question?")

        self.assertEqual((cache.tokens, cache.next_position), (7, 11))


class GenerateReplyTests(unittest.TestCase):
    def test_generate_reply_uses_custom_limit_stops_on_eos_and_rolls_back(self):
        cache, model, processor, tokenizer = make_cache(max_new_tokens=8)
        model.logit_rows = [self.row(5), self.row(9), self.row(2)]
        cache.cache.length = 4
        cache.next_position = 7

        reply = cache.generate_reply("state", prompt="Say it", max_new_tokens=3)

        self.assertEqual(reply, "reply")
        self.assertEqual(tokenizer.decoded, [5, 9])
        self.assertEqual(len(model.logits_calls), 3)
        self.assertEqual((cache.tokens, cache.next_position), (4, 7))
        self.assertEqual(processor.template_calls[-1][0]["content"], "Say it\nContext:\nstate")

    def test_generate_reply_honors_a_short_limit(self):
        cache, model, _, tokenizer = make_cache()
        model.logit_rows = [self.row(5), self.row(9)]

        self.assertEqual(cache.generate_reply("state", prompt="Say it", max_new_tokens=1), "reply")
        self.assertEqual(tokenizer.decoded, [5])
        self.assertEqual(len(model.logits_calls), 1)
        self.assertEqual((cache.tokens, cache.next_position), (0, 0))

    @staticmethod
    def row(winner, size=16):
        values = [0.0] * size
        values[winner] = 10.0
        return values


class WindowInputFormatTests(unittest.TestCase):
    def test_load_model_video_format_and_image_default(self):
        from esp32_collector.qwen_window import load_model

        class Inputs(dict):
            def to(self, device):
                return self

        class Output:
            def __getitem__(self, key):
                return [7]

        class Processor:
            def __init__(self):
                self.calls = []
                self.templates = []

            def apply_chat_template(self, messages, tokenize=False, add_generation_prompt=False, **kwargs):
                self.templates.append(messages[0]["content"])
                return "PROMPT"

            def __call__(self, *, text, **kwargs):
                self.calls.append({"text": text, **kwargs})
                return Inputs(input_ids=Tensor([1, 2], (1, 2)))

            def batch_decode(self, tokens, skip_special_tokens=True):
                return [" answer "]

        class Model:
            config = SimpleNamespace(model_type="qwen3_vl")
            generation_config = SimpleNamespace(eos_token_id=2)

            def generate(self, **kwargs):
                return Output()

        processor = Processor()
        checkpoint = (Model(), processor, "cpu")
        with patch("esp32_collector.qwen_window.load_checkpoint", return_value=checkpoint), \
                patch.dict(sys.modules, {"torch": torch_module()}):
            answer = load_model(Path("."), device="cpu", max_new_tokens=4, input_format="video")
            self.assertEqual(answer(["a", "b"], "What?"), "answer")
            self.assertEqual(processor.calls[-1]["videos"], [["a", "b"]])
            self.assertNotIn("images", processor.calls[-1])
            self.assertIs(processor.calls[-1]["do_sample_frames"], False)
            self.assertEqual(processor.templates[-1], [{"type": "video"},
                                                       {"type": "text", "text": "What?"}])
            with self.assertRaises(ValueError):
                load_model(Path("."), device="cpu", max_new_tokens=4, input_format="audio")

            answer = load_model(Path("."), device="cpu", max_new_tokens=4)
            self.assertEqual(answer(["a", "b"], "What?"), "answer")
            self.assertEqual(processor.calls[-1]["images"], ["a", "b"])
            self.assertNotIn("videos", processor.calls[-1])
            self.assertEqual([item["type"] for item in processor.templates[-1]], ["image", "image", "text"])


if __name__ == "__main__":
    unittest.main()
