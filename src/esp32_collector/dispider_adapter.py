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
SAMPLES_PER_WINDOW = 16


def load_model(
    checkpoint: Path, prompt: str, device: str, window_seconds: float, use_cache: bool, *,
    mode: str = "streaming", max_new_tokens: int | None = None,
) -> Model:
    from PIL import Image
    from dispider.streaming import (
        DispiderClipState, DispiderStreamingAdapter, ReleasedPerceptionDecisionReactionBackend, StreamingSession,
    )
    import torch

    class UniformWindowSession(StreamingSession):
        def __init__(self, adapter):
            super().__init__(adapter, adapter, adapter, window_seconds=window_seconds,
                             frames_per_window=SAMPLES_PER_WINDOW)
            self._window_frames: list[tuple[Frame, float]] = []

        def _push_frame(self, frame, timestamp_s):
            events = super()._push_frame(frame, timestamp_s)
            self._window_frames.append((frame, timestamp_s))
            return events

        def _finish_window(self, *, complete):
            duration_s = self.window_seconds
            try:
                if not complete and self._window_frames:
                    # The final frame bounds the shorter interval on end of stream.
                    self.window_seconds = self._window_frames[-1][1] - self._window_start_s
                    self._candidates = self._empty_candidates()
                    for frame, timestamp_s in self._window_frames:
                        self._consider_frame(frame, timestamp_s)
                self._window_frames.clear()
                return super()._finish_window(complete=complete)
            finally:
                self.window_seconds = duration_s

        def reset(self):
            self._window_frames.clear()
            super().reset()

    class JpegAdapter(DispiderStreamingAdapter):
        selected_frames: tuple[int, int] | None = None

        def __init__(self, runtime, question, **kwargs):
            super().__init__(runtime, question, **kwargs)
            self.turns: list[tuple[str, str]] = []
            self.decision_question = self.question

        def append_user_message(self, text):
            text = text.strip()
            if not text:
                raise ValueError("Dispider requires a non-empty message")
            if self.turns:
                history = "\n".join(f"{role}: {content}" for role, content in self.turns)
                self.question = f"Conversation history:\n{history}\n\nUser: {text}"
            else:
                self.question = text
            self.turns.append(("User", text))

        def reset(self):
            super().reset()
            self.decision_question = self.question

        def perceive(self, window):
            with self.decoded_window(window) as decoded:
                return super().perceive(decoded)

        def should_respond(self, perception, *, window, history):
            if self.decision_question != self.question:
                # Upstream Decision state is tied to a single question. Rebuild it
                # from preprocessed clips without replaying frames or emitting replies.
                clips = self.clips
                if clips:
                    self.runtime.reset()
                positions = ()
                for position in range(1, len(clips) + 1):
                    result = self.runtime.decide(
                        clips[:position], question=self.question, committed_trigger_positions=positions,
                        use_cache=self.enable_decision_kv_cache, verify_with_oracle=self.verify_cache_with_oracle,
                    )
                    if result.score > self.threshold:
                        positions += (position,)
                self._committed_trigger_positions = positions
                self._last_decision = None
                self.decision_question = self.question
            return super().should_respond(perception, window=window, history=history)

        @contextmanager
        def decoded_window(self, window):
            # Only decode the JPEGs selected by the window sampler.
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
            elapsed_ms = (perf_counter() - started) * 1000
            answer = answers[0].answer if answers else ""
            if answer:
                if not self.turns:
                    self.turns.append(("User", self.question))
                self.turns.append(("Assistant", answer))
            return Window(
                *self.selected_frames, decision.timestamp_s, decision.score, decision.triggered,
                elapsed_ms, answer,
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

    if max_new_tokens is None:
        max_new_tokens = 1024 if mode == "ovo-bench" else 256
    runtime = ReleasedPerceptionDecisionReactionBackend.from_pretrained(
        str(checkpoint), device=device, generation_kwargs={"max_new_tokens": max_new_tokens},
    )
    if mode == "ovo-bench":
        adapter = OvoBenchAdapter(runtime)
    else:
        adapter = JpegAdapter(runtime, prompt, enable_decision_kv_cache=use_cache and runtime.cache_capability.supported)
    adapter.session = UniformWindowSession(adapter)

    class SessionModel:
        def push(self, frame, timestamp_s):
            return adapter.push(frame, timestamp_s)

        def flush(self):
            return adapter.flush()

        def reset(self):
            adapter.session.reset()

        def set_prompt(self, text):
            adapter.question = text
            adapter.turns.clear()
            self.reset()

        def append_user_message(self, text):
            adapter.append_user_message(text)

        def reset_stream(self):
            self.set_prompt(prompt)

    return SessionModel()


def create_app(model: Model, *, max_windows: int = 0, mode: str = "streaming",
               settings: dict | None = None) -> web.Application:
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
        settings=settings,
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", required=True, type=Path, help="Path to the Dispider source checkout")
    parser.add_argument("--model", required=True, type=Path, help="Local Dispider checkpoint directory")
    parser.add_argument("--prompt", required=True, help="Instruction monitored for each video session")
    parser.add_argument("--device", default="cuda:0")
    parser.add_argument("--window-seconds", type=positive_float, default=16.0)
    parser.add_argument("--max-windows", type=int, default=0, help="Reset after this many windows (0 disables resets)")
    parser.add_argument("--decision-kv-cache", choices=("auto", "off"), default="auto")
    parser.add_argument("--mode", choices=("streaming", "ovo-bench"), default="streaming",
                        help="In ovo-bench mode, generate one answer at the end of replay")
    parser.add_argument("--max-new-tokens", type=int, help="Reaction token limit (streaming: 256, ovo-bench: 1024)")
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
    if args.max_new_tokens is not None and args.max_new_tokens <= 0:
        parser.error("--max-new-tokens must be positive")
    sys.path.insert(0, str(repo))
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    LOGGER.info("Loading Dispider from %s on %s", repo, args.device)
    max_new_tokens = args.max_new_tokens or (1024 if args.mode == "ovo-bench" else 256)
    model = load_model(checkpoint, args.prompt, args.device, args.window_seconds,
                       args.decision_kv_cache == "auto", mode=args.mode, max_new_tokens=max_new_tokens)
    settings = {
        "checkpoint": checkpoint.name, "window_seconds": args.window_seconds,
        "samples_per_window": SAMPLES_PER_WINDOW, "sampling": "uniform",
        "max_windows": args.max_windows, "decision_kv_cache": args.decision_kv_cache,
        "max_new_tokens": max_new_tokens, "initial_prompt": args.prompt,
    }
    web.run_app(create_app(model, max_windows=args.max_windows, mode=args.mode, settings=settings),
                host=args.bind, port=args.port, access_log=None)


if __name__ == "__main__":
    main()
