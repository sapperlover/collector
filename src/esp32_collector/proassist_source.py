"""Use HoloAssist source footage with the ProAssist split and dialogue labels."""

from collections.abc import Iterable, Iterator
from dataclasses import replace
from fractions import Fraction
import json
from pathlib import Path

from .evaluation_data import EvaluationCase, PROASSIST_FPS, _arrow_frame_count, _proassist_targets
from .replay import presentation_time


SOURCE_TIMELINE = "source_pts"
SOURCE_SIDE = 384


def source_videos(manifest: Path) -> dict[str, Path]:
    manifest = manifest.expanduser().resolve()
    entries = json.loads(manifest.read_text(encoding="utf-8"))
    if not isinstance(entries, list):
        raise ValueError(f"Expected a list in the HoloAssist source manifest: {manifest}")
    videos = {}
    for entry in entries:
        if not isinstance(entry, dict):
            raise ValueError(f"Invalid entry in the HoloAssist source manifest: {manifest}")
        uid, relative = entry.get("video_name"), entry.get("rel_path")
        if not uid or not relative:
            raise ValueError("HoloAssist source entries need video_name and rel_path")
        path = (manifest.parent / relative).resolve()
        if uid in videos and videos[uid] != path:
            raise ValueError(f"Multiple source paths for {uid}")
        videos[uid] = path
    return {uid: path for uid, path in videos.items() if path.is_file()}


def _source_times(video_path: Path, arrow_path: Path) -> list[float]:
    try:
        import av
    except ImportError as error:
        raise ValueError("Source video replay requires pip install '.[evaluation]'") from error

    try:
        with av.open(str(video_path)) as video:
            if not video.streams.video or not video.streams.video[0].average_rate:
                raise ValueError(f"No video frame rate in {video_path}")
            stream = video.streams.video[0]
            # ProAssist's Arrow preprocessing retains every Nth decoded frame.
            rate = stream.average_rate
            stride = (rate.numerator // rate.denominator) // PROASSIST_FPS
            if stride < 1:
                raise ValueError(f"Source frame rate is too low in {video_path}")
            origin = Fraction(video.start_time or 0, av.time_base)
            times = [float(presentation_time(frame, origin)) for index, frame in enumerate(video.decode(stream))
                     if index % stride == 0]
    except av.FFmpegError as error:
        raise ValueError(f"Cannot decode source video {video_path}: {error}") from error
    if len(times) != _arrow_frame_count(arrow_path) or any(b <= a for a, b in zip(times, times[1:])):
        raise ValueError(f"Source frames do not align with {arrow_path.name}: {video_path}")
    return times


def use_source_videos(cases: Iterable[EvaluationCase], videos: dict[str, Path]) -> Iterator[EvaluationCase]:
    timelines = {}
    for case in cases:
        video_path = videos[case.clip_id]
        if case.media not in timelines:
            timelines[case.media] = _source_times(video_path, case.media)
        times = timelines[case.media]

        def source_time(nominal_s):
            return times[round(nominal_s * PROASSIST_FPS)]

        start, stop = source_time(case.start_s), source_time(case.stop_s)
        references = [(source_time(t["reference_time_s"]), t["expected"], t) for t in case.targets]
        yield replace(
            case, media=video_path, start_s=start, stop_s=stop, media_timeline=SOURCE_TIMELINE,
            prompts=tuple((source_time(time_s), text) for time_s, text in case.prompts),
            targets=_proassist_targets(references, case.id.rsplit(":", 1)[1], start, stop),
        )
