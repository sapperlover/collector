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
SYSTEM_PROMPT = "You are a proactive assistant helping the user with their task."


class ProAssistStream:
    def __init__(self, config, processor, encoder, model, *, fps, prompt, threshold, max_new_tokens, context_tokens):
        self.config = config
        self.processor = processor
        self.encoder = encoder
        self.model = model
        self.interval = 1 / fps
        self.threshold = threshold
        self.max_new_tokens = max_new_tokens
        self.context_tokens = context_tokens
        self.default_prompt = prompt
        self.frame_ids, _ = processor.get_input_sequence(1, [])
        self.check_image_tokens(self.frame_ids)
        self.set_prompt(prompt)

    def check_image_tokens(self, ids) -> None:
        if ids.eq(self.config.img_token_id).sum().item() != self.config.num_tokens_per_img:
            raise ValueError("ProAssist image placeholder count does not match the checkpoint")

    def set_prompt(self, text: str) -> None:
        messages = [{"role": "system", "content": SYSTEM_PROMPT}, {"role": "user", "content": text}]
        first_ids, _ = self.processor.get_input_sequence(1, messages, first_turn=True)
        self.check_image_tokens(first_ids)
        if self.model is not None and first_ids.shape[-1] + self.max_new_tokens > self.context_tokens:
            raise ValueError("--context-tokens is too small for the initial prompt and generation budget")
        self.first_ids = first_ids
        self.reset()

    def reset_stream(self) -> None:
        self.set_prompt(self.default_prompt)

    def reset(self) -> None:
        self.next_sample_s = 0.0
        self.cache = None
        self.last_token = None
        if self.model is not None:
            self.model.last_not_talk_prob = None

    def push(self, frame: Frame, timestamp_s: float) -> InferenceResult | None:
        if timestamp_s < self.next_sample_s:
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

        self.next_sample_s = timestamp_s + self.interval
        with torch.inference_mode():
            features = self.encoder.encode(pixels)
            if features.shape != (1, self.config.num_tokens_per_img, self.config.vision_hidden_size):
                raise ValueError("ProAssist visual features do not match the checkpoint")
            if self.model is None:
                if not features.isfinite().all().item():
                    raise ValueError("ProAssist visual encoder returned non-finite features")
                score, answer, reset_required = None, "", False
            else:
                score, answer, reset_required = self.generate(features[0])

        return InferenceResult(
            frame.frame_id, frame.frame_id, timestamp_s, score, bool(answer),
            (perf_counter() - started) * 1000, answer, reset_required,
        )

    def generate(self, features):
        model = self.model
        ids = self.first_ids if self.cache is None else self.frame_ids
        inputs = self.processor.add_last_assistant_message({"input_ids": ids}, self.last_token)
        embeddings = model.joint_embed(input_ids=inputs["input_ids"].to(model.device), image_embeds=features)
        output_ids, self.cache = model.fast_greedy_generate(
            embeddings, self.cache, max_length=self.max_new_tokens, not_talk_threshold=self.threshold,
        )
        tokenizer = self.processor.tokenizer
        score = model.last_not_talk_prob.item()
        answer = ""
        if output_ids[0, 0].item() != self.config.w2t_target_id:
            answer = self.processor.cleanup_text(tokenizer.decode(output_ids[0]))[0].strip()
        # Upstream reuses its output tensor and saves the cache before the final token.
        self.last_token = output_ids[:, -1:].clone() if tokenizer.img_sep_token_id is not None else None
        cached_tokens = self.cache.get_seq_length() if hasattr(self.cache, "get_seq_length") else self.cache[0][0].shape[-2]
        next_tokens = self.frame_ids.shape[-1] + (self.last_token is not None)
        return score, answer, cached_tokens + next_tokens + self.max_new_tokens > self.context_tokens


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
    from mmassist.eval.runners.stream_inference import StreamProcessor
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
    processor = StreamProcessor(tokenizer, tokenizer.chat_formatter, fps)
    return ProAssistStream(
        config, processor, encoder, model, fps=fps, prompt=prompt, threshold=threshold,
        max_new_tokens=max_new_tokens, context_tokens=min(context_tokens, config.max_seq_len),
    )


def create_app(model: Model, *, vision_check: bool = False) -> web.Application:
    return create_stream_app(
        model,
        pipeline_id="proassist",
        frame_buffer=1,
        work_unit="frame",
        count_field="frames_processed",
        score_name="not_talk_probability",
        score_unit="probability",
        mode="vision-check" if vision_check else "full",
    )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", required=True, type=Path, help="Local ProAssist source directory")
    parser.add_argument("--model", required=True, type=Path, help="Local ProAssist-I5 checkpoint directory")
    parser.add_argument("--prompt", default="Describe what you see and what the user is doing.")
    parser.add_argument("--vision-check", action="store_true", help="Encode live frames with SigLIP without loading the LLM")
    parser.add_argument("--device", default="cuda:0")
    parser.add_argument("--fps", type=positive_float, default=2.0, help="Maximum sampled frames per second")
    parser.add_argument("--not-talk-threshold", type=float, default=0.3)
    parser.add_argument("--max-new-tokens", type=int, default=100)
    parser.add_argument("--context-tokens", type=int, default=1024, help="Reset conversation before exceeding this limit")
    parser.add_argument("--bind", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8140)
    args = parser.parse_args()
    repo = args.repo.expanduser().resolve()
    checkpoint = args.model.expanduser()
    if not (repo / "mmassist" / "eval" / "runners" / "stream_inference.py").is_file():
        parser.error("--repo must include ProAssist's streaming inference runner")
    if not (checkpoint / "config.json").is_file() or not args.prompt.strip():
        parser.error("--model must include config.json and --prompt must be nonempty")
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
    web.run_app(create_app(model, vision_check=args.vision_check), host=args.bind, port=args.port, access_log=None)


if __name__ == "__main__":
    main()
