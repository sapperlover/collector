"""Compute local evaluation scores from completed recordings."""

from collections import Counter, defaultdict
from collections.abc import Iterable
import math
import re
from statistics import median


def tokens(text: str) -> list[str]:
    return re.findall(r"\w+", text.casefold())


def classify(text: str, target: dict):
    normalized = text.casefold().strip().strip(" .!?()[]")
    kind = target["kind"]
    if kind == "choice":
        for index, option in enumerate(target.get("options", ())):
            if tokens(option) == tokens(text):
                return chr(ord("A") + index)
        match = re.match(r"^(?:(?:answer|option)\s*[:=]?\s*)?([a-z])(?:$|[).:])", normalized)
        return match[1].upper() if match else None
    if kind == "count":
        match = re.search(r"(?<![\w.])-?\d+(?![\w.])", normalized)
        return int(match[0]) if match else None
    # In HoloAssist the positive class is a mistake. Other binary tasks use yes/no.
    word = next(iter(tokens(normalized)), "")
    if word in ("yes", "mistake", "incorrect", "true"):
        return True
    if word in ("no", "correct", "false"):
        return False
    return None


def token_f1(text: str, reference: str) -> float:
    prediction, expected = Counter(tokens(text)), Counter(tokens(reference))
    total = sum(prediction.values()) + sum(expected.values())
    return 2 * sum((prediction & expected).values()) / total if total else 0.0


def source_time(event: dict, frame_times: list[int]) -> float | None:
    frame = event.get("frame_id", event.get("frame_end_id", 0))
    return frame_times[frame - 1] / 1e9 if 0 < frame <= len(frame_times) else None


def score_records(records: Iterable[dict]) -> dict:
    groups = defaultdict(Counter)
    statuses = Counter()
    predictions = []
    measurements = defaultdict(list)

    for record in records:
        dataset, pipeline = record["dataset"], record["pipeline"]
        status = record["status"]
        statuses[status] += 1
        targets = record["targets"]
        events = record["events"]
        frame_times = record["frame_times_ns"]
        values = [(source_time(event, frame_times), event["payload"]["text"]) for event in events
                  if event["type"] == "message" and event["payload"]["text"].strip()]
        used = set()
        for target in targets:
            start, end = target["start_s"], target["end_s"]
            candidates = [] if status != "completed" else [
                (i, ts, value) for i, (ts, value) in enumerate(values)
                if i not in used and ((ts is None and len(targets) == 1) or
                                      (ts is not None and start <= ts <= end))
            ]
            if candidates:
                index, when, text = candidates[-1]
                used.add(index)
            else:
                when, text = None, ""
            group = groups[(dataset, pipeline, target["task"], target["kind"])]
            group["targets"] += 1
            group["answered"] += bool(text)
            expected = target["expected"]
            if target["kind"] == "text":
                predicted = None
                score = token_f1(text, expected)
                correct = bool(text) and tokens(text) == tokens(expected)
            else:
                predicted = classify(text, target) if text else None
                correct = predicted is not None and predicted == expected
                score = float(correct)
                if target["kind"] == "binary":
                    group["tp"] += bool(predicted is True and expected)
                    group["fp"] += bool(predicted is True and not expected)
                    group["fn"] += bool(predicted is not True and expected)
            group["exact"] += correct
            group["score"] += score
            predictions.append({
                "dataset": dataset, "pipeline": pipeline, "case_id": record["id"], "target_id": target["id"],
                "task": target["task"], "status": status, "expected": expected, "answer": text or None,
                "media_time_s": when, "parsed_answer": predicted, "score": score,
            })

        for event in events:
            if event["type"] == "metric":
                payload = event["payload"]
                key = dataset, pipeline, payload["stage"], payload["name"], payload["unit"]
                measurements[key].append(payload["value"])
            for name in ("capture_to_return_ms", "upload_to_return_ms", "submit_to_return_ms"):
                if name in event:
                    measurements[(dataset, pipeline, event["type"], name, "ms")].append(event[name])
        for name, value in record.get("stats", {}).items():
            if name.endswith("_ms") and value is not None:
                measurements[(dataset, pipeline, "case", name, "ms")].append(value)

    quality = []
    for (dataset, pipeline, task, kind), group in sorted(groups.items()):
        total = group["targets"]
        row = dict(dataset=dataset, pipeline=pipeline, task=task, kind=kind, targets=total,
                   answered=group["answered"], coverage=group["answered"] / total)
        if kind == "text":
            row.update(token_f1=group["score"] / total, exact_match=group["exact"] / total)
        else:
            row["accuracy"] = group["exact"] / total
        if kind == "binary":
            tp, fp, fn = group["tp"], group["fp"], group["fn"]
            row["precision"] = tp / (tp + fp) if tp + fp else None
            row["recall"] = tp / (tp + fn) if tp + fn else None
            row["f1"] = 2 * tp / (2 * tp + fp + fn) if tp + fp + fn else None
        quality.append(row)

    telemetry = []
    for (dataset, pipeline, stage, name, unit), values in sorted(measurements.items()):
        ordered = sorted(values)
        telemetry.append(dict(dataset=dataset, pipeline=pipeline, stage=stage, name=name, unit=unit,
                              samples=len(values), mean=sum(values) / len(values), p50=median(values),
                              p95=ordered[math.ceil(0.95 * len(values)) - 1]))
    return {"case_status": dict(statuses), "quality": quality, "telemetry": telemetry, "predictions": predictions}
