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


def encode_jpeg(image, max_frame_bytes, max_video_side, *, jpeg_quality=None):
    if max_video_side is not None:
        image.thumbnail((max_video_side, max_video_side))
    save_options = {} if jpeg_quality is None else {"quality": jpeg_quality}
    with BytesIO() as jpeg:
        image.save(jpeg, format="JPEG", **save_options)
        if jpeg.tell() > max_frame_bytes:
            raise ValueError("Replay JPEG exceeds the configured size limit")
        return jpeg.getvalue()


def center_crop(image, side):
    # Match the crop in ProAssist's source-to-Arrow preprocessing.
    scale = side / min(image.size)
    with image.resize(tuple(max(side, int(length * scale)) for length in image.size)) as resized:
        left, top = ((length - side) // 2 for length in resized.size)
        return resized.crop((left, top, left + side, top + side))


def images(container, stream, origin, max_frame_bytes, start_ns, stop_ns, replay_fps=None,
           max_video_side=None, *, jpeg_quality=None, crop_video_side=None) -> Iterator[ReplaySample]:
    previous_ns = -1
    previous_slot = -1
    interval_ns = max(1, round(NS / replay_fps)) if replay_fps is not None else None
    for frame in container.decode(stream):
        timestamp_ns = round(presentation_time(frame, origin) * NS)
        if timestamp_ns < start_ns or timestamp_ns <= previous_ns:
            continue
        if stop_ns is not None and timestamp_ns > stop_ns:
            break
        if interval_ns is not None:
            slot = (timestamp_ns - start_ns) // interval_ns
            if slot <= previous_slot:
                continue
            previous_slot = slot
        previous_ns = timestamp_ns
        with frame.to_image() as image:
            if crop_video_side is not None:
                with center_crop(image, crop_video_side) as cropped:
                    jpeg = encode_jpeg(cropped, max_frame_bytes, None, jpeg_quality=jpeg_quality)
            else:
                jpeg = encode_jpeg(image, max_frame_bytes, max_video_side, jpeg_quality=jpeg_quality)
        yield ReplaySample("image", timestamp_ns - start_ns, jpeg)
    if previous_ns < 0:
        raise ValueError("Replay interval contains no video frames")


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
) -> Iterator[ReplaySample]:
    if path.suffix.lower() == ".arrow":
        from .arrow_replay import arrow_images

        for timestamp_ns, jpeg in arrow_images(
            path, max_frame_bytes, start_ns=start_ns, stop_ns=stop_ns, replay_fps=replay_fps,
        ):
            if max_video_side is not None or jpeg_quality is not None:
                from PIL import Image

                with Image.open(BytesIO(jpeg), formats=("JPEG",)) as image:
                    if jpeg_quality is not None or max(image.size) > max_video_side:
                        jpeg = encode_jpeg(image, max_frame_bytes, max_video_side, jpeg_quality=jpeg_quality)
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
            if start_ns:
                video.seek(offset, backward=True)
            picture = images(video, video.streams.video[0], origin, max_frame_bytes, start_ns, stop_ns,
                             replay_fps, max_video_side, jpeg_quality=jpeg_quality, crop_video_side=crop_video_side)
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


async def replay_samples(
    path: Path, *, include_audio: bool, max_frame_bytes: int, start_s: float = 0.0, stop_s: float | None = None,
    replay_fps: float | None = None, max_video_side: int | None = None,
    jpeg_quality: int | None = None, crop_video_side: int | None = None,
    timed_prompts: tuple[tuple[float, str], ...] = (),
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
        source = merge(prompts, media, key=lambda sample: sample.send_at_ns)
    else:
        source = media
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
            if source is not media:
                await loop.run_in_executor(decoder, media.close)
