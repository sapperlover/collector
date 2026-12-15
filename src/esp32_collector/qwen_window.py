"""Use local Qwen vision-language checkpoints for recent-frame question answering."""

from collections.abc import Callable, Sequence
from copy import deepcopy
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from PIL.Image import Image


MODEL_TYPES = {"qwen2_5_vl", "qwen3_vl", "qwen3_5"}


def load_checkpoint(model_path: Path, *, device: str, model_types=MODEL_TYPES):
    if not (model_path / "config.json").is_file():
        raise ValueError("Expected a local checkpoint directory containing config.json")

    import torch
    from transformers import AutoConfig, AutoModelForImageTextToText, AutoProcessor

    target = torch.device(device)
    if target.type == "cuda" and not torch.cuda.is_available():
        raise RuntimeError("CUDA is unavailable in this Python process")
    dtype = torch.float32
    if target.type == "cuda":
        with torch.cuda.device(target):
            dtype = torch.bfloat16 if torch.cuda.is_bf16_supported() else torch.float16
    local = {"local_files_only": True, "trust_remote_code": False}
    config = AutoConfig.from_pretrained(model_path, **local)
    if config.model_type not in model_types:
        raise ValueError(f"Unsupported checkpoint type {config.model_type!r}")
    processor = AutoProcessor.from_pretrained(model_path, **local)
    model = AutoModelForImageTextToText.from_pretrained(
        model_path, config=config, device_map={"": target}, dtype=dtype, use_safetensors=True, **local,
    ).eval()
    return model, processor, target


def load_model(
    model_path: Path, *, device: str, max_new_tokens: int, input_format: str = "image",
) -> Callable[[Sequence["Image"], str], str]:
    if input_format not in ("image", "video"):
        raise ValueError("input_format must be 'image' or 'video'")
    import torch

    model, processor, target = load_checkpoint(model_path, device=device)
    generation = deepcopy(model.generation_config)
    generation.do_sample = False
    generation.temperature = 1.0
    generation.top_p = 1.0
    generation.top_k = 50
    generation.max_new_tokens = max_new_tokens
    template = {"add_vision_id": True}
    if model.config.model_type == "qwen3_5":
        template["enable_thinking"] = False

    def answer(frames: Sequence["Image"], question: str) -> str:
        images = list(frames)
        if input_format == "video" and len(images) >= 2:
            content = [{"type": "video"}, {"type": "text", "text": question}]
        else:
            content = [{"type": "image", "image": image} for image in images]
            content.append({"type": "text", "text": question})
        prompt = processor.apply_chat_template(
            [{"role": "user", "content": content}], tokenize=False, add_generation_prompt=True, **template,
        )
        if input_format == "video" and len(images) >= 2:
            inputs = processor(
                text=[prompt], videos=[images], do_sample_frames=False, return_tensors="pt",
            ).to(target)
        else:
            inputs = processor(text=[prompt], images=images or None, return_tensors="pt").to(target)
        with torch.inference_mode():
            outputs = model.generate(**inputs, generation_config=generation)
        return processor.batch_decode(outputs[:, inputs["input_ids"].shape[1]:], skip_special_tokens=True)[0].strip()

    return answer
