"""Load the curated HoloAssist, OVO-Bench and ProAssist evaluation manifests.

All times exposed by this module are seconds on the source media timeline.  OVO
cases are bounded prefixes: the question is presented when the prefix starts and
playback stops at the scored checkpoint. Selected ProAssist splits follow the
published frame and dialogue boundaries. Reference replies are kept only in
targets.
"""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass, replace
import json
import math
from pathlib import Path
from typing import Any, Collection

from .replay import video_duration


DATASETS = ("ovo-bench", "holoassist", "proassist", "egoschema", "egostream")
PROASSIST_SPLITS = ("train", "val", "test")
PROASSIST_FPS = 2
_EPSILON = 1e-6
_OVO_CHECKPOINT_TASKS = frozenset({"REC", "SSR", "CRR"})
EGOSTREAM_RECALL_ORDER = (
    "instant_recall",
    "short_term_recall",
    "short_mid_term_recall",
    "mid_term_recall",
    "mid_long_term_recall",
    "long_term_recall",
    "ultra_long_term",
)


@dataclass(frozen=True)
class EvaluationCase:
    dataset: str
    id: str
    clip_id: str
    media: Path
    prompt: str
    targets: tuple[dict, ...]
    start_s: float = 0.0
    stop_s: float | None = None
    prompts: tuple[tuple[float, str], ...] = ()
    subset: str | None = None
    split: str | None = None
    media_timeline: str | None = None
    knowledge: str = ""


def load_cases(
    dataset: str, manifest: Path, *, split: str | None = None, proassist_clip_ids: Collection[str] | None = None,
) -> Iterator[EvaluationCase]:
    """Yield evaluation cases from one curated manifest."""
    if dataset not in DATASETS:
        raise ValueError(f"Unknown dataset {dataset!r}; expected one of {', '.join(DATASETS)}")
    if split is not None and (dataset != "proassist" or split not in PROASSIST_SPLITS):
        raise ValueError(f"Invalid dataset split {split!r} for {dataset}")

    manifest_path = Path(manifest).expanduser().resolve()
    records = _read_json(manifest_path)
    if not isinstance(records, list):
        raise ValueError(f"Evaluation manifest must be a JSON array: {manifest_path}")

    if dataset == "ovo-bench":
        yield from _load_ovo(manifest_path, records)
    elif dataset == "holoassist":
        yield from _load_holoassist(manifest_path, records)
    elif dataset == "egoschema":
        yield from _load_egoschema(manifest_path.parent, records)
    elif dataset == "egostream":
        yield from _load_egostream(manifest_path, records)
    else:
        yield from _load_proassist(manifest_path, records, split, proassist_clip_ids)


def _load_egoschema(root: Path, questions: list[dict]) -> Iterator[EvaluationCase]:
    answers = _read_json(root / "subset_answers.json")
    labeled = [question for question in questions if question["q_uid"] in answers]
    if {question["q_uid"] for question in labeled} != answers.keys():
        raise ValueError("EgoSchema questions.json is missing public subset question IDs")
    for question in labeled:
        uid = question["q_uid"]
        media = root / "videos" / f"{uid}.mp4"
        if not media.is_file():
            raise ValueError(f"Missing EgoSchema video for {uid}: {media}")
        options = [question[f"option {index}"] for index in range(5)]
        labels = [_choice_label(index) for index in range(len(options))]
        expected = answers[uid]
        if type(expected) is not int or not 0 <= expected < len(options):
            raise ValueError(f"Invalid EgoSchema answer for {uid}")
        rendered = "\n".join(f"{label}. {option}" for label, option in zip(labels, options))
        prompt = f"{question['question'].strip()}\n{rendered}\nAnswer with only the option letter (A, B, C, D, or E)."
        stop_s = video_duration(media)
        target = _target(uid, "video-qa", "choice", labels[expected], 0.0, stop_s, options=options)
        yield EvaluationCase("egoschema", f"egoschema:{uid}", uid, media, prompt, (target,), stop_s=stop_s)


def _egostream_media(manifest_path: Path, subfolder: str, video_id: str) -> Path:
    candidates = [
        manifest_path.parent / "videos" / subfolder / f"{video_id}.mp4",
        manifest_path.parent.parent / "videos" / subfolder / f"{video_id}.mp4",
        manifest_path.parent / subfolder / f"{video_id}.mp4",
    ]
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    raise ValueError(f"Missing EgoStream video for {subfolder}/{video_id}: {candidates[0]}")


def _load_egostream(manifest_path: Path, records: list[Any]) -> Iterator[EvaluationCase]:
    option_order_path = manifest_path.parent / "egostream_option_order.json"
    option_order = _read_json(option_order_path) if option_order_path.is_file() else {}
    grouped: dict[tuple[str, str], list[tuple[float, str, dict]]] = {}
    media_by_clip: dict[tuple[str, str], Path] = {}

    for record in records:
        if not isinstance(record, dict):
            raise ValueError(f"Invalid EgoStream entry in {manifest_path}")
        video_id = record.get("video_id")
        if not isinstance(video_id, str) or not video_id.strip():
            continue
        subfolder = str(record.get("subfolder") or "").strip()
        aid = str(record.get("annotation_id"))
        question = str(record.get("question", "")).strip()
        correct = str(record.get("correct_answer", record.get("answer", ""))).strip()
        wrong = [str(item).strip() for item in (record.get("wrong_answers") or [])]
        if not question or not correct or not wrong:
            continue

        ordered = option_order.get(aid)
        if isinstance(ordered, list) and correct in ordered:
            options = [str(item) for item in ordered]
        else:
            options = sorted([correct, *wrong])
        expected_idx = options.index(correct)
        labels = [_choice_label(i) for i in range(len(options))]
        rendered = "\n".join(f"{label}. {opt}" for label, opt in zip(labels, options))
        prompt = f"Question: {question}\nOptions:\n{rendered}\nOnly give the best option's letter directly."

        categories = record.get("categories") or []
        primary_category = str(record.get("primary_category") or (categories[0] if categories else "unknown"))
        aqt = record.get("absolute_question_times") or {}
        rqt = record.get("relative_question_times") or {}
        key = (subfolder, video_id)
        if key not in media_by_clip:
            media_by_clip[key] = _egostream_media(manifest_path, subfolder, video_id)

        for regime in EGOSTREAM_RECALL_ORDER:
            raw_time = aqt.get(regime)
            if raw_time is None:
                continue
            query_s = float(raw_time)
            if query_s <= 0:
                continue
            delay_val = rqt.get(regime)
            target = _target(
                f"{aid}:{regime}",
                regime,
                "choice",
                labels[expected_idx],
                0.0,
                query_s,
                options=options,
                answer=correct,
                category=primary_category,
                annotation_id=aid,
                delay_s=float(delay_val) if delay_val is not None else None,
                checkpoint_s=query_s,
            )
            grouped.setdefault(key, []).append((query_s, prompt, target))

    for (subfolder, video_id), items in grouped.items():
        items.sort(key=lambda item: item[0])
        media = media_by_clip[(subfolder, video_id)]
        clip_id = f"{subfolder}/{video_id}" if subfolder else video_id
        prompts = tuple((query_s, prompt) for query_s, prompt, _ in items)
        targets = tuple(
            dict(target, request_id=str(index), case_id=f"egostream:{target['id']}")
            for index, (_, _, target) in enumerate(items, 1)
        )
        yield EvaluationCase(
            dataset="egostream",
            id=f"egostream:video:{clip_id}",
            clip_id=clip_id,
            media=media,
            prompt="",
            targets=targets,
            stop_s=items[-1][0],
            prompts=prompts,
        )


def _load_ovo(manifest_path: Path, records: list[Any]) -> Iterator[EvaluationCase]:
    root = manifest_path.parent
    for record in records:
        if not isinstance(record, dict):
            raise ValueError(f"Invalid OVO manifest entry in {manifest_path}")
        media = _media_path(root, record, "rel_path")
        clip_id = str(record["rel_path"])
        media_end = _duration(record)
        questions = record.get("questions", [])
        if not isinstance(questions, list):
            raise ValueError(f"OVO questions must be a list for {clip_id}")

        for question in questions:
            if not isinstance(question, dict):
                raise ValueError(f"Invalid OVO question in {clip_id}")
            task = str(question.get("task", "")).upper()
            question_id = str(question.get("id"))
            if task in _OVO_CHECKPOINT_TASKS:
                yield from _ovo_checkpoints(media, clip_id, media_end, task, question_id, question)
            elif task:
                case = _ovo_choice(media, clip_id, media_end, task, question_id, question)
                if case is not None:
                    yield case


def group_ovo_by_video(cases: list[EvaluationCase]) -> Iterator[EvaluationCase]:
    videos: dict[str, list[EvaluationCase]] = {}
    for case in cases:
        videos.setdefault(case.clip_id, []).append(case)
    for clip_id, checkpoints in videos.items():
        checkpoints.sort(key=lambda case: case.stop_s)
        yield EvaluationCase(
            dataset="ovo-bench", id=f"ovo-bench:video:{clip_id}", clip_id=clip_id,
            media=checkpoints[0].media, prompt="", stop_s=checkpoints[-1].stop_s,
            prompts=tuple((case.stop_s, case.prompt) for case in checkpoints),
            targets=tuple(dict(target, request_id=str(index), case_id=case.id)
                          for index, case in enumerate(checkpoints, 1) for target in case.targets),
        )


def _ovo_choice(
    media: Path, clip_id: str, media_end: float | None, task: str,
    question_id: str, question: dict[str, Any],
) -> EvaluationCase | None:
    options = question.get("options")
    answer_index = question.get("gt")
    realtime = _number(question.get("realtime"))
    if not isinstance(options, list) or not options or not isinstance(answer_index, int):
        return None
    if realtime is None or not 0 <= answer_index < len(options):
        return None

    stop_s = _bounded_time(realtime, media_end)
    if stop_s is None or stop_s <= 0:
        return None

    options = [str(option) for option in options]
    labels = [_choice_label(index) for index in range(len(options))]
    rendered_options = "; ".join(f"{label}. {option}" for label, option in zip(labels, options)) + ";"
    question_text = str(question.get("question", "")).strip()
    prompt = (
        f"{question_text}\n"
        f"Options: {rendered_options}\n"
        "Only give the best option's letter directly."
    )
    case_id = f"ovo-bench:{task}:{question_id}"
    target = _target(
        question_id,
        task,
        "choice",
        labels[answer_index],
        0.0,
        stop_s,
        options=options,
        answer=str(question.get("answer", "")),
        gt_index=answer_index,
        checkpoint_s=stop_s,
    )
    return EvaluationCase(
        dataset="ovo-bench", id=case_id, clip_id=clip_id, media=media,
        prompt=prompt, targets=(target,), start_s=0.0, stop_s=stop_s,
    )


def _ovo_checkpoints(
    media: Path, clip_id: str, media_end: float | None, task: str,
    question_id: str, question: dict[str, Any],
) -> Iterator[EvaluationCase]:
    test_info = question.get("test_info")
    if not isinstance(test_info, list):
        return

    for index, checkpoint in enumerate(test_info):
        if not isinstance(checkpoint, dict):
            continue
        realtime = _number(checkpoint.get("realtime"))
        stop_s = _bounded_time(realtime, media_end) if realtime is not None else None
        if stop_s is None or stop_s < 0:
            continue

        checkpoint_id = f"{question_id}:{index}"
        case_id = f"ovo-bench:{task}:{checkpoint_id}"
        if task == "REC":
            expected = checkpoint.get("count")
            if not isinstance(expected, int) or isinstance(expected, bool):
                continue
            activity = str(question.get("activity", "")).strip()
            prompt = (
                f"How many times did they {activity}?\n"
                "Only give a number as answer."
            )
            target = _target(
                checkpoint_id, task, "count", expected, 0.0, stop_s,
                activity=activity, checkpoint_s=stop_s,
            )
        elif task == "SSR":
            expected = _binary(checkpoint.get("type"))
            step = str(checkpoint.get("step", "")).strip()
            if expected is None or not step:
                continue
            prompt = (
                f"Is this person performing the tutorial step: {step}\n"
                "Answer Yes or No only."
            )
            target = _target(
                checkpoint_id, task, "binary", expected, 0.0, stop_s,
                step=step, tutorial=question.get("tutorial"), checkpoint_s=stop_s,
            )
        else:
            expected = _binary(checkpoint.get("type"))
            question_text = str(question.get("question", "")).strip()
            if expected is None or not question_text:
                continue
            ask_time = _number(question.get("ask_time"))
            clue_time = _number(question.get("clue_time"))
            prompt = (
                f"{question_text}\n"
                "Is there enough information in the provided video to answer the question? "
                "Answer Yes or No only."
            )
            target = _target(
                checkpoint_id, task, "binary", expected, 0.0, stop_s,
                question=question_text, answer=str(question.get("answer", "")),
                ask_time_s=ask_time, clue_time_s=clue_time,
                checkpoint_s=stop_s,
            )

        yield EvaluationCase(
            dataset="ovo-bench", id=case_id, clip_id=clip_id, media=media,
            prompt=prompt, targets=(target,), start_s=0.0, stop_s=stop_s,
        )


def _load_holoassist(manifest_path: Path, records: list[Any]) -> Iterator[EvaluationCase]:
    root = manifest_path.parent
    annotations = _holoassist_annotations(root)
    annotations_by_video: dict[str, dict[str, Any]] = {}
    for annotation in annotations:
        if isinstance(annotation, dict) and annotation.get("video_name"):
            annotations_by_video[str(annotation["video_name"])] = annotation

    for record in records:
        if not isinstance(record, dict):
            raise ValueError(f"Invalid HoloAssist manifest entry in {manifest_path}")
        video_name = str(record.get("video_name", "")).strip()
        annotation = annotations_by_video.get(video_name)
        if annotation is None:
            continue
        media = _media_path(root, record, "rel_path")
        clip_id = str(record.get("rel_path", video_name))
        media_end = _duration(record, annotation.get("videoMetadata", {}).get("duration"))

        for event in annotation.get("events", []):
            if not isinstance(event, dict) or event.get("label") != "Fine grained action":
                continue
            attributes = event.get("attributes")
            if not isinstance(attributes, dict):
                continue
            correctness = str(attributes.get("Action Correctness", "")).strip()
            if correctness == "Correct Action":
                mistake = False
                label = "CORRECT"
            elif correctness.startswith("Wrong Action"):
                mistake = True
                label = "MISTAKE"
            else:
                continue

            start = _number(event.get("start"))
            end = _number(event.get("end"))
            window = _clip_window(start, end, media_end)
            if window is None:
                continue
            start_s, stop_s = window
            event_id = str(event.get("id"))
            action = _holoassist_action(attributes)
            prompt = (
                f"Was this action performed correctly?\n{action}\n"
                "Answer CORRECT or MISTAKE."
            )
            case_id = f"holoassist:{video_name}:{event_id}"
            target = _target(
                event_id, "fine-grained-action-correctness", "binary", mistake,
                start_s, stop_s, label=label, correctness=correctness, action=action,
                action_explanation=attributes.get("Incorrect Action Explanation"),
                corrected_by=attributes.get("Incorrect Action Corrected by"),
            )
            yield EvaluationCase(
                dataset="holoassist", id=case_id, clip_id=clip_id, media=media,
                prompt=prompt, targets=(target,), start_s=start_s, stop_s=stop_s,
            )


def _load_proassist(
    manifest_path: Path, records: list[Any], split: str | None, clip_ids: Collection[str] | None,
) -> Iterator[EvaluationCase]:
    root = manifest_path.parent
    dialog_cache: dict[Path, dict[str, dict[str, Any]]] = {}
    split_cache: dict[Path, dict] = {}

    for record in records:
        if not isinstance(record, dict):
            raise ValueError(f"Invalid ProAssist manifest entry in {manifest_path}")
        video_uid = str(record.get("video_uid", "")).strip()
        if not video_uid or (clip_ids is not None and video_uid not in clip_ids):
            continue

        dialog_path = _dialog_path(root, record)
        subset = str(record.get("subset", "")).strip() or None
        if split is not None:
            subset_root = root / "processed_data" / subset if subset else dialog_path.parent
            split_path = subset_root / "val_test_split.json"
            if split_path not in split_cache:
                split_cache[split_path] = _read_json(split_path) if split_path.is_file() else {}
            if _proassist_split(record, split_cache[split_path], video_uid) != split:
                continue
            published_dialogs = subset_root / "generated_dialogs" / f"{split}_filtered.json"
            if published_dialogs.is_file():
                dialog_path = published_dialogs
            elif split in ("val", "test"):
                raise ValueError(f"Missing official ProAssist split annotations: {published_dialogs}")
        dialogs = dialog_cache.get(dialog_path)
        if dialogs is None:
            dialogs = _index_dialogs(_read_json(dialog_path))
            dialog_cache[dialog_path] = dialogs
        dialog = dialogs.get(video_uid)
        if dialog is None:
            if split is not None and dialog_path == published_dialogs:
                raise ValueError(f"{video_uid} is missing from {dialog_path}")
            continue

        media = _media_path(root, record, "frame_rel_path")
        clip_id = video_uid
        media_start, media_end = _proassist_bounds(record, dialog)
        conversations = dialog.get("conversations", [])
        if not isinstance(conversations, list):
            continue
        frame_count = _arrow_frame_count(media) if split is not None else None
        inferred_knowledge = str(dialog.get("inferred_knowledge") or "").strip()
        knowledge = f"Task knowledge: {inferred_knowledge}" if inferred_knowledge else ""

        for conversation_index, conversation in enumerate(conversations):
            if not isinstance(conversation, dict):
                continue
            turns = conversation.get("conversation", [])
            if not isinstance(turns, list):
                continue
            if frame_count is None:
                case = _proassist_case(
                    media, clip_id, media_start, media_end, video_uid, conversation_index, turns,
                )
            else:
                case = _proassist_aligned_case(media, video_uid, conversation_index, turns, media_start, frame_count)
            if case is not None:
                yield replace(case, subset=subset, split=split, knowledge=knowledge)


def _proassist_split(record: dict, split_map: dict, video_uid: str) -> str | None:
    declared = record.get("split")
    annotation = split_map.get(video_uid)
    if annotation is not None:
        official = annotation[0]
        if official not in ("val", "test") or (declared in PROASSIST_SPLITS and declared != official):
            raise ValueError(f"Conflicting ProAssist split for {video_uid}: {declared!r} and {official!r}")
        return official
    return declared if declared in PROASSIST_SPLITS else None


def _arrow_frame_count(media: Path) -> int:
    try:
        import pyarrow as pa
    except ImportError as error:
        raise ValueError("ProAssist frame alignment requires pip install '.[evaluation]'") from error
    with pa.memory_map(str(media), "r") as source, pa.ipc.open_stream(source) as reader:
        return sum(batch.num_rows for batch in reader)


def _proassist_aligned_case(
    media: Path, video_uid: str, conversation_index: int, turns: list[Any], media_start: float,
    frame_count: int,
) -> EvaluationCase | None:
    # Match ProAssist's prepare/conversation.py: frame ranges end just before
    # the quantized turn boundary. User text is then consumed with the next frame.
    first_frame = math.floor(media_start * PROASSIST_FPS)
    boundary = first_frame
    prompts = []
    references = []
    for turn in turns:
        if not isinstance(turn, dict) or turn.get("role") not in ("user", "assistant"):
            continue
        time_s = _number(turn.get("time"))
        if time_s is None:
            continue
        boundary = max(boundary + 1, min(math.floor(time_s * PROASSIST_FPS), frame_count - 1))
        if boundary >= frame_count:
            break
        content = str(turn.get("content") or "").strip()
        if not content:
            continue
        if turn["role"] == "user":
            prompts.append((boundary / PROASSIST_FPS, content))
        else:
            references.append(((boundary - 1) / PROASSIST_FPS, content, turn))

    if not references:
        return None

    case_start = first_frame / PROASSIST_FPS
    case_stop = references[-1][0]
    targets = _proassist_targets(references, conversation_index, case_start, case_stop)
    return EvaluationCase(
        dataset="proassist", id=f"proassist:{video_uid}:{conversation_index}", clip_id=video_uid,
        media=media, prompt="", targets=targets, start_s=case_start, stop_s=case_stop,
        prompts=tuple((time_s, text) for time_s, text in prompts if time_s <= case_stop),
    )


def _proassist_case(
    media: Path, clip_id: str, media_start: float, media_end: float | None,
    video_uid: str, conversation_index: int, turns: list[Any],
) -> EvaluationCase | None:
    ordered: list[tuple[str, float, str, dict[str, Any]]] = []
    for turn in turns:
        if not isinstance(turn, dict):
            continue
        role = turn.get("role")
        time_s = _number(turn.get("time"))
        if role not in ("user", "assistant") or time_s is None or not _inside(time_s, media_start, media_end):
            continue
        ordered.append((str(role), float(time_s), str(turn.get("content", "")).strip(), turn))
    if not ordered:
        return None
    ordered.sort(key=lambda turn: turn[1])

    user_turns = [turn for turn in ordered if turn[0] == "user" and turn[2]]
    assistant_turns = [turn for turn in ordered if turn[0] == "assistant" and turn[2]]
    if not assistant_turns:
        return None

    starts_user = ordered[0][0] == "user" and bool(ordered[0][2])
    case_start = ordered[0][1]
    case_stop = max(turn[1] for turn in ordered)
    if media_end is not None:
        case_stop = min(case_stop, media_end)

    if starts_user:
        prompt = ordered[0][2]
        later_users = user_turns[1:]
    else:
        prompt = ""
        later_users = user_turns
    prompts = tuple((time_s, content) for _, time_s, content, _ in later_users)

    references = [(time_s, content, turn) for _, time_s, content, turn in assistant_turns]
    targets = _proassist_targets(references, conversation_index, case_start, case_stop)

    case_id = f"proassist:{video_uid}:{conversation_index}"
    return EvaluationCase(
        dataset="proassist", id=case_id, clip_id=clip_id, media=media,
        prompt=prompt, targets=targets, start_s=case_start, stop_s=case_stop, prompts=prompts,
    )


def _proassist_targets(references, conversation_index, case_start, case_stop) -> tuple[dict, ...]:
    assistant_times = [turn[0] for turn in references]
    targets: list[dict[str, Any]] = []
    for index, (time_s, content, turn) in enumerate(references):
        target_start = case_start if index == 0 else (assistant_times[index - 1] + time_s) / 2.0
        if index == len(references) - 1:
            target_end = case_stop
        else:
            target_end = (time_s + assistant_times[index + 1]) / 2.0
        target_start = max(target_start, case_start)
        target_end = min(max(target_end, target_start), case_stop)
        target = _target(
            f"{conversation_index}:{index}", "assistant-response", "text", content,
            target_start, target_end, reference_time_s=time_s, labels=turn.get("labels", ""),
        )
        targets.append(target)

    return tuple(targets)


def _holoassist_annotations(root: Path) -> list[Any]:
    for name in ("curated_annotations.json", "data-annotation-trainval-v1_1.json"):
        path = root / name
        if path.is_file():
            annotations = _read_json(path)
            if isinstance(annotations, list):
                return annotations
    raise ValueError(f"HoloAssist annotations not found under {root}")


def _dialog_path(root: Path, record: dict[str, Any]) -> Path:
    relative = record.get("dialog_rel_path")
    if relative:
        return (root / str(relative)).resolve()
    subset = str(record.get("subset", "")).strip()
    if not subset:
        raise ValueError(f"ProAssist entry has no dialog path or subset: {record.get('video_uid')}")
    return (root / "processed_data" / subset / "curated_dialogs.json").resolve()


def _index_dialogs(payload: Any) -> dict[str, dict[str, Any]]:
    if isinstance(payload, list):
        entries = payload
    elif isinstance(payload, dict):
        entries = list(payload.values())
    else:
        raise ValueError("ProAssist curated dialogs must be a JSON array or object")
    return {
        str(entry["video_uid"]): entry
        for entry in entries
        if isinstance(entry, dict) and entry.get("video_uid") is not None
    }


def _proassist_bounds(record: dict[str, Any], dialog: dict[str, Any]) -> tuple[float, float | None]:
    metadata = dialog.get("parsed_video_anns")
    if not isinstance(metadata, dict):
        metadata = {}
    start = _number(metadata.get("video_start_time"))
    duration = _number(metadata.get("duration"))
    if duration is None:
        duration = _number(record.get("duration_s"))
    if start is None:
        start = 0.0
    end = start + duration if duration is not None else None
    return float(start), end


def _media_path(root: Path, record: dict[str, Any], key: str) -> Path:
    relative = record.get(key)
    if not relative:
        raise ValueError(f"Manifest entry is missing {key!r}")
    return (root / str(relative)).resolve()


def _duration(record: dict[str, Any], fallback: Any = None) -> float | None:
    ffprobe = record.get("ffprobe")
    if isinstance(ffprobe, dict):
        duration = _number(ffprobe.get("duration_s"))
        if duration is not None:
            return duration
    duration = _number(record.get("duration_s"))
    if duration is not None:
        return duration
    if isinstance(fallback, dict):
        fallback = fallback.get("seconds")
    return _number(fallback)


def _clip_window(start: Any, end: Any, media_end: float | None) -> tuple[float, float] | None:
    start_s = _number(start)
    end_s = _number(end)
    if start_s is None or end_s is None:
        return None
    start_s = max(0.0, float(start_s))
    end_s = float(end_s)
    if media_end is not None:
        end_s = min(end_s, media_end)
    if end_s - start_s <= _EPSILON:
        return None
    return start_s, end_s


def _bounded_time(value: float, media_end: float | None) -> float | None:
    if not math.isfinite(value):
        return None
    value = float(value)
    if value < 0:
        return None
    if media_end is not None:
        value = min(value, media_end)
    return value


def _inside(value: float, media_start: float, media_end: float | None) -> bool:
    return math.isfinite(value) and value >= media_start - _EPSILON and (
        media_end is None or value <= media_end + _EPSILON
    )


def _target(
    target_id: str, task: str, kind: str, expected: Any, start_s: float, end_s: float,
    **extra: Any,
) -> dict[str, Any]:
    target = {
        "id": str(target_id),
        "task": task,
        "kind": kind,
        "expected": expected,
        "start_s": float(start_s),
        "end_s": float(end_s),
    }
    target.update(extra)
    return target


def _choice_label(index: int) -> str:
    if not 0 <= index < 26:
        raise ValueError(f"Choice index out of range: {index}")
    return chr(ord("A") + index)


def _binary(value: Any) -> bool | None:
    if value in (0, False):
        return False
    if value in (1, True):
        return True
    return None


def _number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    value = float(value)
    return value if math.isfinite(value) else None


def _holoassist_action(attributes: dict[str, Any]) -> str:
    parts = []
    for key in ("Verb", "Adjective", "Noun", "adverbial"):
        value = str(attributes.get(key, "")).strip()
        if value and value.casefold() != "none":
            parts.append(value)
    return " ".join(parts) or "the observed fine-grained action"


def _read_json(path: Path) -> Any:
    try:
        with path.open(encoding="utf-8") as source:
            return json.load(source)
    except OSError as error:
        raise ValueError(f"Cannot read evaluation data file {path}: {error}") from error
    except json.JSONDecodeError as error:
        raise ValueError(f"Invalid JSON in evaluation data file {path}: {error}") from error


__all__ = ["DATASETS", "EvaluationCase", "load_cases"]
