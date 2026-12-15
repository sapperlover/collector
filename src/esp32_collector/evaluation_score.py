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
    transport = defaultdict(Counter)
    selection_settings = {}

    for record in records:
        dataset, pipeline = record["dataset"], record["pipeline"]
        replay_mode = record.get("replay_options", {}).get("replay_mode", "realtime")
        key = dataset, pipeline, replay_mode
        options = record.get("replay_options", {})
        selection = options if "frame_selector" in options else None
        if selection_settings.setdefault(key, selection) != selection:
            raise ValueError("Score different frame selection settings in separate files")
        status = record["status"]
        statuses[status] += 1
        targets = record["targets"]
        events = record["events"]
        frame_times = record["frame_times_ns"]
        messages = [event for event in events if event["type"] == "message" and event["payload"]["text"].strip()]
        values = [(source_time(event, frame_times), event["payload"]["text"]) for event in messages]
        by_request = {event["payload"]["request_id"]: value for event, value in zip(messages, values)
                      if "request_id" in event["payload"]}
        used = set()
        for target in targets:
            start, end = target["start_s"], target["end_s"]
            when, text = None, ""
            if status == "completed" and "request_id" in target:
                ts, value = by_request.get(target["request_id"], (None, ""))
                if ts is not None and start <= ts <= end:
                    when, text = ts, value
            elif status == "completed":
                for index in reversed(range(len(values))):
                    ts, value = values[index]
                    if index not in used and ((ts is None and len(targets) == 1) or
                                              (ts is not None and start <= ts <= end)):
                        when, text = ts, value
                        used.add(index)
                        break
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
                "dataset": dataset, "pipeline": pipeline, "case_id": target.get("case_id", record["id"]),
                "target_id": target["id"],
                "task": target["task"], "status": status, "expected": expected, "answer": text or None,
                "media_time_s": when, "parsed_answer": predicted, "score": score,
            })

        for event in events:
            payload = event["payload"]
            if event["type"] == "metric":
                key = dataset, pipeline, payload["stage"], payload["name"], payload["unit"]
                measurements[key].append(payload["value"])
            if event["type"] == "status":
                for name in ("queue_wait_ms", "kv_prefill_ms_since_check"):
                    if name in payload:
                        measurements[(dataset, pipeline, "adapter", name, "ms")].append(payload[name])
            if event["type"] == "message" and record.get("playback_started_mono_ns") is not None:
                received_ns = event.get("received_mono_ns")
                if received_ns is not None:
                    elapsed = (received_ns - record["playback_started_mono_ns"]) / 1e6
                    measurements[(dataset, pipeline, "message", "return_since_replay_start_ms", "ms")].append(elapsed)
            for name in ("capture_to_return_ms", "upload_to_return_ms", "submit_to_return_ms"):
                if name in event:
                    measurements[(dataset, pipeline, event["type"], name, "ms")].append(event[name])
        if replay_mode == "realtime":
            for timestamp_ns, upload_offset_ns in zip(frame_times, record.get("frame_upload_offsets_ns", ())):
                due_ns = timestamp_ns - round(record["start_s"] * 1e9)
                measurements[(dataset, pipeline, "replay", "upload_schedule_delay_ms", "ms")].append(
                    (upload_offset_ns - due_ns) / 1e6,
                )
        stats = record.get("stats", {})
        for name, value in stats.items():
            if name.endswith("_ms") and value is not None:
                measurements[(dataset, pipeline, "case", name, "ms")].append(value)
        if stats.get("replay_ms") and stats.get("media_packet_bytes") is not None:
            totals = transport[(dataset, pipeline, replay_mode)]
            totals["cases"] += 1
            for name in ("frames_sent", "media_packet_bytes", "image_payload_bytes", "replay_ms"):
                totals[name] += stats[name]
            if stats.get("adapter_frames_received") is not None:
                totals["cases_with_adapter_counts"] += 1
                for name in ("adapter_frames_received", "adapter_frames_invalid", "adapter_frames_dropped"):
                    totals[name] += stats[name]
                totals["adapter_max_queue_depth"] = max(
                    totals["adapter_max_queue_depth"], stats.get("adapter_max_queue_depth") or 0,
                )
                for name in ("adapter_frames_processed", "adapter_frames_sampled", "adapter_windows", "adapter_stream_ms"):
                    if stats.get(name) is not None:
                        totals[name] += stats[name]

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
    transport_rows = []
    for (dataset, pipeline, replay_mode), totals in sorted(transport.items()):
        row = dict(dataset=dataset, pipeline=pipeline, **totals)
        settings = selection_settings[dataset, pipeline, replay_mode]
        if settings:
            row["replay_options"] = settings
        if replay_mode != "realtime":
            row.update(replay_mode=replay_mode, media_bytes_per_question=totals["media_packet_bytes"] / totals["cases"])
            transport_rows.append(row)
            continue
        replay_s = totals["replay_ms"] / 1000
        row.update(upload_fps=totals["frames_sent"] / replay_s,
                   media_packet_bps=totals["media_packet_bytes"] * 8 / replay_s)
        if totals["adapter_stream_ms"] > 0:
            elapsed_s = totals["adapter_stream_ms"] / 1000
            if "adapter_frames_processed" in totals:
                row["adapter_processed_fps"] = totals["adapter_frames_processed"] / elapsed_s
            if "adapter_windows" in totals:
                row["adapter_windows_per_s"] = totals["adapter_windows"] / elapsed_s
        transport_rows.append(row)
    return {"case_status": dict(statuses), "quality": quality, "telemetry": telemetry,
            "transport": transport_rows, "predictions": predictions}
