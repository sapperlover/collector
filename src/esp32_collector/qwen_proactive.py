"""Use Qwen as a streaming assistant with model-scheduled checks."""

from collections import deque
from contextlib import ExitStack
from dataclasses import dataclass
import json
import math
import re
from time import perf_counter

from .model_adapter import Frame, InferenceResult, InvalidImage, create_stream_app
from .replay import frame_interval_ns
from .window_adapter import Answer, answer_frames, frame_image


PIPELINE_ID = "qwen-proactive"
MODE = "proactive"
MIN_CHECK_SECONDS = 0.5

PROACTIVE_SYSTEM_PROMPT = """You are a proactive first-person task assistant watching a live egocentric video stream.
Use only the visual observations and conversation available so far.
Keep guidance concise, practical, and directly actionable.
Do not use passive filler such as "Let me know when you're ready" or "Let me know if you need help".
Follow the formatting instructions in each user prompt."""


PLANNER_PROMPT = """You are a proactive first-person task assistant. The images are recent video frames, oldest first.
Use only the observations and conversation available so far. Reply to a pending user request
when you have enough evidence. If a user asked you to watch for something, wait until it happens.
Without a request, speak briefly only when a new development warrants timely practical help,
such as an actionable next step or correction. Stay quiet if the same guidance still applies.
Keep task progress across turns. Use a short interval when something relevant is about to change.
Speak directly. Do not use passive filler such as "Let me know when you're ready" or
"Let me know if you need help".

Return one JSON object with these fields:
{"action":"wait","reply":"","next_check_s":1.0,"focus":"","state":""}
Actions: wait, reply (answer a pending user message), assist (offer new unsolicited help).
Use reply for the words the user should hear. For a multiple-choice question use only the option letter.
Use focus for what to check next, and state for a short updated summary of task progress.
You may omit focus and state to keep their previous values. The check interval is in video seconds.
The following context contains observations and dialogue."""


PROBE_PROMPT = """Decide whether the proactive assistant should speak right now.
If there is a pending user message, answer Yes when the current visual observations are sufficient
to answer it. Otherwise answer Yes only when a new step from task_knowledge, a mistake, or timely
practical guidance should be spoken now, and do not repeat previous guidance.
Answer only Yes or No.
The following context contains observations, task knowledge, and dialogue."""


REPLY_PREFIX = '{"reply": "'

REPLY_PROMPT = """You are a proactive first-person task assistant guiding the user step by step.
Use the observed video, task_knowledge (if provided), and dialogue to speak ONE short, actionable
sentence right now (next concrete step, correction, or direct answer). Do not repeat an instruction
already given in dialogue. Do not use passive filler such as "Let me know when you're ready" or
"Let me know if you need help".
For a multiple-choice question, reply with only the option letter.

Return one JSON object with "reply" as the FIRST and REQUIRED non-empty field:
{"reply": "..."}
Optionally include only changed fields among "next_check_s", "focus", and "state".
Omit fields that should keep their previous values. The check interval is in video seconds.
The following context contains observations, task knowledge, and dialogue."""


@dataclass(frozen=True)
class Plan:
    action: str
    reply: str
    next_check_s: float
    focus: str | None
    state: str | None


def parse_plan(text: str, *, fallback: float, maximum: float, minimum: float = MIN_CHECK_SECONDS) -> Plan | None:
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
        min(maximum, max(minimum, delay)),
        focus.strip()[:400] if isinstance(focus, str) else None,
        state.strip()[:1200] if isinstance(state, str) else None,
    )


def parse_diff_reply(text: str, *, fallback_delay: float, minimum: float,
                     maximum: float) -> Plan | None:
    raw = text.strip()
    if not raw:
        return None
    start = raw.find("{")
    data = None
    if start >= 0:
        try:
            data, _ = json.JSONDecoder().raw_decode(raw, start)
        except ValueError:
            data = None
    if isinstance(data, dict):
        reply = data.get("reply")
        delay = data.get("next_check_s")
        if type(delay) is not int and (type(delay) is not float or not math.isfinite(delay)):
            delay = fallback_delay
        focus, state = (data.get(key) for key in ("focus", "state"))
        focus_val = focus.strip()[:400] if isinstance(focus, str) else None
        state_val = state.strip()[:1200] if isinstance(state, str) else None
        if not isinstance(reply, str) or not reply.strip():
            if focus_val is not None or state_val is not None or "next_check_s" in data:
                return Plan("wait", "", min(maximum, max(minimum, delay)), focus_val, state_val)
            return None
        action = data.get("action")
        if action not in ("wait", "reply", "assist"):
            action = "reply"
        return Plan(
            action, reply.strip()[:4096], min(maximum, max(minimum, delay)),
            focus_val, state_val,
        )
    if raw.startswith(("{", "[")):
        return None
    return Plan("reply", raw[:4096], min(maximum, max(minimum, fallback_delay)), None, None)


def _word_tokens(text: str) -> set[str]:
    return set(re.findall(r"\w+", text.casefold()))


def _token_jaccard(first: str, second: str) -> float:
    a, b = _word_tokens(first), _word_tokens(second)
    if not a or not b:
        return 0.0
    return len(a & b) / len(a | b)


class ProactiveStream:
    def __init__(
        self, answer: Answer | None, *, window_frames: int, fps: float, check_seconds: float,
        max_check_seconds: float, history_turns: int, min_assist_gap: float, kv_cache=None,
        min_check_seconds: float = MIN_CHECK_SECONDS, decision_mode: str = "auto",
        speak_threshold: float = 0.5, rearm_threshold: float = 1.0, clip_frames: int = 1,
        dedup_jaccard: float = 0.6,
    ):
        if (answer is None) == (kv_cache is None):
            raise ValueError("Provide either a window model or a visual KV cache")
        if decision_mode not in ("auto", "probe", "json"):
            raise ValueError("decision_mode must be auto, probe, or json")
        if not (0.0 <= speak_threshold <= 1.0 and 0.0 <= rearm_threshold <= 1.0):
            raise ValueError("Thresholds must be between 0 and 1")
        if not (0.0 <= dedup_jaccard <= 1.0):
            raise ValueError("dedup_jaccard must be between 0 and 1")
        if clip_frames < 1:
            raise ValueError("clip_frames must be a positive frame count")
        if decision_mode == "auto":
            decision_mode = "probe" if kv_cache is not None and hasattr(kv_cache, "probe_yes_no") else "json"
        if decision_mode == "probe" and (kv_cache is None or not hasattr(kv_cache, "probe_yes_no")):
            raise ValueError("Probe decision mode requires a KV cache with probe_yes_no")
        self.answer = answer
        self.kv_cache = kv_cache
        self.sample_interval_ns = frame_interval_ns(fps)
        self.check_seconds = max(min_check_seconds, check_seconds)
        self.min_check_seconds = min_check_seconds
        self.max_check_seconds = max_check_seconds
        self.min_assist_gap = min_assist_gap
        self.decision_mode = decision_mode
        self.speak_threshold = speak_threshold
        self.rearm_threshold = rearm_threshold
        self.clip_frames = clip_frames
        self.dedup_jaccard = dedup_jaccard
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
        self.task_knowledge = ""
        self.focus = self.state = ""
        self.last_assistance = ""
        self.recent_assistant: deque[str] = deque(maxlen=4)
        self.last_reply_at = -math.inf
        self.first_cached_frame = None
        self.prefill_ms = 0.0
        self.armed = True
        self.current_check_seconds = self.check_seconds
        self.pending_clip: list[tuple[Frame, float]] = []
        if self.kv_cache is not None:
            self.kv_cache.reset()

    def append_user_message(self, text: str):
        if text.startswith("Task knowledge:"):
            self.task_knowledge = text
            return
        self.history.append({"role": "user", "text": text})
        self.pending_user = text
        self.new_user_turn = True

    def _is_duplicate_assist(self, reply: str) -> bool:
        normalized = " ".join(reply.casefold().split())
        if normalized == self.last_assistance:
            return True
        if self.dedup_jaccard <= 0.0:
            return False
        return any(_token_jaccard(reply, prev) >= self.dedup_jaccard for prev in self.recent_assistant)

    def _clip_buffering(self) -> bool:
        return (self.kv_cache is not None and self.clip_frames > 1
                and hasattr(self.kv_cache, "append_video_clip"))

    def _flush_pending_clip(self):
        if not self.pending_clip:
            return
        clip, self.pending_clip = self.pending_clip, []
        started = perf_counter()
        try:
            with ExitStack() as stack:
                images = [stack.enter_context(frame_image(frame)) for frame, _ in clip]
                rollover = self.kv_cache.append_video_clip(images, [timestamp for _, timestamp in clip])
        except InvalidImage:
            bad_ids = {frame.frame_id for frame, _ in clip}
            self.frames = deque((item for item in self.frames if item[0].frame_id not in bad_ids),
                                maxlen=self.frames.maxlen)
            raise
        self.prefill_ms += (perf_counter() - started) * 1000
        if self.first_cached_frame is None or rollover:
            self.frames.clear()
            self.frames.extend(clip)
            self.first_cached_frame = clip[0][0].frame_id

    def _cache_stats(self) -> dict:
        if self.kv_cache is None:
            return {}
        stats = {
            "kv_tokens": self.kv_cache.tokens,
            "kv_frames_prefilled": self.kv_cache.frames_prefilled,
            "kv_rollovers": self.kv_cache.rollovers,
            "kv_prefill_ms_since_check": self.prefill_ms,
        }
        self.prefill_ms = 0.0
        return stats

    def push(self, frame: Frame, timestamp_s: float) -> InferenceResult | None:
        slot = frame.timestamp_ns // self.sample_interval_ns
        if slot <= self.last_slot:
            return None
        self.last_slot = slot
        if self.kv_cache is not None:
            if self._clip_buffering():
                self.pending_clip.append((frame, timestamp_s))
                self.frames.append((frame, timestamp_s))
                if (len(self.pending_clip) >= self.clip_frames or self.new_user_turn
                        or (timestamp_s >= self.next_check_at and self.pending_clip)):
                    self._flush_pending_clip()
            else:
                started = perf_counter()
                with frame_image(frame) as image:
                    rollover = self.kv_cache.append_frame(image, timestamp_s)
                self.prefill_ms += (perf_counter() - started) * 1000
                if self.first_cached_frame is None or rollover:
                    self.frames.clear()
                    self.first_cached_frame = frame.frame_id
                self.frames.append((frame, timestamp_s))
        else:
            self.frames.append((frame, timestamp_s))
        if timestamp_s < self.next_check_at and not self.new_user_turn:
            return None

        return self._check(timestamp_s)

    def flush(self) -> InferenceResult | None:
        if not self.pending_clip or (self.pending_user is None and not self.new_user_turn):
            return None
        timestamp_s = self.pending_clip[-1][1]
        self._flush_pending_clip()
        return self._check(timestamp_s)

    def _context_text(self) -> str:
        frames, times = zip(*self.frames)
        context = {
            "frame_times_s": [round(time, 3) for time in times],
            "task_progress": self.state,
            "next_focus": self.focus,
            "dialogue": list(self.history),
            "pending_user_message": self.pending_user,
        }
        if self.task_knowledge:
            context["task_knowledge"] = self.task_knowledge
        return frames, json.dumps(context, ensure_ascii=False)

    def _result_ids(self) -> tuple[int, int]:
        frames = self.frames
        return self.first_cached_frame or frames[0][0].frame_id, frames[-1][0].frame_id

    def _check(self, timestamp_s: float) -> InferenceResult:
        frames, context_text = self._context_text()
        started = perf_counter()
        if self.decision_mode == "probe":
            return self._probe_check(frames, context_text, timestamp_s, started)

        if self.kv_cache is not None:
            raw = self.kv_cache.plan(context_text)
        else:
            try:
                raw = answer_frames(self.answer, frames, f"{PLANNER_PROMPT}\n{context_text}")
            except InvalidImage:
                self.frames.clear()
                raise
        cache_stats = self._cache_stats()

        plan = parse_plan(raw, fallback=self.current_check_seconds, minimum=self.min_check_seconds,
                          maximum=self.max_check_seconds)
        self.new_user_turn = False
        delay = plan.next_check_s if plan else self.current_check_seconds
        if plan is not None:
            self.current_check_seconds = plan.next_check_s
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
            self.recent_assistant.append(reply)
            self.last_reply_at = timestamp_s
        first_id, last_id = self._result_ids()
        return InferenceResult(
            first_id, last_id, timestamp_s, None, bool(reply),
            (perf_counter() - started) * 1000, reply,
            associate_request=action == "reply",
            status_fields={"decision": action, "decision_mode": self.decision_mode,
                           "plan_valid": plan is not None, "next_check_s": delay,
                           "focus": self.focus, **cache_stats},
        )

    def _probe_check(self, frames, context_text: str, timestamp_s: float,
                     started: float) -> InferenceResult:
        prob = min(1.0, max(0.0, self.kv_cache.probe_yes_no(context_text, prompt=PROBE_PROMPT)))
        pending = self.pending_user is not None
        if not pending and not self.armed and prob <= self.rearm_threshold:
            self.armed = True
        triggered = (prob >= self.speak_threshold if pending else
                     self.armed and prob >= self.speak_threshold
                     and timestamp_s - self.last_reply_at >= self.min_assist_gap)

        if not triggered:
            self.new_user_turn = False
            delay = self.current_check_seconds
            self.next_check_at = timestamp_s + delay
            cache_stats = self._cache_stats()
            first_id, last_id = self._result_ids()
            return InferenceResult(
                first_id, last_id, timestamp_s, prob, False,
                (perf_counter() - started) * 1000, "",
                associate_request=False,
                status_fields={"decision": "wait", "decision_mode": "probe",
                               "probe_prob": round(prob, 4), "armed": self.armed,
                               "plan_valid": True, "next_check_s": delay,
                               "focus": self.focus, **cache_stats},
            )

        try:
            raw = self.kv_cache.generate_reply(context_text, prompt=REPLY_PROMPT, assistant_prefix=REPLY_PREFIX)
        except TypeError:
            raw = self.kv_cache.generate_reply(context_text, prompt=REPLY_PROMPT)
        plan = parse_diff_reply(raw, fallback_delay=self.current_check_seconds,
                                minimum=self.min_check_seconds, maximum=self.max_check_seconds)
        self.new_user_turn = False
        if plan is not None:
            if plan.focus is not None:
                self.focus = plan.focus
            if plan.state is not None:
                self.state = plan.state
            self.current_check_seconds = plan.next_check_s
        delay = plan.next_check_s if plan is not None else self.current_check_seconds
        self.next_check_at = timestamp_s + delay
        cache_stats = self._cache_stats()

        action, reply = "wait", ""
        if plan is not None and plan.reply:
            normalized = " ".join(plan.reply.casefold().split())
            if pending:
                action, reply = "reply", plan.reply
                self.pending_user = None
            elif (timestamp_s - self.last_reply_at >= self.min_assist_gap
                  and not self._is_duplicate_assist(plan.reply)):
                action, reply = "assist", plan.reply
                self.armed = False
                self.last_assistance = normalized

        if reply:
            self.history.append({"role": "assistant", "text": reply})
            self.recent_assistant.append(reply)
            self.last_reply_at = timestamp_s
        first_id, last_id = self._result_ids()
        return InferenceResult(
            first_id, last_id, timestamp_s, prob, bool(reply),
            (perf_counter() - started) * 1000, reply,
            associate_request=action == "reply",
            status_fields={"decision": action, "decision_mode": "probe",
                           "probe_prob": round(prob, 4), "armed": self.armed,
                           "plan_valid": plan is not None, "next_check_s": delay,
                           "focus": self.focus, **cache_stats},
        )

    def select_reply(self, plan: Plan, timestamp_s: float) -> tuple[str, str]:
        if not plan.reply or plan.action == "wait":
            return "wait", ""
        if plan.action == "reply" and self.pending_user is not None:
            self.pending_user = None
            return "reply", plan.reply
        normalized = " ".join(plan.reply.casefold().split())
        if timestamp_s - self.last_reply_at < self.min_assist_gap or self._is_duplicate_assist(plan.reply):
            return "wait", ""
        self.last_assistance = normalized
        return "assist", plan.reply


def create_app(
    answer: Answer | None, *, window_frames: int = 4, fps: float = 2.0, check_seconds: float = 1.0,
    max_check_seconds: float = 4.0, history_turns: int = 12, min_assist_gap: float = 2.0,
    kv_cache=None, settings: dict | None = None, min_check_seconds: float = MIN_CHECK_SECONDS,
    decision_mode: str = "auto", speak_threshold: float = 0.5, rearm_threshold: float = 1.0,
    clip_frames: int = 1, dedup_jaccard: float = 0.6,
):
    planner_settings = dict(
        window_frames=window_frames, fps=fps, check_seconds=check_seconds,
        max_check_seconds=max_check_seconds, history_turns=history_turns, min_assist_gap=min_assist_gap,
        decision_mode=decision_mode, speak_threshold=speak_threshold,
        rearm_threshold=rearm_threshold, clip_frames=clip_frames, dedup_jaccard=dedup_jaccard,
    )
    model = ProactiveStream(answer, kv_cache=kv_cache, min_check_seconds=min_check_seconds, **planner_settings)
    planner_settings["decision_mode"] = model.decision_mode
    if min_check_seconds != MIN_CHECK_SECONDS:
        planner_settings["min_check_seconds"] = min_check_seconds
    context_settings = {"proactive_context": "window"}
    if kv_cache is not None:
        context_settings = {"proactive_context": "kv", "kv_cache_tokens": kv_cache.token_budget}
    return create_stream_app(
        model, pipeline_id=PIPELINE_ID, frame_buffer=window_frames, work_unit="window",
        count_field="windows", score_name="planner_score", score_unit="probability", mode=MODE,
        settings={**(settings or {}), **planner_settings, **context_settings},
    )
