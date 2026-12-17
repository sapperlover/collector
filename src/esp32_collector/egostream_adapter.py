"""Bridge collector media streams to EgoStream's unified KV-cache memory framework."""

from __future__ import annotations

import argparse
import asyncio
from collections import Counter
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
import copy
from dataclasses import dataclass
import gc
from io import BytesIO
import json
import logging
import math
from pathlib import Path
import shutil
import sys
import tempfile
from time import monotonic_ns, perf_counter
from typing import TYPE_CHECKING, Any, Protocol
from uuid import uuid4

from aiohttp import WSMsgType, web

from .collector import SOCKET_ERRORS, close_socket, positive_float
from .model_adapter import Frame, InvalidImage, MAX_IMAGE_PIXELS, MAX_MEDIA_MESSAGE, SEND_TIMEOUT
from .protocol import VERSION, TextInput, decode_input, decode_packet, stream_identity
from .replay import NS, frame_interval_ns

if TYPE_CHECKING:
    from PIL.Image import Image


LOGGER = logging.getLogger(__name__)
PIPELINE_ID = "egostream"
MODE = "egostream"
COUNTERS = (
    "frames_received",
    "frames_sampled",
    "frames_invalid",
    "frames_dropped",
    "frames_ingested",
    "batches_ingested",
    "windows",
    "answers",
    "errors",
)

PRESET_CONFIGS: dict[str, str] = {
    "stc": "configs/qwen3vl_8b/t11_fifo_sink_hat_stc.json",
    "streamingvlm": "configs/qwen3vl_8b/t4_r02_fifo_sink_streamingvlm.json",
    "prune-intra-cos": "configs/qwen3vl_8b/t4_r11_prune_intra_cos.json",
    "rekv-int8": "configs/qwen3vl_8b/t4_r20_qoff_rekv_int8.json",
    "streamingtom": "configs/qwen3vl_8b/t4_r21_prune_intra_pa_inter_cos_qoff_streamingtom.json",
}


class EgoStreamSession(Protocol):
    def ingest_frames(self, images: Sequence["Image"]) -> dict[str, Any]: ...

    def answer(self, question: str, tail_images: Sequence["Image"] = ()) -> tuple[str, dict[str, Any]]: ...

    def close(self) -> None: ...


SessionFactory = Callable[[str], EgoStreamSession]


@dataclass(frozen=True)
class _FrameWork:
    frame: Frame


@dataclass(frozen=True)
class _QueryWork:
    request: TextInput
    received_ns: int


def parse_resolution(value: str) -> tuple[int, int]:
    parts = value.lower().replace(",", "x").split("x")
    if len(parts) != 2:
        raise argparse.ArgumentTypeError("Resolution must be WIDTHxHEIGHT (e.g. 896x512)")
    try:
        width, height = int(parts[0]), int(parts[1])
    except ValueError as exc:
        raise argparse.ArgumentTypeError("Resolution width and height must be integers") from exc
    if width < 1 or height < 1:
        raise argparse.ArgumentTypeError("Resolution width and height must be positive")
    return width, height


def resolve_egostream_repo(repo: Path | None) -> Path:
    candidates = [repo] if repo is not None else [
        Path.cwd() / "EgoStream",
        Path.home() / "EgoStream",
        Path(__file__).resolve().parents[2] / "EgoStream",
    ]
    for candidate in candidates:
        if candidate is None:
            continue
        resolved = candidate.expanduser().resolve()
        if (resolved / "Caches" / "CacheFactory.py").is_file() and (resolved / "src" / "model_operations.py").is_file():
            return resolved
    raise FileNotFoundError(
        "Could not locate EgoStream repository. Pass --egostream-repo pointing to the EgoStream checkout."
    )


def resolve_config_path(repo: Path, *, policy: str | None, config: Path | None) -> tuple[str, Path]:
    if config is not None:
        resolved = config.expanduser().resolve()
        if not resolved.is_file():
            raise FileNotFoundError(f"EgoStream config not found: {resolved}")
        return policy or resolved.stem, resolved
    selected = policy or "stc"
    if selected not in PRESET_CONFIGS:
        raise ValueError(f"Unknown EgoStream policy {selected!r}; expected one of {', '.join(PRESET_CONFIGS)}")
    resolved = (repo / PRESET_CONFIGS[selected]).resolve()
    if not resolved.is_file():
        raise FileNotFoundError(f"Preset EgoStream config missing: {resolved}")
    return selected, resolved


def decode_jpeg_frame(frame: Frame, target_resolution: tuple[int, int] | None = None):
    from PIL import Image

    try:
        with Image.open(BytesIO(frame.jpeg), formats=("JPEG",)) as image:
            if image.width * image.height > MAX_IMAGE_PIXELS:
                raise InvalidImage("JPEG exceeds the pixel limit")
            rgb = image.convert("RGB")
            if target_resolution is not None and rgb.size != target_resolution:
                resized = rgb.resize(target_resolution, Image.Resampling.BILINEAR)
                rgb.close()
                return resized
            return rgb
    except (OSError, Image.DecompressionBombError) as error:
        raise InvalidImage("Invalid JPEG in the EgoStream input stream") from error


def clean_generated_answer(text: str, special_tokens: Sequence[str] = ("<|im_end|>", "<|endoftext|>")) -> str:
    cleaned = text
    for token in special_tokens:
        if token:
            cleaned = cleaned.replace(token, "")
    return cleaned.strip()


def extract_retrieval_question(prompt: str) -> str:
    """Strip MCQ options and answer-format instructions before KV retrieval."""
    text = prompt.strip()
    if text.lower().startswith("question:"):
        text = text[len("question:"):].strip()
    lines = text.splitlines()
    kept: list[str] = []
    for line in lines:
        stripped = line.strip()
        lower = stripped.lower()
        if (
            lower.startswith("options:")
            or lower.startswith("only give")
            or lower.startswith("answer with")
            or lower.startswith("reply with")
            or (len(stripped) >= 3 and stripped[0] in "ABCDE12345" and stripped[1] in ".)" and stripped[2] == " ")
        ):
            break
        kept.append(stripped)
    stem = " ".join(part for part in kept if part).strip()
    return stem or text


def split_same_size_batches(images: Sequence["Image"]) -> list[list["Image"]]:
    """Split images into contiguous same-size sub-batches for EgoStream's uniform placeholder expansion."""
    batches: list[list["Image"]] = []
    for image in images:
        if not batches or batches[-1][0].size != image.size:
            batches.append([image])
        else:
            batches[-1].append(image)
    return batches


def _cache_stats(cache: Any) -> dict[str, int]:
    live_tokens = int(cache.get_seq_length()) if cache is not None and hasattr(cache, "get_seq_length") else 0
    offloaded_tokens = 0
    if cache is not None and hasattr(cache, "get_offload_stats"):
        try:
            offloaded_tokens = int(cache.get_offload_stats().get("offloaded_tokens", 0))
        except Exception:
            offloaded_tokens = 0
    return {"cache_tokens": live_tokens, "offloaded_tokens": offloaded_tokens}


def _cleanup_cache_offload(cache: Any) -> None:
    if cache is None:
        return
    layers = getattr(cache, "layers", None)
    if layers is not None:
        for layer in layers:
            store = getattr(layer, "offload_store", None)
            if store is not None and hasattr(store, "cleanup"):
                try:
                    store.cleanup()
                except Exception:
                    pass
    store = getattr(cache, "offload_store", None)
    if store is not None and hasattr(store, "cleanup"):
        try:
            store.cleanup()
        except Exception:
            pass


class _LiveEgoStreamSession:
    def __init__(self, runtime: "EgoStreamRuntime", stream_id: str):
        self._runtime = runtime
        self._stream_id = stream_id
        self._temp_dir: Path | None = None
        self._cache_cfg = copy.deepcopy(runtime.cache_cfg)
        if self._cache_cfg.get("enable_disk_offload", False):
            base_dir = runtime.offload_root
            if base_dir is not None:
                base_dir.mkdir(parents=True, exist_ok=True)
            self._temp_dir = Path(
                tempfile.mkdtemp(prefix=f"egostream-{stream_id[:8]}-", dir=str(base_dir) if base_dir else None)
            )
            self._cache_cfg["offload_dir"] = str(self._temp_dir)

        self._cache = runtime._prime_cache_sw(
            model=runtime.model,
            processor=runtime.processor,
            cache_cfg=self._cache_cfg,
            prompt_path=str(runtime.prompt_path),
            verbose=runtime.verbose,
        )

    def ingest_frames(self, images: Sequence["Image"]) -> dict[str, Any]:
        if not images:
            return {**_cache_stats(self._cache), "ingest_ms": 0.0}
        started = perf_counter()
        batches = split_same_size_batches(images)
        self._cache, _, _ = self._runtime._append_frame_batches(
            frame_batches=batches,
            model=self._runtime.model,
            processor=self._runtime.processor,
            cache_instance=self._cache,
            size=self._runtime.target_resolution,
            verbose=self._runtime.verbose,
        )
        return {**_cache_stats(self._cache), "ingest_ms": (perf_counter() - started) * 1000.0}

    def answer(self, question: str, tail_images: Sequence["Image"] = ()) -> tuple[str, dict[str, Any]]:
        import torch

        q_cache = copy.deepcopy(self._cache)
        if hasattr(self._cache, "global_token_counter"):
            q_cache.global_token_counter = self._cache.global_token_counter
        retrieved = False
        try:
            if tail_images:
                q_cache, _, _ = self._runtime._append_frame_batches(
                    frame_batches=split_same_size_batches(tail_images),
                    model=self._runtime.model,
                    processor=self._runtime.processor,
                    cache_instance=q_cache,
                    size=self._runtime.target_resolution,
                    verbose=self._runtime.verbose,
                )
            retrieve_cfg = self._cache_cfg.get("retrieve", {}) or {}
            if bool(retrieve_cfg.get("enabled", False)) and hasattr(q_cache, "retrieve_for_qa"):
                q_cache.retrieve_for_qa(
                    method=retrieve_cfg.get("method", "rekv"),
                    model=self._runtime.model,
                    processor=self._runtime.processor,
                    question=extract_retrieval_question(question),
                    top_k_tokens=retrieve_cfg.get(
                        "top_k_tokens",
                        self._cache_cfg.get("mutable_token_size", 8192),
                    ),
                    block_size_frames=retrieve_cfg.get("block_size_frames", 1),
                    include_live_mutable=retrieve_cfg.get("include_live_mutable", True),
                    max_offloaded_chunks=retrieve_cfg.get("max_offloaded_chunks", None),
                    dtype=torch.bfloat16,
                    device=self._runtime.model.device,
                    verbose=self._runtime.verbose,
                )
                retrieved = True
            if hasattr(q_cache, "set_QA"):
                q_cache.set_QA(True)

            conversation = [{"role": "user", "content": [{"type": "text", "text": question}]}]
            text_inputs = self._runtime.processor.apply_chat_template(
                conversation,
                add_generation_prompt=True,
                tokenize=True,
                return_dict=True,
                return_tensors="pt",
            )
            input_ids = text_inputs["input_ids"].to(self._runtime.model.device)
            raw_text = self._runtime._generate_sw(
                model=self._runtime.model,
                processor=self._runtime.processor,
                cache=q_cache,
                inputs={"input_ids": input_ids},
                max_new_tokens=self._runtime.max_new_tokens,
                temperature=self._runtime.temperature,
                top_p=self._runtime.top_p,
                top_k=self._runtime.top_k,
                repetition_penalty=self._runtime.repetition_penalty,
                ban_eos_steps=self._runtime.ban_eos_steps,
                verbose=self._runtime.verbose,
            )
            stats = {**_cache_stats(q_cache), "retrieved": retrieved}
            return clean_generated_answer(raw_text, self._runtime.special_tokens), stats
        finally:
            _cleanup_cache_offload(q_cache)
            del q_cache
            if torch.cuda.is_available():
                torch.cuda.empty_cache()

    def close(self) -> None:
        import torch

        cache = self._cache
        self._cache = None
        _cleanup_cache_offload(cache)
        del cache
        if self._temp_dir is not None:
            shutil.rmtree(self._temp_dir, ignore_errors=True)
            self._temp_dir = None
        gc.collect()
        if torch.cuda.is_available():
            torch.cuda.empty_cache()


class EgoStreamRuntime:
    """Loads one Qwen3-VL backbone + EgoStream FlexibleCache policy and spawns per-stream sessions."""

    def __init__(
        self,
        *,
        model_path: Path,
        egostream_repo: Path,
        policy: str,
        config_path: Path,
        device: str = "cuda",
        mutable_tokens: int | None = None,
        stc_pruning_ratio: float | None = None,
        target_resolution: tuple[int, int] | None = None,
        max_new_tokens: int = 32,
        temperature: float = 0.01,
        top_p: float = 0.9,
        top_k: int = 0,
        repetition_penalty: float = 1.02,
        ban_eos_steps: int = 1,
        prompt_path: Path | None = None,
        offload_root: Path | None = None,
        verbose: bool = False,
    ):
        import torch
        from PIL import Image
        from transformers import AutoProcessor, Qwen3VLForConditionalGeneration

        repo_str = str(egostream_repo)
        if repo_str not in sys.path:
            sys.path.insert(0, repo_str)

        import src.model_operations as model_ops
        from src.generation_sw import sampling_generation_function_sw
        from src.adakv_attention import configure_adakv_attention

        orig_resize = model_ops.resize_video_frame

        def _pil_aware_resize(frame, size):
            if isinstance(frame, Image.Image):
                if size is not None and frame.size != tuple(size):
                    return frame.resize(tuple(size), Image.Resampling.BILINEAR)
                return frame
            return orig_resize(frame, size)

        model_ops.resize_video_frame = _pil_aware_resize

        raw_cfg = json.loads(config_path.read_text(encoding="utf-8"))
        cache_cfg = copy.deepcopy(raw_cfg["cache"])
        if mutable_tokens is not None:
            if mutable_tokens < 1:
                raise ValueError("--mutable-tokens must be positive")
            cache_cfg["mutable_token_size"] = int(mutable_tokens)
            retrieve_cfg = cache_cfg.get("retrieve")
            if isinstance(retrieve_cfg, dict) and retrieve_cfg.get("enabled"):
                retrieve_cfg["top_k_tokens"] = int(mutable_tokens)
        if stc_pruning_ratio is not None:
            if not 0.0 <= stc_pruning_ratio < 1.0:
                raise ValueError("--stc-pruning-ratio must be in [0, 1)")
            stc_cfg = cache_cfg.setdefault("stc_pruner", {})
            stc_cfg["enabled"] = True
            stc_cfg["pruning_ratio"] = float(stc_pruning_ratio)

        resolved_prompt = prompt_path.expanduser().resolve() if prompt_path is not None else (
            egostream_repo / raw_cfg.get("paths", {}).get("prompt_path", "prompts/ingestion_prompt.txt")
        ).resolve()
        if not resolved_prompt.is_file():
            raise FileNotFoundError(f"Ingestion prompt not found: {resolved_prompt}")

        model_dir = model_path.expanduser().resolve()
        if not (model_dir / "config.json").is_file():
            raise ValueError(f"Expected local Qwen3-VL checkpoint directory with config.json: {model_dir}")

        target = torch.device(device)
        if target.type == "cuda" and not torch.cuda.is_available():
            raise RuntimeError("CUDA is unavailable in this Python process")
        dtype = torch.bfloat16 if (target.type == "cuda" and torch.cuda.is_bf16_supported()) else torch.float32

        self.processor = AutoProcessor.from_pretrained(model_dir, local_files_only=True, trust_remote_code=False)
        try:
            self.model = Qwen3VLForConditionalGeneration.from_pretrained(
                model_dir,
                dtype=dtype,
                device_map={"": target},
                attn_implementation="flash_attention_2",
                local_files_only=True,
                trust_remote_code=False,
            ).eval()
        except Exception:
            self.model = Qwen3VLForConditionalGeneration.from_pretrained(
                model_dir,
                dtype=dtype,
                device_map={"": target},
                local_files_only=True,
                trust_remote_code=False,
            ).eval()

        configure_adakv_attention(model=self.model, cache_cfg=cache_cfg)

        self.policy = policy
        self.config_path = config_path
        self.cache_cfg = cache_cfg
        self.prompt_path = resolved_prompt
        self.target_resolution = target_resolution
        self.max_new_tokens = int(max_new_tokens)
        self.temperature = float(temperature)
        self.top_p = float(top_p)
        self.top_k = int(top_k)
        self.repetition_penalty = float(repetition_penalty)
        self.ban_eos_steps = int(ban_eos_steps)
        self.offload_root = offload_root.expanduser().resolve() if offload_root is not None else None
        self.verbose = bool(verbose)
        self._prime_cache_sw = model_ops._prime_cache_sw
        self._append_frame_batches = model_ops._append_frame_batches_to_existing_cache_sw
        self._generate_sw = sampling_generation_function_sw

        tok = self.processor.tokenizer
        specials = ["<|im_end|>", "<|endoftext|>"]
        if getattr(tok, "eos_token", None):
            specials.append(tok.eos_token)
        self.special_tokens = tuple(dict.fromkeys(specials))

    def settings(self) -> dict[str, Any]:
        return {
            "policy": self.policy,
            "config": self.config_path.name,
            "mutable_tokens": int(self.cache_cfg.get("mutable_token_size", 8192)),
            "stc_enabled": bool((self.cache_cfg.get("stc_pruner") or {}).get("enabled", False)),
            "offload_enabled": bool(self.cache_cfg.get("enable_disk_offload", False)),
            "retrieve_enabled": bool((self.cache_cfg.get("retrieve") or {}).get("enabled", False)),
            "target_resolution": list(self.target_resolution) if self.target_resolution is not None else None,
            "max_new_tokens": self.max_new_tokens,
        }

    def create_session(self, stream_id: str) -> EgoStreamSession:
        return _LiveEgoStreamSession(self, stream_id)


def create_app(
    session_factory: SessionFactory,
    *,
    fps: float = 1.0,
    batch_frames: int = 16,
    target_resolution: tuple[int, int] | None = None,
    settings: dict[str, Any] | None = None,
) -> web.Application:
    def configuration(rate: float, batch: int) -> dict[str, Any]:
        if not math.isfinite(rate) or rate <= 0:
            raise ValueError("fps must be finite and positive")
        if batch < 1:
            raise ValueError("batch_frames must be positive")
        return {
            "mode": MODE,
            "settings": {**(settings or {}), "fps": float(rate), "batch_frames": int(batch)},
        }

    configuration(fps, batch_frames)
    executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix=PIPELINE_ID)
    active: web.WebSocketResponse | None = None
    busy = asyncio.Lock()
    totals = Counter(dict.fromkeys(COUNTERS, 0))

    def stream_config(request: web.Request) -> dict[str, Any]:
        try:
            rate = float(request.query.get("fps", fps))
            batch = int(request.query.get("batch_frames", batch_frames))
            return configuration(rate, batch)
        except ValueError as error:
            raise web.HTTPBadRequest(text=str(error)) from error

    async def health(request: web.Request) -> web.Response:
        config = stream_config(request)
        return web.json_response({"ready": True, "connected": active is not None, **config, **totals})

    async def ingest(request: web.Request) -> web.WebSocketResponse:
        nonlocal active
        config = stream_config(request)
        stream_fps = config["settings"]["fps"]
        stream_batch = config["settings"]["batch_frames"]
        interval_ns = frame_interval_ns(stream_fps)
        if busy.locked():
            raise web.HTTPServiceUnavailable(text="EgoStream adapter already has an active stream")

        async with busy:
            socket = web.WebSocketResponse(
                heartbeat=20,
                compress=False,
                timeout=SEND_TIMEOUT,
                max_msg_size=MAX_MEDIA_MESSAGE,
            )
            await socket.prepare(request)
            active = socket
            loop = asyncio.get_running_loop()
            counts = Counter(dict.fromkeys(COUNTERS, 0))
            queue: asyncio.Queue[_FrameWork | _QueryWork | None] = asyncio.Queue(
                maxsize=max(64, stream_batch * 4)
            )
            max_queue_depth = 0
            session_id = uuid4().hex
            stream_id: str | None = None
            first_received_ns = monotonic_ns()
            last_id, last_ns = 0, -1
            last_sampled_ns: int | None = None
            session: EgoStreamSession | None = None
            last_cache_stats: dict[str, int] = {"cache_tokens": 0, "offloaded_tokens": 0}

            def count(key: str, delta: int = 1) -> None:
                counts[key] += delta
                totals[key] += delta

            async def emit(event_type: str, payload: dict[str, Any], *,
                           query: _QueryWork | None = None,
                           frame_span: tuple[int, int] | None = None) -> None:
                event: dict[str, Any] = {
                    "version": VERSION,
                    "type": event_type,
                    "stream_id": stream_id,
                    "pipeline_id": PIPELINE_ID,
                    "session_id": session_id,
                    "payload": payload,
                }
                if frame_span is not None:
                    event["frame_start_id"], event["frame_end_id"] = frame_span
                if query is not None:
                    event["payload"] = {**payload, "request_id": query.request.request_id}
                await asyncio.wait_for(socket.send_json(event), timeout=SEND_TIMEOUT)

            async def bind(incoming: str) -> None:
                nonlocal stream_id
                if stream_id is None:
                    stream_id = incoming
                    await emit("status", {"state": "ready", **config})
                elif incoming != stream_id:
                    raise ValueError("Stream identity changed")

            def _ensure_session(current_stream: str) -> EgoStreamSession:
                nonlocal session
                if session is None:
                    session = session_factory(current_stream)
                return session

            def _ingest_batch_sync(current_stream: str, frames: list[Frame]) -> dict[str, Any]:
                active_session = _ensure_session(current_stream)
                with ExitStack() as stack:
                    images = [stack.enter_context(decode_jpeg_frame(frame, target_resolution)) for frame in frames]
                    return active_session.ingest_frames(images)

            def _answer_sync(current_stream: str, question: str, tail_frames: list[Frame]) -> tuple[str, dict[str, Any]]:
                active_session = _ensure_session(current_stream)
                with ExitStack() as stack:
                    tail_images = [stack.enter_context(decode_jpeg_frame(frame, target_resolution)) for frame in tail_frames]
                    return active_session.answer(question, tail_images=tail_images)

            async def worker_loop() -> None:
                nonlocal last_cache_stats
                pending_frames: list[Frame] = []
                first_visible_id: int | None = None
                last_visible_frame: Frame | None = None

                async def flush_pending() -> bool:
                    nonlocal last_cache_stats
                    if not pending_frames:
                        return True
                    batch = pending_frames.copy()
                    pending_frames.clear()
                    try:
                        stats = await loop.run_in_executor(executor, _ingest_batch_sync, stream_id, batch)
                    except InvalidImage as error:
                        count("frames_invalid", len(batch))
                        count("errors")
                        await emit("status", {"state": "input_rejected", "detail": str(error)})
                        return False
                    except Exception:
                        count("errors")
                        LOGGER.exception("EgoStream batch ingestion failed")
                        await emit("status", {"state": "inference_error", "detail": "See adapter log"})
                        return False
                    count("frames_ingested", len(batch))
                    count("batches_ingested")
                    last_cache_stats = {
                        "cache_tokens": int(stats.get("cache_tokens", 0)),
                        "offloaded_tokens": int(stats.get("offloaded_tokens", 0)),
                    }
                    ingest_ms = float(stats.get("ingest_ms", 0.0))
                    await emit(
                        "metric",
                        {"stage": "model", "name": "egostream_ingest", "unit": "ms", "value": ingest_ms},
                        frame_span=(batch[0].frame_id, batch[-1].frame_id),
                    )
                    return True

                try:
                    while (item := await queue.get()) is not None:
                        if isinstance(item, _FrameWork):
                            if first_visible_id is None:
                                first_visible_id = item.frame.frame_id
                            last_visible_frame = item.frame
                            pending_frames.append(item.frame)
                            if len(pending_frames) >= stream_batch:
                                await flush_pending()
                            continue

                        if last_visible_frame is None or first_visible_id is None:
                            await emit(
                                "status",
                                {"state": "input_rejected", "detail": "No video frame received yet"},
                                query=item,
                            )
                            continue

                        # Keep partial tail frames out of master_cache; append them only to the per-query clone.
                        tail_snapshot = pending_frames.copy()
                        started_ns = monotonic_ns()
                        span = (first_visible_id, last_visible_frame.frame_id)
                        await emit("status", {"state": "input_applied"}, query=item, frame_span=span)
                        answer_started_ns = monotonic_ns()
                        try:
                            text, q_stats = await loop.run_in_executor(
                                executor, _answer_sync, stream_id, item.request.text, tail_snapshot
                            )
                        except InvalidImage as error:
                            count("frames_invalid", len(tail_snapshot))
                            count("errors")
                            await emit(
                                "status",
                                {"state": "input_rejected", "detail": str(error)},
                                query=item,
                                frame_span=span,
                            )
                            continue
                        except Exception:
                            count("errors")
                            LOGGER.exception("EgoStream QA inference failed")
                            await emit(
                                "status",
                                {"state": "inference_error", "detail": "See adapter log"},
                                query=item,
                                frame_span=span,
                            )
                            continue

                        elapsed_ms = (monotonic_ns() - answer_started_ns) / 1e6
                        count("windows")
                        timing = {"timestamp_s": last_visible_frame.timestamp_ns / NS}
                        visible_frames = counts["frames_ingested"] + len(tail_snapshot)
                        cache_tok = int(q_stats.get("cache_tokens", last_cache_stats["cache_tokens"]))
                        off_tok = int(q_stats.get("offloaded_tokens", last_cache_stats["offloaded_tokens"]))
                        last_cache_stats = {"cache_tokens": cache_tok, "offloaded_tokens": off_tok}
                        await emit(
                            "status",
                            {
                                "state": "window_processed",
                                **timing,
                                "frame_count": visible_frames,
                                "tail_frames": len(tail_snapshot),
                                "cache_tokens": cache_tok,
                                "offloaded_tokens": off_tok,
                                "retrieved": bool(q_stats.get("retrieved", False)),
                                "queue_wait_ms": (started_ns - item.received_ns) / 1e6,
                            },
                            query=item,
                            frame_span=span,
                        )
                        await emit(
                            "metric",
                            {"stage": "model", "name": "egostream_answer", "unit": "ms", "value": elapsed_ms},
                            query=item,
                            frame_span=span,
                        )
                        if text:
                            count("answers")
                            await emit("message", {"text": text, **timing}, query=item, frame_span=span)
                except SOCKET_ERRORS:
                    await close_socket(socket, SEND_TIMEOUT, drain=False)

            worker = asyncio.create_task(worker_loop())
            try:
                async for message in socket:
                    try:
                        if message.type == WSMsgType.BINARY:
                            header, body = decode_packet(message.data)
                            if header.get("kind") == "audio":
                                continue
                            frame = Frame.from_media(header, body)
                            if frame.frame_id <= last_id or frame.timestamp_ns <= last_ns:
                                raise ValueError("Frame order changed")
                            await bind(frame.stream_id)
                            last_id, last_ns = frame.frame_id, frame.timestamp_ns
                            count("frames_received")
                            if last_sampled_ns is None or last_ns // interval_ns > last_sampled_ns // interval_ns:
                                last_sampled_ns = last_ns
                                count("frames_sampled")
                                await queue.put(_FrameWork(frame))
                                max_queue_depth = max(max_queue_depth, queue.qsize())
                        elif message.type == WSMsgType.TEXT:
                            received_ns = monotonic_ns()
                            control = decode_input(message.data)
                            if control.get("type") == "input.end":
                                if stream_id is None or stream_identity(control) != stream_id:
                                    raise ValueError("Invalid end-of-stream marker")
                                await queue.put(None)
                                await worker
                                await emit(
                                    "status",
                                    {
                                        "state": "stream_finished",
                                        "scope": "stream",
                                        "max_queue_depth": max_queue_depth,
                                        "adapter_stream_ms": (monotonic_ns() - first_received_ns) / 1e6,
                                        **last_cache_stats,
                                        **counts,
                                    },
                                )
                                break
                            question = TextInput.from_event(control)
                            await bind(question.stream_id)
                            await queue.put(_QueryWork(question, received_ns))
                            max_queue_depth = max(max_queue_depth, queue.qsize())
                    except (ValueError, RecursionError):
                        if message.type == WSMsgType.BINARY:
                            count("frames_invalid")
                        else:
                            await socket.close(code=1008, message=b"Invalid input message", drain=False)
                            break
            except SOCKET_ERRORS:
                pass
            finally:
                worker.cancel()
                await asyncio.gather(worker, return_exceptions=True)
                if session is not None:
                    closing_session = session
                    session = None
                    await loop.run_in_executor(executor, closing_session.close)
                active = None
                await close_socket(socket, SEND_TIMEOUT, drain=False)
            return socket

    async def shutdown(_app: web.Application) -> None:
        if active is not None:
            await close_socket(active, SEND_TIMEOUT, code=1001, drain=False)

    async def cleanup(_app: web.Application) -> None:
        await asyncio.to_thread(executor.shutdown)

    app = web.Application()
    app.router.add_get("/health", health)
    app.router.add_get("/ingest", ingest)
    app.on_shutdown.append(shutdown)
    app.on_cleanup.append(cleanup)
    return app


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--model", required=True, type=Path, help="Local Qwen3-VL checkpoint directory")
    parser.add_argument("--egostream-repo", type=Path, default=None, help="Path to the EgoStream checkout")
    parser.add_argument("--policy", choices=tuple(PRESET_CONFIGS), default="stc",
                        help="Preset EgoStream memory policy (default: stc)")
    parser.add_argument("--egostream-config", type=Path, default=None,
                        help="Custom EgoStream JSON config file (overrides --policy)")
    parser.add_argument("--fps", type=positive_float, default=1.0,
                        help="Sample one frame per source-time interval (default: 1.0)")
    parser.add_argument("--batch-frames", type=int, default=16,
                        help="Frames buffered per FlexibleCache ingestion batch (default: 16)")
    parser.add_argument("--mutable-tokens", type=int, default=None,
                        help="Override cache.mutable_token_size (and retrieve.top_k_tokens when enabled)")
    parser.add_argument("--stc-pruning-ratio", type=float, default=None,
                        help="Override STC-Pruner visual token pruning ratio (e.g. 0.75)")
    parser.add_argument("--target-resolution", type=parse_resolution, default=None,
                        help="Optional WxH resize before ViT (default: keep incoming JPEG size)")
    parser.add_argument("--max-new-tokens", type=int, default=32, help="Maximum generated answer tokens")
    parser.add_argument("--temperature", type=float, default=0.01)
    parser.add_argument("--top-p", type=float, default=0.9)
    parser.add_argument("--top-k", type=int, default=0)
    parser.add_argument("--repetition-penalty", type=float, default=1.02)
    parser.add_argument("--ban-eos-steps", type=int, default=1)
    parser.add_argument("--prompt-path", type=Path, default=None,
                        help="Override EgoStream ingestion system prompt text file")
    parser.add_argument("--offload-root", type=Path, default=None,
                        help="Root directory for per-stream disk offload caches")
    parser.add_argument("--device", default="cuda")
    parser.add_argument("--host", "--bind", dest="host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8789)
    parser.add_argument("--verbose", action="store_true")
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    if args.batch_frames < 1:
        parser.error("--batch-frames must be positive")
    if args.max_new_tokens < 1:
        parser.error("--max-new-tokens must be positive")

    repo = resolve_egostream_repo(args.egostream_repo)
    policy_name, config_path = resolve_config_path(repo, policy=args.policy, config=args.egostream_config)
    runtime = EgoStreamRuntime(
        model_path=args.model,
        egostream_repo=repo,
        policy=policy_name,
        config_path=config_path,
        device=args.device,
        mutable_tokens=args.mutable_tokens,
        stc_pruning_ratio=args.stc_pruning_ratio,
        target_resolution=args.target_resolution,
        max_new_tokens=args.max_new_tokens,
        temperature=args.temperature,
        top_p=args.top_p,
        top_k=args.top_k,
        repetition_penalty=args.repetition_penalty,
        ban_eos_steps=args.ban_eos_steps,
        prompt_path=args.prompt_path,
        offload_root=args.offload_root,
        verbose=args.verbose,
    )
    app = create_app(
        runtime.create_session,
        fps=args.fps,
        batch_frames=args.batch_frames,
        target_resolution=args.target_resolution,
        settings=runtime.settings(),
    )
    LOGGER.info(
        "EgoStream adapter listening on http://%s:%d/ingest (policy=%s, fps=%g, batch_frames=%d)",
        args.host, args.port, policy_name, args.fps, args.batch_frames,
    )
    web.run_app(app, host=args.host, port=args.port)


if __name__ == "__main__":
    main()
