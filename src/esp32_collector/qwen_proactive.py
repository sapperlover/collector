"""Use Qwen as a streaming assistant with model-scheduled checks."""

from collections import deque
from dataclasses import dataclass
import json
import math
from time import perf_counter

from .model_adapter import Frame, InferenceResult, InvalidImage, create_stream_app
from .replay import frame_interval_ns
from .window_adapter import Answer, answer_frames, frame_image


PIPELINE_ID = "qwen-proactive"
MODE = "proactive"
MIN_CHECK_SECONDS = 0.5

PLANNER_PROMPT = """You are a proactive first-person task assistant. The images are recent video frames, oldest first.
Use only the observations and conversation available so far. Reply to a pending user request
when you have enough evidence. If a user asked you to watch for something, wait until it happens.
Without a request, speak briefly only when a new development warrants timely practical help,
such as an actionable next step or correction. Stay quiet if the same guidance still applies.
Keep task progress across turns. Use a short interval when something relevant is about to change.

Return one JSON object with these fields:
{"action":"wait","reply":"","next_check_s":1.0,"focus":"","state":""}
Actions: wait, reply (answer a pending user message), assist (offer new unsolicited help).
Use reply for the words the user should hear. For a multiple-choice question use only the option letter.
Use focus for what to check next, and state for a short updated summary of task progress.
You may omit focus and state to keep their previous values. The check interval is in video seconds.
The following context contains observations and dialogue."""


@dataclass(frozen=True)
class Plan:
    action: str
    reply: str
    next_check_s: float
    focus: str | None
    state: str | None


def parse_plan(text: str, *, fallback: float, maximum: float) -> Plan | None:
    start = text.find("{")
    if start < 0:
        return None
    try:
        data, _ = json.JSONDecoder().raw_decode(text, start)
    except ValueError:
        return None
    if not isinstance(data, dict) or data.get("action") not in ("wait", "reply", "assist"):
        return None
    delay = data.get("next_check_s")
    if type(delay) is not int and (type(delay) is not float or not math.isfinite(delay)):
        delay = fallback
    reply, focus, state = (data.get(key) for key in ("reply", "focus", "state"))
    return Plan(
        data["action"], reply.strip()[:4096] if isinstance(reply, str) else "",
        min(maximum, max(MIN_CHECK_SECONDS, delay)),
        focus.strip()[:400] if isinstance(focus, str) else None,
        state.strip()[:1200] if isinstance(state, str) else None,
    )


class ProactiveStream:
    def __init__(
        self, answer: Answer | None, *, window_frames: int, fps: float, check_seconds: float,
        max_check_seconds: float, history_turns: int, min_assist_gap: float, kv_cache=None,
    ):
        if (answer is None) == (kv_cache is None):
            raise ValueError("Provide either a window model or a visual KV cache")
        self.answer = answer
        self.kv_cache = kv_cache
        self.sample_interval_ns = frame_interval_ns(fps)
        self.check_seconds = check_seconds
        self.max_check_seconds = max_check_seconds
        self.min_assist_gap = min_assist_gap
        self.frames: deque[tuple[Frame, float]] = deque(maxlen=window_frames)
        self.history: deque[dict] = deque(maxlen=history_turns)
        self.reset()

    def reset(self):
        self.frames.clear()
        self.history.clear()
        self.last_slot = -1
        self.next_check_at = 0.0
        self.pending_user: str | None = None
        self.new_user_turn = False
        self.focus = self.state = ""
        self.last_assistance = ""
        self.last_reply_at = -math.inf
        self.first_cached_frame = None
        self.prefill_ms = 0.0
        if self.kv_cache is not None:
            self.kv_cache.reset()

    def append_user_message(self, text: str):
        self.history.append({"role": "user", "text": text})
        self.pending_user = text
        self.new_user_turn = True

    def push(self, frame: Frame, timestamp_s: float) -> InferenceResult | None:
        slot = frame.timestamp_ns // self.sample_interval_ns
        if slot <= self.last_slot:
            return None
        self.last_slot = slot
        if self.kv_cache is not None:
            started = perf_counter()
            with frame_image(frame) as image:
                rollover = self.kv_cache.append_frame(image, timestamp_s)
            self.prefill_ms += (perf_counter() - started) * 1000
            if self.first_cached_frame is None or rollover:
                self.frames.clear()
                self.first_cached_frame = frame.frame_id
        self.frames.append((frame, timestamp_s))
        if timestamp_s < self.next_check_at and not self.new_user_turn:
            return None

        frames, times = zip(*self.frames)
        context = {
            "frame_times_s": [round(time, 3) for time in times],
            "task_progress": self.state,
            "next_focus": self.focus,
            "dialogue": list(self.history),
            "pending_user_message": self.pending_user,
        }
        context_text = json.dumps(context, ensure_ascii=False)
        started = perf_counter()
        cache_stats = {}
        if self.kv_cache is not None:
            raw = self.kv_cache.plan(context_text)
            cache_stats = {
                "kv_tokens": self.kv_cache.tokens, "kv_frames_prefilled": self.kv_cache.frames_prefilled,
                "kv_rollovers": self.kv_cache.rollovers, "kv_prefill_ms_since_check": self.prefill_ms,
            }
            self.prefill_ms = 0.0
        else:
            try:
                raw = answer_frames(self.answer, frames, f"{PLANNER_PROMPT}\n{context_text}")
            except InvalidImage:
                self.frames.clear()
                raise

        plan = parse_plan(raw, fallback=self.check_seconds, maximum=self.max_check_seconds)
        self.new_user_turn = False
        delay = plan.next_check_s if plan else self.check_seconds
        self.next_check_at = timestamp_s + delay
        action, reply = "wait", ""
        if plan is not None:
            if plan.focus is not None:
                self.focus = plan.focus
            if plan.state is not None:
                self.state = plan.state
            action, reply = self.select_reply(plan, timestamp_s)

        if reply:
            self.history.append({"role": "assistant", "text": reply})
            self.last_reply_at = timestamp_s
        return InferenceResult(
            self.first_cached_frame or frames[0].frame_id, frame.frame_id, timestamp_s, None, bool(reply),
            (perf_counter() - started) * 1000, reply,
            associate_request=action == "reply",
            status_fields={"decision": action, "plan_valid": plan is not None,
                           "next_check_s": delay, "focus": self.focus, **cache_stats},
        )

    def select_reply(self, plan: Plan, timestamp_s: float) -> tuple[str, str]:
        if not plan.reply or plan.action == "wait":
            return "wait", ""
        if plan.action == "reply" and self.pending_user is not None:
            self.pending_user = None
            return "reply", plan.reply
        normalized = " ".join(plan.reply.casefold().split())
        if timestamp_s - self.last_reply_at < self.min_assist_gap or normalized == self.last_assistance:
            return "wait", ""
        self.last_assistance = normalized
        return "assist", plan.reply


def create_app(
    answer: Answer | None, *, window_frames: int = 4, fps: float = 2.0, check_seconds: float = 1.0,
    max_check_seconds: float = 4.0, history_turns: int = 12, min_assist_gap: float = 2.0,
    kv_cache=None, settings: dict | None = None,
):
    planner_settings = dict(
        window_frames=window_frames, fps=fps, check_seconds=check_seconds,
        max_check_seconds=max_check_seconds, history_turns=history_turns, min_assist_gap=min_assist_gap,
    )
    model = ProactiveStream(answer, kv_cache=kv_cache, **planner_settings)
    context_settings = {"proactive_context": "window"}
    if kv_cache is not None:
        context_settings = {"proactive_context": "kv", "kv_cache_tokens": kv_cache.token_budget}
    return create_stream_app(
        model, pipeline_id=PIPELINE_ID, frame_buffer=window_frames, work_unit="window",
        count_field="windows", score_name="planner_score", score_unit="probability", mode=MODE,
        settings={**(settings or {}), **planner_settings, **context_settings},
    )
