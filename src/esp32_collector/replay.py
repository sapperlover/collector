"""Read and replay a local media file on its presentation timeline."""

import asyncio
from array import array
from collections import deque
from collections.abc import AsyncIterator, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import dataclass
from fractions import Fraction
from heapq import merge
from io import BytesIO
import json
import math
from pathlib import Path
import sys
from time import monotonic_ns
from typing import Literal

from .protocol import AUDIO_RATE


NS = 1_000_000_000


class _NoVideoFrames(ValueError):
    pass


class _CheckpointSeekFailed(ValueError):
    pass


def frame_interval_ns(fps: float) -> int:
    return max(1, round(NS / Fraction(fps)))


def add_video_arguments(parser) -> None:
    parser.add_argument("--replay-fps", type=float, help="Sample one frame per interval during file replay")
    parser.add_argument("--max-video-side", type=int, help="Limit the longest side of uploaded JPEGs")
    parser.add_argument("--jpeg-quality", type=int, help="Re-encode uploaded JPEGs at this Pillow quality (1–100)")


def video_options(args) -> dict:
    fps = getattr(args, "replay_fps", None)
    side = getattr(args, "max_video_side", None)
    quality = getattr(args, "jpeg_quality", None)
    if fps is not None and (not math.isfinite(fps) or fps <= 0):
        raise ValueError("--replay-fps must be finite and positive")
    if side is not None and side < 1:
        raise ValueError("--max-video-side must be positive")
    if quality is not None and not 1 <= quality <= 100:
        raise ValueError("--jpeg-quality must be between 1 and 100")
    return {name: value for name, value in (("replay_fps", fps), ("max_video_side", side), ("jpeg_quality", quality))
            if value is not None}


def resolve_replay(path: Path, clip: str | None = None) -> Path:
    """Resolve a media file or a selection from a rel_path manifest."""
    path = path.expanduser().resolve()
    if path.suffix.lower() == ".json":
        entries = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(entries, list) or not entries:
            raise ValueError("Replay manifest must contain a non-empty list of clips")
        paths = []
        for entry in entries:
            relative = entry.get("rel_path") if isinstance(entry, dict) else None
            if not isinstance(relative, str) or not relative.strip() or Path(relative).is_absolute():
                raise ValueError("Each replay manifest entry must have a relative rel_path")
            paths.append(relative)
        if clip is None:
            if len(paths) > 1:
                raise ValueError("Manifest contains multiple clips. Select one with --clip REL_PATH")
            clip = paths[0]
        if paths.count(clip) != 1:
            raise ValueError(f"Expected exactly one manifest entry with rel_path {clip!r}")
        path = (path.parent / clip).resolve()
    elif clip is not None:
        raise ValueError("--clip requires a JSON replay manifest")
    if not path.is_file():
        raise ValueError(f"Replay file does not exist: {path}")
    return path


@dataclass(frozen=True)
class ReplaySample:
    kind: Literal["image", "audio", "text"]
    timestamp_ns: int
    body: bytes

    @property
    def send_at_ns(self) -> int:
        if self.kind == "audio":
            return self.timestamp_ns + len(self.body) // 2 * NS // AUDIO_RATE
        return self.timestamp_ns


def presentation_time(frame, origin: Fraction) -> Fraction:
    if frame.pts is None or frame.time_base is None:
        raise ValueError("Replay media is missing a presentation timestamp")
    return frame.pts * frame.time_base - origin


def video_duration(path: Path) -> float:
    try:
        import av
    except ImportError as error:
        raise ValueError("Video replay requires pip install '.[replay]'") from error

    try:
        with av.open(str(path)) as video:
            if not video.streams.video:
                raise ValueError(f"No video track in {path.name}")
            stream = video.streams.video[0]
            duration = (stream.duration * stream.time_base if stream.duration is not None
                        else Fraction(video.duration or 0, av.time_base))
            if duration <= 0:
                raise ValueError(f"No video duration in {path.name}")
            return float(duration)
    except av.FFmpegError as error:
        raise ValueError(f"Cannot open replay file {path.name}: {error}") from error


def encode_jpeg(image, max_frame_bytes, max_video_side, *, jpeg_quality=None):
    if max_video_side is not None:
        image.thumbnail((max_video_side, max_video_side))
    save_options = {} if jpeg_quality is None else {"quality": jpeg_quality}
    with BytesIO() as jpeg:
        image.save(jpeg, format="JPEG", **save_options)
        if jpeg.tell() > max_frame_bytes:
            raise ValueError("JPEG exceeds the configured size limit")
        return jpeg.getvalue()


def transform_jpeg(jpeg, max_frame_bytes, max_video_side, jpeg_quality):
    from PIL import Image

    with Image.open(BytesIO(jpeg), formats=("JPEG",)) as image:
        if jpeg_quality is None and (max_video_side is None or max(image.size) <= max_video_side):
            return jpeg
        return encode_jpeg(image, max_frame_bytes, max_video_side, jpeg_quality=jpeg_quality)


def center_crop(image, side):
    # Match the crop in ProAssist's source-to-Arrow preprocessing.
    scale = side / min(image.size)
    with image.resize(tuple(max(side, int(length * scale)) for length in image.size)) as resized:
        left, top = ((length - side) // 2 for length in resized.size)
        return resized.crop((left, top, left + side, top + side))


def video_frames(container, stream, origin, start_ns, stop_ns, replay_fps, filter_ns):
    previous_ns = -1
    previous_slot = -1
    interval_ns = frame_interval_ns(replay_fps) if replay_fps is not None else None
    first_ns = start_ns if filter_ns is None else max(start_ns, filter_ns)
    for frame in container.decode(stream):
        timestamp_ns = round(presentation_time(frame, origin) * NS)
        if timestamp_ns < first_ns or timestamp_ns <= previous_ns:
            continue
        if stop_ns is not None and timestamp_ns > stop_ns:
            break
        if interval_ns is not None:
            slot = (timestamp_ns - start_ns) // interval_ns
            if slot <= previous_slot:
                continue
            previous_slot = slot
        previous_ns = timestamp_ns
        yield frame, timestamp_ns - start_ns
    if previous_ns < 0:
        raise _NoVideoFrames("Replay interval contains no video frames")


def _uniform_frames(frames, duration_ns, count, *, interior=False):
    # Pick the frame nearest each evenly spaced target.
    if interior or count == 1:
        targets = [i * duration_ns // (count + 1) for i in range(1, count + 1)]
    else:
        targets = [i * duration_ns // (count - 1) for i in range(count)]
    selected = 0
    last_selected = -1
    previous = None
    for frame, timestamp_ns in frames:
        while selected < count and targets[selected] <= timestamp_ns:
            target = targets[selected]
            nearest = (previous if previous is not None and previous[1] > last_selected
                       and target - previous[1] <= timestamp_ns - target else (frame, timestamp_ns))
            if nearest[1] <= last_selected:
                break
            yield nearest
            last_selected = nearest[1]
            selected += 1
        if selected == count:
            return
        previous = frame, timestamp_ns
    if selected == count - 1 and previous is not None and previous[1] > last_selected:
        yield previous
    else:
        raise ValueError(f"Replay interval cannot supply {count} distinct uniform frames")


def images(container, stream, origin, max_frame_bytes, start_ns, stop_ns, replay_fps=None,
           max_video_side=None, *, jpeg_quality=None, crop_video_side=None,
           filter_ns=None, last_only=False, uniform_frames=None, uniform_interior=False) -> Iterator[ReplaySample]:
    frames = video_frames(container, stream, origin, start_ns, stop_ns, replay_fps, filter_ns)
    if last_only:
        frames = deque(frames, maxlen=1)
    if uniform_frames is not None:
        frames = _uniform_frames(frames, stop_ns - start_ns, uniform_frames, interior=uniform_interior)
    for frame, timestamp_ns in frames:
        with frame.to_image() as image:
            if crop_video_side is not None:
                with center_crop(image, crop_video_side) as cropped:
                    jpeg = encode_jpeg(cropped, max_frame_bytes, None, jpeg_quality=jpeg_quality)
            else:
                jpeg = encode_jpeg(image, max_frame_bytes, max_video_side, jpeg_quality=jpeg_quality)
        yield ReplaySample("image", timestamp_ns, jpeg)


def resampled_frames(container, stream, resampler):
    for frame in container.decode(stream):
        yield from resampler.resample(frame)
    yield from resampler.resample(None)


def audio_samples(container, stream, origin, resampler, start_ns, stop_ns) -> Iterator[ReplaySample]:
    first_sample = -(-start_ns * AUDIO_RATE // NS)
    last_sample = stop_ns * AUDIO_RATE // NS if stop_ns is not None else None
    last_end = 0
    for frame in resampled_frames(container, stream, resampler):
        start = round(presentation_time(frame, origin) * AUDIO_RATE)
        if last_sample is not None and start >= last_sample:
            break
        first = max(start, last_end, first_sample)
        end = start + frame.samples
        last_end = max(last_end, end)
        limit = min(last_sample, end) if last_sample is not None else end
        if first >= limit:
            continue
        pcm = memoryview(frame.planes[0])
        for index in range(first, limit, AUDIO_RATE):
            stop = min(limit, index + AUDIO_RATE)
            body = pcm[(index - start) * 2:(stop - start) * 2].tobytes()
            if sys.byteorder == "big":
                samples = array("h", body)
                samples.byteswap()
                body = samples.tobytes()
            yield ReplaySample("audio", index * NS // AUDIO_RATE - start_ns, body)


def read_media(
    path: Path, include_audio: bool, max_frame_bytes: int, start_ns: int = 0, stop_ns: int | None = None,
    *, replay_fps: float | None = None, max_video_side: int | None = None,
    jpeg_quality: int | None = None, crop_video_side: int | None = None,
    seek_ns: int | None = None, last_only: bool = False, uniform_frames: int | None = None,
    uniform_interior: bool = False,
) -> Iterator[ReplaySample]:
    if path.suffix.lower() == ".arrow":
        if uniform_frames is not None:
            raise ValueError("Uniform frame-count replay needs a video file")
        from .arrow_replay import arrow_images

        frames = arrow_images(
            path, max_frame_bytes, start_ns=start_ns, stop_ns=stop_ns, replay_fps=replay_fps,
        )
        if last_only:
            frames = deque(frames, maxlen=1)
        for timestamp_ns, jpeg in frames:
            if max_video_side is not None or jpeg_quality is not None:
                jpeg = transform_jpeg(jpeg, max_frame_bytes, max_video_side, jpeg_quality)
            yield ReplaySample("image", timestamp_ns - start_ns, jpeg)
        return

    try:
        import av
    except ImportError as error:
        raise ValueError("Dataset replay requires the replay extra (pip install '.[replay]')") from error

    try:
        with av.open(str(path)) as video:
            if not video.streams.video:
                raise ValueError("Replay file has no video track")
            origin = Fraction(video.start_time or 0, av.time_base)
            offset = round((origin + Fraction(start_ns, NS)) * av.time_base)
            if seek_ns is not None and seek_ns > start_ns:
                # Round down so a keyframe just after the sampling boundary cannot be selected.
                checkpoint_offset = math.floor((origin + Fraction(seek_ns, NS)) * av.time_base)
                try:
                    video.seek(checkpoint_offset, backward=True)
                except av.FFmpegError as error:
                    raise _CheckpointSeekFailed from error
            elif start_ns:
                video.seek(offset, backward=True)
            picture = images(video, video.streams.video[0], origin, max_frame_bytes, start_ns, stop_ns,
                             replay_fps, max_video_side, jpeg_quality=jpeg_quality,
                             crop_video_side=crop_video_side, filter_ns=None if last_only else seek_ns,
                             last_only=last_only, uniform_frames=uniform_frames, uniform_interior=uniform_interior)
            if include_audio and video.streams.audio:
                # Read each track independently so samples can be merged by send time.
                with av.open(str(path)) as audio:
                    if start_ns:
                        audio.seek(offset, backward=True)
                    resampler = av.AudioResampler(format="s16", layout="mono", rate=AUDIO_RATE)
                    sound = audio_samples(audio, audio.streams.audio[0], origin, resampler, start_ns, stop_ns)
                    yield from merge(picture, sound, key=lambda sample: sample.send_at_ns)
            else:
                yield from picture
    except ImportError as error:
        raise ValueError("Dataset replay requires the replay extra (pip install '.[replay]')") from error
    except av.FFmpegError as error:
        raise ValueError(f"Cannot decode replay file {path.name}: {error}") from error


def _checkpoint_attempt(
    path: Path, max_frame_bytes: int, start_ns: int, stop_ns: int, window_frames: int,
    window_interval_ns: int, replay_fps: float | None, max_video_side: int | None,
    jpeg_quality: int | None, seek_ns: int | None, first_window_slot: int,
) -> list[ReplaySample]:
    source = read_media(
        path, False, max_frame_bytes, start_ns, stop_ns, replay_fps=replay_fps,
        max_video_side=max_video_side, jpeg_quality=jpeg_quality, seek_ns=seek_ns,
    )
    selected: deque[ReplaySample] = deque(maxlen=window_frames)
    # An upload slot can overlap the previous window slot. The early frames only
    # establish the upload slot's first frame and cannot be selected for that window.
    previous_slot = first_window_slot - 1
    try:
        for sample in source:
            slot = sample.timestamp_ns // window_interval_ns
            if slot <= previous_slot:
                continue
            previous_slot = slot
            selected.append(sample)
    except _NoVideoFrames:
        pass
    finally:
        source.close()
    return list(selected)


def last_checkpoint_frame(path, max_frame_bytes, start_ns, stop_ns, max_video_side, jpeg_quality):
    options = dict(max_video_side=max_video_side, jpeg_quality=jpeg_quality, last_only=True)
    try:
        with closing(read_media(path, False, max_frame_bytes, start_ns, stop_ns, seek_ns=stop_ns, **options)) as samples:
            return next(samples)
    except (_CheckpointSeekFailed, _NoVideoFrames):
        with closing(read_media(path, False, max_frame_bytes, start_ns, stop_ns, **options)) as samples:
            return next(samples)


async def uniform_samples(
    path: Path, *, max_frame_bytes: int, start_s: float, stop_s: float, uniform_frames: int,
    max_video_side: int | None = None, crop_video_side: int | None = None, jpeg_quality: int | None = None,
    uniform_interior: bool = False,
) -> AsyncIterator[ReplaySample]:
    """Uniformly sample the full interval before any upload, without real-time pacing."""
    if uniform_frames == 0:
        return
    frames = await asyncio.to_thread(
        lambda: list(read_media(path, False, max_frame_bytes, round(start_s * NS), round(stop_s * NS),
                                max_video_side=max_video_side, crop_video_side=crop_video_side,
                                jpeg_quality=jpeg_quality, uniform_frames=uniform_frames,
                                uniform_interior=uniform_interior)),
    )
    for sample in frames:
        yield sample


async def checkpoint_samples(
    path: Path, *, max_frame_bytes: int, start_s: float, stop_s: float, window_frames: int,
    window_fps: float | None, replay_fps: float | None = None, max_video_side: int | None = None,
    jpeg_quality: int | None = None,
) -> AsyncIterator[ReplaySample]:
    """Return recent sampled frames, or the last source frame when window_fps is None."""
    if not math.isfinite(start_s) or not math.isfinite(stop_s):
        raise ValueError("start_s and stop_s must be finite")
    if not isinstance(window_frames, int) or isinstance(window_frames, bool) or window_frames < 1:
        raise ValueError("window_frames must be a positive frame count")
    if window_fps is not None and (not math.isfinite(window_fps) or window_fps <= 0):
        raise ValueError("window_fps must be finite and positive")
    if replay_fps is not None and (not math.isfinite(replay_fps) or replay_fps <= 0):
        raise ValueError("replay_fps must be finite and positive")
    if max_video_side is not None and max_video_side < 1:
        raise ValueError("max_video_side must be positive")
    if jpeg_quality is not None and not 1 <= jpeg_quality <= 100:
        raise ValueError("jpeg_quality must be between 1 and 100")

    start_ns = round(start_s * NS)
    stop_ns = round(stop_s * NS)
    if stop_ns < start_ns:
        return
    if window_fps is None:
        if window_frames != 1 or replay_fps is not None:
            raise ValueError("Last-frame replay requires one source frame without frame-rate sampling")
        yield await asyncio.to_thread(
            last_checkpoint_frame, path, max_frame_bytes, start_ns, stop_ns, max_video_side, jpeg_quality,
        )
        return
    window_interval_ns = frame_interval_ns(window_fps)

    if path.suffix.lower() == ".arrow":
        frames = await asyncio.to_thread(
            _checkpoint_attempt, path, max_frame_bytes, start_ns, stop_ns, window_frames,
            window_interval_ns, replay_fps, max_video_side, jpeg_quality, None, 0,
        )
        for sample in frames:
            yield sample
        return

    upload_interval_ns = frame_interval_ns(replay_fps) if replay_fps is not None else None
    last_window_slot = (stop_ns - start_ns) // window_interval_ns
    earliest_window_slot = max(0, last_window_slot - window_frames + 1)
    while True:
        slot_start_ns = earliest_window_slot * window_interval_ns
        if upload_interval_ns is not None:
            slot_start_ns = slot_start_ns // upload_interval_ns * upload_interval_ns
        seek_ns = start_ns + slot_start_ns
        try:
            frames = await asyncio.to_thread(
                _checkpoint_attempt, path, max_frame_bytes, start_ns, stop_ns, window_frames,
                window_interval_ns, replay_fps, max_video_side, jpeg_quality, seek_ns, earliest_window_slot,
            )
        except _CheckpointSeekFailed:
            earliest_window_slot = 0
            continue
        if len(frames) >= window_frames or earliest_window_slot == 0:
            break
        covered_slots = last_window_slot - earliest_window_slot + 1
        earliest_window_slot = max(0, earliest_window_slot - covered_slots)

    for sample in frames:
        yield sample


async def replay_samples(
    path: Path, *, include_audio: bool, max_frame_bytes: int, start_s: float = 0.0, stop_s: float | None = None,
    replay_fps: float | None = None, max_video_side: int | None = None,
    jpeg_quality: int | None = None, crop_video_side: int | None = None,
    timed_prompts: tuple[tuple[float, str], ...] = (),
    prompts_after_frames: bool = False,
    paced: bool = True,
) -> AsyncIterator[ReplaySample]:
    loop = asyncio.get_running_loop()
    start_ns = round(start_s * NS)
    media = read_media(path, include_audio, max_frame_bytes, start_ns,
                       round(stop_s * NS) if stop_s is not None else None,
                       replay_fps=replay_fps, max_video_side=max_video_side,
                       jpeg_quality=jpeg_quality, crop_video_side=crop_video_side)
    if timed_prompts:
        prompts = (ReplaySample("text", round(time_s * NS) - start_ns, text.encode("utf-8"))
                   for time_s, text in sorted(timed_prompts, key=lambda prompt: prompt[0]))
        ordered_sources = (media, prompts) if prompts_after_frames else (prompts, media)
        source = merge(*ordered_sources, key=lambda sample: sample.send_at_ns)
    else:
        source = media
    origin_ns = None
    with ThreadPoolExecutor(max_workers=1) as decoder:
        try:
            while (sample := await loop.run_in_executor(decoder, next, source, None)) is not None:
                if paced:
                    if origin_ns is None:
                        origin_ns = monotonic_ns()
                    delay_ns = origin_ns + sample.send_at_ns - monotonic_ns()
                    await asyncio.sleep(max(0, delay_ns / NS))
                yield sample
        finally:
            await loop.run_in_executor(decoder, source.close)
            if source is not media:
                await loop.run_in_executor(decoder, media.close)
