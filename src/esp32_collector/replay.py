"""Read and replay a local media file on its presentation timeline."""

import asyncio
from array import array
from collections.abc import AsyncIterator, Iterator
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from fractions import Fraction
from heapq import merge
from io import BytesIO
import json
from pathlib import Path
import sys
from time import monotonic_ns
from typing import Literal

from .protocol import AUDIO_RATE


NS = 1_000_000_000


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
    kind: Literal["image", "audio"]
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


def images(container, stream, origin, max_frame_bytes) -> Iterator[ReplaySample]:
    previous_ns = -1
    for frame in container.decode(stream):
        timestamp_ns = round(presentation_time(frame, origin) * NS)
        if timestamp_ns <= previous_ns:
            continue
        jpeg = BytesIO()
        frame.to_image().save(jpeg, format="JPEG")
        if jpeg.tell() > max_frame_bytes:
            raise ValueError("Replay JPEG exceeds the configured size limit")
        previous_ns = timestamp_ns
        yield ReplaySample("image", timestamp_ns, jpeg.getvalue())
    if previous_ns < 0:
        raise ValueError("Replay file contains no video frames")


def resampled_frames(container, stream, resampler):
    for frame in container.decode(stream):
        yield from resampler.resample(frame)
    yield from resampler.resample(None)


def audio_samples(container, stream, origin, resampler) -> Iterator[ReplaySample]:
    last_end = 0
    for frame in resampled_frames(container, stream, resampler):
        start = round(presentation_time(frame, origin) * AUDIO_RATE)
        first = max(start, last_end)
        end = start + frame.samples
        if first >= end:
            continue
        pcm = memoryview(frame.planes[0])
        for index in range(first, end, AUDIO_RATE):
            stop = min(end, index + AUDIO_RATE)
            body = pcm[(index - start) * 2:(stop - start) * 2].tobytes()
            if sys.byteorder == "big":
                samples = array("h", body)
                samples.byteswap()
                body = samples.tobytes()
            yield ReplaySample("audio", index * NS // AUDIO_RATE, body)
        last_end = end


def read_media(path: Path, include_audio: bool, max_frame_bytes: int) -> Iterator[ReplaySample]:
    try:
        import av
    except ImportError as error:
        raise ValueError("Dataset replay requires the replay extra (pip install '.[replay]')") from error

    try:
        with av.open(str(path)) as video:
            if not video.streams.video:
                raise ValueError("Replay file has no video track")
            origin = Fraction(video.start_time or 0, av.time_base)
            picture = images(video, video.streams.video[0], origin, max_frame_bytes)
            if include_audio and video.streams.audio:
                # Read each track independently so samples can be merged by send time.
                with av.open(str(path)) as audio:
                    resampler = av.AudioResampler(format="s16", layout="mono", rate=AUDIO_RATE)
                    sound = audio_samples(audio, audio.streams.audio[0], origin, resampler)
                    yield from merge(picture, sound, key=lambda sample: sample.send_at_ns)
            else:
                yield from picture
    except ImportError as error:
        raise ValueError("Dataset replay requires the replay extra (pip install '.[replay]')") from error
    except av.FFmpegError as error:
        raise ValueError(f"Cannot decode replay file {path.name}: {error}") from error


async def replay_samples(path: Path, *, include_audio: bool, max_frame_bytes: int) -> AsyncIterator[ReplaySample]:
    loop = asyncio.get_running_loop()
    source = read_media(path, include_audio, max_frame_bytes)
    origin_ns = None
    with ThreadPoolExecutor(max_workers=1) as decoder:
        try:
            while (sample := await loop.run_in_executor(decoder, next, source, None)) is not None:
                if origin_ns is None:
                    origin_ns = monotonic_ns()
                delay_ns = origin_ns + sample.send_at_ns - monotonic_ns()
                await asyncio.sleep(max(0, delay_ns / NS))
                yield sample
        finally:
            await loop.run_in_executor(decoder, source.close)
