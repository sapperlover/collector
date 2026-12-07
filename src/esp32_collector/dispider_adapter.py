"""Bridge collector frames and return events to the upstream Dispider runtime."""

import argparse
from contextlib import contextmanager
from dataclasses import replace
from io import BytesIO
import logging
from pathlib import Path
import sys
from time import perf_counter

from aiohttp import web

from .collector import positive_float
from .model_adapter import Frame, InferenceResult as Window, MAX_IMAGE_PIXELS, Model, create_stream_app


LOGGER = logging.getLogger(__name__)
FRAME_BUFFER = 24


def load_model(
    checkpoint: Path, prompt: str, device: str, window_seconds: float, use_cache: bool, *,
    mode: str = "streaming",
) -> Model:
    from PIL import Image
    from dispider.streaming import (
        DispiderClipState, DispiderStreamingAdapter, ReleasedPerceptionDecisionReactionBackend,
    )
    import torch

    class JpegAdapter(DispiderStreamingAdapter):
        selected_frames: tuple[int, int] | None = None

        def perceive(self, window):
            with self.decoded_window(window) as decoded:
                return super().perceive(decoded)

        @contextmanager
        def decoded_window(self, window):
            # The upstream sampler holds JPEG references and only decodes the frames it selects.
            self.selected_frames = (window.frames[0].frame_id, window.frames[-1].frame_id)
            images = {}
            try:
                for frame in window.frames:
                    if frame.frame_id not in images:
                        with Image.open(BytesIO(frame.jpeg)) as image:
                            if image.format != "JPEG" or image.width * image.height > MAX_IMAGE_PIXELS:
                                raise ValueError("Invalid or oversized JPEG for Dispider")
                            images[frame.frame_id] = image.convert("RGB")
                yield replace(window, frames=tuple(images[frame.frame_id] for frame in window.frames))
            finally:
                for image in images.values():
                    image.close()

        @torch.inference_mode()
        def push(self, frame, timestamp_s):
            self.selected_frames = None
            started = perf_counter()
            answers = self.session.push_frames((frame,), (timestamp_s,))
            return self.window_result(answers, started)

        @torch.inference_mode()
        def flush(self):
            self.selected_frames = None
            started = perf_counter()
            return self.window_result(self.session.flush(), started)

        def window_result(self, answers, started):
            if self.selected_frames is None:
                return None
            decision = self.decisions[-1]
            return Window(
                *self.selected_frames, decision.timestamp_s, decision.score, decision.triggered,
                (perf_counter() - started) * 1000, answers[0].answer if answers else "",
            )

    class OvoBenchAdapter(JpegAdapter):
        def __init__(self, runtime):
            super().__init__(runtime, prompt)
            self.replay_clips = []
            self.last_window_frames = None

        def perceive(self, window):
            with self.decoded_window(window) as decoded:
                payload = self.runtime.perceive_clip(decoded)
            self.replay_clips.append(DispiderClipState(
                len(self.replay_clips) + 1, window.start_s, window.end_s, window.timestamp_s, payload,
            ))
            self.last_window_frames = self.selected_frames

        def should_respond(self, perception, *, window, history):
            return False

        def window_result(self, answers, started):
            if self.selected_frames is not None:
                return Window(
                    *self.selected_frames, self.replay_clips[-1].timestamp_s, None, False,
                    (perf_counter() - started) * 1000, "",
                )

        @torch.inference_mode()
        def flush(self):
            if self.session.closed:
                return None
            started = perf_counter()
            self.session.flush()
            if self.last_window_frames is None:
                return None
            # The official evaluator calls Reaction without earlier answer positions.
            answer = self.runtime.react(
                tuple(self.replay_clips), question=self.question, committed_trigger_positions=(),
            )
            return Window(
                *self.last_window_frames, self.replay_clips[-1].timestamp_s, None, True,
                (perf_counter() - started) * 1000, answer,
            )

        def reset(self):
            super().reset()
            self.replay_clips.clear()
            self.last_window_frames = None

    runtime = ReleasedPerceptionDecisionReactionBackend.from_pretrained(str(checkpoint), device=device)
    if mode == "ovo-bench":
        adapter = OvoBenchAdapter(runtime)
    else:
        adapter = JpegAdapter(runtime, prompt, enable_decision_kv_cache=use_cache and runtime.cache_capability.supported)
    adapter.session = adapter.new_session(window_seconds=window_seconds)

    class SessionModel:
        def push(self, frame, timestamp_s):
            return adapter.push(frame, timestamp_s)

        def flush(self):
            return adapter.flush()

        def reset(self):
            adapter.session.reset()

        def set_prompt(self, text):
            adapter.question = text
            self.reset()

        def reset_stream(self):
            self.set_prompt(prompt)

    return SessionModel()


def create_app(model: Model, *, max_windows: int = 16, mode: str = "streaming") -> web.Application:
    return create_stream_app(
        model,
        pipeline_id="dispider",
        frame_buffer=FRAME_BUFFER,
        work_unit="window",
        count_field="windows",
        score_name="decision_score",
        score_unit="score",
        max_steps=max_windows if mode == "streaming" and max_windows else None,
        mode=mode if mode == "ovo-bench" else None,
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", required=True, type=Path, help="Path to the Dispider source checkout")
    parser.add_argument("--model", required=True, type=Path, help="Local Dispider checkpoint directory")
    parser.add_argument("--prompt", required=True, help="Instruction monitored for each video session")
    parser.add_argument("--device", default="cuda:0")
    parser.add_argument("--window-seconds", type=positive_float, default=16.0)
    parser.add_argument("--max-windows", type=int, default=16, help="Reset after this many windows (0 disables resets)")
    parser.add_argument("--decision-kv-cache", choices=("auto", "off"), default="auto")
    parser.add_argument("--mode", choices=("streaming", "ovo-bench"), default="streaming",
                        help="In ovo-bench mode, generate one answer at the end of replay")
    parser.add_argument("--bind", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8139)
    args = parser.parse_args()
    repo = args.repo.expanduser().resolve()
    checkpoint = args.model.expanduser()
    if not (repo / "dispider" / "streaming").is_dir():
        parser.error("--repo must include Dispider's streaming package")
    if not checkpoint.is_dir() or not args.prompt.strip():
        parser.error("--model must be a local directory and --prompt must be nonempty")
    if args.max_windows < 0 or not 1 <= args.port <= 65535:
        parser.error("--max-windows must be nonnegative and --port must be between 1 and 65535")
    sys.path.insert(0, str(repo))
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    LOGGER.info("Loading Dispider from %s on %s", repo, args.device)
    model = load_model(checkpoint, args.prompt, args.device, args.window_seconds,
                       args.decision_kv_cache == "auto", mode=args.mode)
    web.run_app(create_app(model, max_windows=args.max_windows, mode=args.mode),
                host=args.bind, port=args.port, access_log=None)


if __name__ == "__main__":
    main()
