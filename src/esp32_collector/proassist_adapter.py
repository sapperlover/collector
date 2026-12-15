"""Bridge collector frames and return events to the upstream ProAssist runtime."""

import argparse
from io import BytesIO
import logging
from pathlib import Path
import sys
from time import perf_counter

from aiohttp import web

from .collector import positive_float
from .model_adapter import Frame, InferenceResult, InvalidImage, MAX_IMAGE_PIXELS, Model, create_stream_app


LOGGER = logging.getLogger(__name__)
SYSTEM_PROMPT = (
    "You are a proactive assistant. "
    "Pay close attention to the user's actions and provide relevant information proactively."
)
CONTEXT_TOKENS = 4096
SUMMARY_RESERVE = 128
SUMMARY_TOKENS = 512


class ProAssistStream:
    def __init__(
        self, config, processor, encoder, model, *, fps, prompt, threshold, max_new_tokens,
        context_tokens, summarize_progress=None, summary_query=None,
    ):
        self.config = config
        self.processor = processor
        self.encoder = encoder
        self.model = model
        self.interval_ns = max(1, round(1_000_000_000 / fps))
        self.threshold = threshold
        self.max_new_tokens = max_new_tokens
        self.context_tokens = context_tokens
        self.summarize_progress = summarize_progress
        self.frame_ids, _ = processor.get_input_sequence(1, [])
        self.check_image_tokens(self.frame_ids)
        self.initial_messages = [{"role": "system", "content": SYSTEM_PROMPT}]
        system_ids = self.message_ids(self.initial_messages, first_turn=True)
        self.system_tokens = system_ids.shape[-1] - self.frame_ids.shape[-1]
        if prompt:
            self.initial_messages.append({"role": "user", "content": prompt})
        self.initial_ids = self.message_ids(self.initial_messages, first_turn=True)
        self.summary_ids = None
        if model is not None:
            self.summary_ids, _ = processor.get_input_sequence(1, [summary_query])
            self.check_image_tokens(self.summary_ids)
        self.reduce_at = context_tokens - SUMMARY_RESERVE
        self.reset()

    def check_image_tokens(self, ids) -> None:
        if ids.eq(self.config.img_token_id).sum().item() != self.config.num_tokens_per_img:
            raise ValueError("ProAssist image placeholder count does not match the checkpoint")

    def message_ids(self, messages, *, first_turn):
        ids, _ = self.processor.get_input_sequence(1, messages, first_turn=first_turn)
        self.check_image_tokens(ids)
        if self.model is not None and ids.shape[-1] + self.max_new_tokens > self.context_tokens:
            raise ValueError("--context-tokens is too small for the messages and generation budget")
        return ids

    def append_user_message(self, text: str) -> None:
        if text.startswith("Task knowledge:"):
            self.knowledge = text
            message = {"role": "system", "content": text}
        else:
            message = {"role": "user", "content": text}
        pending = [*self.pending_messages, message]
        messages = [self.initial_messages[0], *pending] if not self.started else pending
        self.next_ids = self.message_ids(messages, first_turn=not self.started)
        self.pending_messages = pending

    def reset(self) -> None:
        self.next_sample_ns = 0
        self.started = False
        self.cache = None
        self.last_message = None
        self.knowledge = ""
        self.pending_messages = []
        self.next_ids = self.initial_ids
        if self.model is not None:
            self.model.last_not_talk_prob = None

    def push(self, frame: Frame, timestamp_s: float) -> InferenceResult | None:
        timestamp_ns = round(timestamp_s * 1_000_000_000)
        if timestamp_ns < self.next_sample_ns:
            return None

        from PIL import Image
        import torch
        from torchvision.transforms.functional import pil_to_tensor

        started = perf_counter()
        try:
            with Image.open(BytesIO(frame.jpeg), formats=("JPEG",)) as image:
                if image.width * image.height > MAX_IMAGE_PIXELS:
                    raise InvalidImage("Oversized JPEG for ProAssist")
                with image.convert("RGB") as rgb:
                    pixels = pil_to_tensor(rgb).unsqueeze(0)
        except (OSError, Image.DecompressionBombError) as error:
            raise InvalidImage("Invalid JPEG for ProAssist") from error

        # Advance on the source timeline's sampling grid so late frames do not shift subsequent samples.
        self.next_sample_ns = (timestamp_ns // self.interval_ns + 1) * self.interval_ns
        with torch.inference_mode():
            features = self.encoder.encode(pixels)
            if features.shape != (1, self.config.num_tokens_per_img, self.config.vision_hidden_size):
                raise ValueError("ProAssist visual features do not match the checkpoint")
            if self.model is None:
                if not features.isfinite().all().item():
                    raise ValueError("ProAssist visual encoder returned non-finite features")
                score, answer = None, ""
            else:
                score, answer = self.generate(features[0])
        self.started = True
        self.pending_messages.clear()
        self.next_ids = self.frame_ids

        return InferenceResult(
            frame.frame_id, frame.frame_id, timestamp_s, score, bool(answer),
            (perf_counter() - started) * 1000, answer,
        )

    def cache_length(self) -> int:
        if self.cache is None:
            return 0
        if hasattr(self.cache, "get_seq_length"):
            return self.cache.get_seq_length()
        return self.cache[0][0].shape[-2]

    def compact_context(self, features, next_input_tokens):
        # Upstream IPS generates with the live KV and embeds the result as a new system turn.
        model_inputs = {"input_ids": self.summary_ids.to(self.model.device), "image_embeds": features}
        summary_room = self.context_tokens - self.system_tokens - next_input_tokens - self.max_new_tokens
        summary = self.summarize_progress(
            model_inputs, self.cache, max_length=max(1, min(SUMMARY_TOKENS, summary_room)),
        )
        prefix = " ".join(part for part in (SYSTEM_PROMPT, summary, self.knowledge) if part).strip()
        self.last_message = self.processor.chat_formatter.apply_chat_template(
            [{"role": "system", "content": prefix}],
        )
        self.cache = None

    def generate(self, features):
        model = self.model
        inputs = self.processor.add_last_assistant_message({"input_ids": self.next_ids}, self.last_message)
        available = self.context_tokens - self.cache_length() - inputs["input_ids"].shape[-1]
        if self.cache is not None and available < self.max_new_tokens:
            self.compact_context(features, self.next_ids.shape[-1])
            inputs = self.processor.add_last_assistant_message({"input_ids": self.next_ids}, self.last_message)
            available = self.context_tokens - inputs["input_ids"].shape[-1]
        if available < 1:
            raise ValueError("--context-tokens is too small for the progress summary and pending messages")
        embeddings = model.joint_embed(input_ids=inputs["input_ids"].to(model.device), image_embeds=features)
        output_ids, self.cache = model.fast_greedy_generate(
            embeddings, self.cache, max_length=min(self.max_new_tokens, available),
            not_talk_threshold=self.threshold,
        )
        tokenizer = self.processor.tokenizer
        score = model.last_not_talk_prob.item()
        answer = ""
        if output_ids[0, 0].item() != self.config.w2t_target_id:
            answer = self.processor.cleanup_text(tokenizer.decode(output_ids[0]))[0].strip()
        # Upstream reuses its output tensor and saves the cache before the final token.
        self.last_message = output_ids[:, -1:].clone() if tokenizer.img_sep_token_id is not None else None
        if self.cache_length() >= self.reduce_at:
            self.compact_context(features, self.frame_ids.shape[-1])
        return score, answer


def load_encoder(config, device, dtype):
    from mmassist.model.vision import VisualEncoder
    from transformers import AutoProcessor, SiglipVisionModel

    # The released ProAssist-I5 uses the SigLIP vision tower. Its text tower is unused.
    vision, loading = SiglipVisionModel.from_pretrained(
        config.vision_pretrained, torch_dtype=dtype, low_cpu_mem_usage=True,
        local_files_only=True, output_loading_info=True,
    )
    if loading["missing_keys"]:
        raise ValueError(f"Missing ProAssist vision weights: {loading['missing_keys']}")
    size = config.img_patch_token_size
    resolution = config.img_resolution
    encoder = VisualEncoder(
        model=vision,
        processor=AutoProcessor.from_pretrained(config.vision_pretrained, local_files_only=True),
        use_cls_token=config.use_img_cls_token,
        patch_tokens_size=(size, size) if size else None,
        input_size=(resolution, resolution) if resolution is not None else None,
    )
    # VisualEncoder derives this from name_or_path, which can also be a local folder.
    encoder.patch_token_start_idx = 0
    return encoder.to(device).eval()


def load_model(checkpoint: Path, *, device: str, vision_check: bool, fps: float, prompt: str,
               threshold: float, max_new_tokens: int, context_tokens: int) -> Model:
    import torch
    from mmassist.datasets.prepare.prompts import summarize_query
    from mmassist.eval.runners.stream_inference import StreamInferenceRunner, StreamProcessor
    from mmassist.model import build_from_checkpoint
    from mmassist.model.configuration_proact import ProActLlamaConfig
    from mmassist.model.tokenization_proact import build_tokenizer_and_update_config

    target = torch.device(device)
    if vision_check:
        model = None
        config = ProActLlamaConfig.from_pretrained(str(checkpoint), local_files_only=True)
        tokenizer = build_tokenizer_and_update_config(config)
        dtype = torch.float16 if target.type == "cuda" else torch.float32
    else:
        if target.type != "cuda" or not torch.cuda.is_available():
            raise ValueError("Full ProAssist inference requires CUDA. Use --vision-check for a CPU smoke test.")
        model, tokenizer = build_from_checkpoint(str(checkpoint), rank=target.index or 0)
        target, dtype, config = model.device, model.dtype, model.config
    encoder = load_encoder(config, target, dtype)
    if config.max_seq_len > 0:
        context_tokens = min(context_tokens, config.max_seq_len)
    summarize_progress = None
    if model is None:
        processor = StreamProcessor(tokenizer, tokenizer.chat_formatter, fps)
    else:
        runner = StreamInferenceRunner.build(
            eval_name="collector", model=model, tokenizer=tokenizer, fps=fps,
            not_talk_threshold=threshold, eval_max_seq_len=context_tokens,
        )
        processor = runner.processor
        summarize_progress = runner.generate_progress_summary
    return ProAssistStream(
        config, processor, encoder, model, fps=fps, prompt=prompt, threshold=threshold,
        max_new_tokens=max_new_tokens, context_tokens=context_tokens,
        summarize_progress=summarize_progress, summary_query=summarize_query,
    )


def create_app(model: Model, *, vision_check: bool = False, settings: dict | None = None) -> web.Application:
    return create_stream_app(
        model,
        pipeline_id="proassist",
        frame_buffer=1,
        work_unit="frame",
        count_field="frames_processed",
        score_name="not_talk_probability",
        score_unit="probability",
        mode="vision-check" if vision_check else "full",
        settings=settings,
    )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", required=True, type=Path, help="Local ProAssist source directory")
    parser.add_argument("--model", required=True, type=Path, help="Local ProAssist-I5 checkpoint directory")
    parser.add_argument("--prompt", default="", help="Optional initial user instruction for live sessions")
    parser.add_argument("--vision-check", action="store_true", help="Encode live frames with SigLIP without loading the LLM")
    parser.add_argument("--device", default="cuda:0")
    parser.add_argument("--fps", type=positive_float, default=2.0, help="Maximum sampled frames per second")
    parser.add_argument("--not-talk-threshold", type=float, default=0.3)
    parser.add_argument("--max-new-tokens", type=int, default=100)
    parser.add_argument("--context-tokens", type=int, default=CONTEXT_TOKENS,
                        help="Summarize progress when the context approaches this limit")
    parser.add_argument("--bind", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8140)
    args = parser.parse_args()
    repo = args.repo.expanduser().resolve()
    checkpoint = args.model.expanduser()
    if not (repo / "mmassist" / "eval" / "runners" / "stream_inference.py").is_file():
        parser.error("--repo must include ProAssist's streaming inference runner")
    if not (checkpoint / "config.json").is_file():
        parser.error("--model must include config.json")
    if not 0 <= args.not_talk_threshold <= 1:
        parser.error("--not-talk-threshold must be between 0 and 1")
    if not 0 < args.max_new_tokens < args.context_tokens or not 1 <= args.port <= 65535:
        parser.error("Invalid token budget or port")

    sys.path.insert(0, str(repo))
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    LOGGER.info("Loading ProAssist %s on %s", "vision encoder" if args.vision_check else "I5", args.device)
    model = load_model(
        checkpoint, device=args.device, vision_check=args.vision_check, fps=args.fps,
        prompt=args.prompt.strip(), threshold=args.not_talk_threshold,
        max_new_tokens=args.max_new_tokens, context_tokens=args.context_tokens,
    )
    settings = {
        "checkpoint": checkpoint.name, "fps": args.fps, "not_talk_threshold": args.not_talk_threshold,
        "context_tokens": model.context_tokens, "max_new_tokens": args.max_new_tokens,
        "initial_prompt": args.prompt.strip(),
    }
    web.run_app(create_app(model, vision_check=args.vision_check, settings=settings),
                host=args.bind, port=args.port, access_log=None)


if __name__ == "__main__":
    main()
