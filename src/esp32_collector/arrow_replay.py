"""Read the 2 fps JPEG archives in the ProAssist subset."""

from base64 import b64decode
from collections.abc import Iterator
from pathlib import Path


FRAME_NS = 500_000_000


def arrow_images(
    path: Path, max_frame_bytes: int, *, start_ns: int = 0, stop_ns: int | None = None,
    replay_fps: float | None = None,
) -> Iterator[tuple[int, bytes]]:
    try:
        import pyarrow as pa
    except ImportError as error:
        raise ValueError("Arrow replay requires pip install '.[evaluation]'") from error

    # These archives have one base64 JPEG per row and no timestamps.
    first = (start_ns + FRAME_NS - 1) // FRAME_NS
    last = stop_ns // FRAME_NS + 1 if stop_ns is not None else None
    index = 0
    found = False
    previous_slot = -1
    try:
        with pa.memory_map(str(path), "r") as source, pa.ipc.open_stream(source) as reader:
            for batch in reader:
                start = max(0, first - index)
                end = min(batch.num_rows, last - index) if last is not None else batch.num_rows
                frames = batch.column("frame")
                for offset in range(start, end):
                    timestamp_ns = (index + offset) * FRAME_NS
                    if replay_fps is not None:
                        slot = int((timestamp_ns - start_ns) * replay_fps / 1_000_000_000)
                        if slot <= previous_slot:
                            continue
                        previous_slot = slot
                    jpeg = b64decode(frames[offset].as_py(), validate=True)
                    if not 4 <= len(jpeg) <= max_frame_bytes or not jpeg.startswith(b"\xff\xd8"):
                        raise ValueError("Invalid or oversized ProAssist JPEG")
                    found = True
                    yield timestamp_ns, jpeg
                index += batch.num_rows
                if last is not None and index >= last:
                    break
    except (pa.ArrowInvalid, KeyError) as error:
        raise ValueError(f"Cannot read ProAssist Arrow frames: {path.name}") from error
    if not found:
        raise ValueError("Replay interval contains no video frames")
