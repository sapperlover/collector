"""Question-independent, fixed-budget selection for offline video QA."""

from collections import deque
from fractions import Fraction
import math
from time import perf_counter

from .replay import NS, ReplaySample, _uniform_frames, center_crop, encode_jpeg, frame_interval_ns, video_frames


MOTION = ("diff", "flow", "flow-residual")
SELECTORS = ("uniform", *MOTION, "diff-trigger", "diversity", "kmeans")
POLICIES = ("fixed", "uniform", *MOTION, "diversity")


def add_selection_arguments(parser):
    group = parser.add_argument_group("fixed-budget visual baselines (--replay-mode uniform)")
    group.add_argument("--frame-selector", choices=SELECTORS, default="uniform")
    group.add_argument("--candidate-fps", type=float, help="Local motion sampling rate (default 4)")
    group.add_argument("--quality-policy", choices=POLICIES, default="fixed",
                       help="Assign high resolution to one frame per temporal group")
    group.add_argument("--high-frames", type=int, help="Number of selected frames to upgrade")
    group.add_argument("--high-side", type=int, help="Square side for upgraded frames (default 384)")


def selection_options(args, options):
    """Leave legacy uniform replay, including saved resume metadata, untouched."""
    selector = getattr(args, "frame_selector", "uniform")
    policy = getattr(args, "quality_policy", "fixed")
    fps = getattr(args, "candidate_fps", None)
    high = getattr(args, "high_frames", None)
    side = getattr(args, "high_side", None)
    if selector not in SELECTORS or policy not in POLICIES:
        raise ValueError("Invalid frame selector or quality policy")
    if policy == "fixed" and (high is not None or side is not None):
        raise ValueError("--high-frames and --high-side need a non-fixed --quality-policy")
    if selector == "uniform" and policy == "fixed" and fps is None:
        return {}
    count = options.get("uniform_frames", 0)
    if count < 1:
        raise ValueError("Visual selection requires --replay-mode uniform and positive --window-frames")
    if options.get("uniform_interior") and selector != "uniform":
        raise ValueError("--uniform-interior requires --frame-selector uniform")
    if "max_video_side" in options:
        raise ValueError("Use --crop-video-side/--low-side instead of --max-video-side for visual selection")
    fps = 4.0 if fps is None else fps
    if not math.isfinite(fps) or fps <= 0:
        raise ValueError("--candidate-fps must be finite and positive")
    result = dict(frame_selector=selector, quality_policy=policy, candidate_fps=fps,
                  crop_video_side=options.get("crop_video_side", 128))
    if policy != "fixed":
        side = 384 if side is None else side
        if high is None or not 0 < high < count:
            raise ValueError("Mixed quality requires 0 < --high-frames < --window-frames")
        if side <= result["crop_video_side"]:
            raise ValueError("--high-side must exceed --low-side")
        result.update(high_frames=high, high_side=side)
    return result


def _motion(previous, gray, methods):
    import cv2
    import numpy as np

    scores = dict.fromkeys(methods, 0.0)
    if previous is None:
        return scores
    if "diff" in methods:
        scores["diff"] = float(cv2.absdiff(gray, previous).mean() / 255)
    if not methods.intersection(("flow", "flow-residual")):
        return scores
    points = cv2.goodFeaturesToTrack(previous, 64, 0.01, 6)
    if points is None:
        return scores
    end, status, _ = cv2.calcOpticalFlowPyrLK(previous, gray, points, None, winSize=(15, 15), maxLevel=2)
    a, b = points[:, 0], end[:, 0]
    valid = (status[:, 0] == 1) & ((b >= 0) & (b < gray.shape[::-1])).all(axis=1)
    if valid.sum() >= 5:
        displacement = b[valid] - a[valid]
        for name in ("flow", "flow-residual"):
            if name in methods:
                vectors = displacement if name == "flow" else displacement - np.median(displacement, axis=0)
                scores[name] = float(np.percentile(np.linalg.norm(vectors, axis=1), 75))
    return scores


def _preview(frame):
    import numpy as np

    with frame.to_image() as image, center_crop(image, 128) as small:
        return np.asarray(small)


def _observations(source, duration, count, interior, selector, policy, fps):
    """Yield source PTS, scores and optional 4x4 RGB descriptor, without retaining full video."""
    methods = {selector, policy}.intersection(MOTION)
    if selector == "diff-trigger":
        methods.add("diff")
    need_features = selector in ("diversity", "kmeans") or policy == "diversity"
    uniform = (duration, count, interior) if selector == "uniform" else None
    for _, ts, scores, feature in scored_frames(source, methods, need_features, fps, uniform=uniform):
        yield ts, scores, feature


def scored_frames(source, methods, need_features, fps, *, uniform=None):
    """Score one candidate stream, optionally retaining exact uniform source timestamps."""
    import cv2

    previous = None
    if uniform is not None:
        duration, count, interior = uniform
        # Preserve the exact old timestamps. Compare against a nearby native frame
        # one candidate interval earlier, even when the target is off the FPS grid.
        interval = frame_interval_ns(fps)
        recent = deque()

        def remember(frames):
            for frame, ts in frames:
                recent.append((frame, ts))
                while len(recent) > 2 and recent[1][1] < ts - interval:
                    recent.popleft()
                yield frame, ts

        source = _uniform_frames(remember(source) if methods else source, duration, count, interior=interior)
    for frame, ts in source:
        rgb = _preview(frame) if methods or need_features else None
        scores = {}
        if methods:
            gray = cv2.cvtColor(rgb, cv2.COLOR_RGB2GRAY)
            if uniform is not None:
                ref = min(((f, t) for f, t in recent if t < ts),
                          key=lambda item: abs(item[1] - (ts - interval)), default=None)
                previous = cv2.cvtColor(_preview(ref[0]), cv2.COLOR_RGB2GRAY) if ref else None
            scores = _motion(previous, gray, methods)
            previous = gray
        feature = cv2.resize(rgb, (4, 4), interpolation=cv2.INTER_AREA).flatten() if need_features else None
        yield frame, ts, scores, feature


def _cluster(features, count):
    """Deterministic Lloyd iterations with farthest-first seeds and distinct representatives."""
    import numpy as np

    seeds = [len(features) // 2]
    nearest = np.full(len(features), np.inf)
    while len(seeds) < count:
        nearest = np.minimum(nearest, np.linalg.norm(features - features[seeds[-1]], axis=1))
        nearest[seeds] = -1
        seeds.append(int(nearest.argmax()))
    centers = features[seeds].copy()
    for _ in range(20):
        distances = np.stack([np.linalg.norm(features - center, axis=1) for center in centers])
        labels = distances.argmin(axis=0)
        updated = centers.copy()
        for i in range(count):
            if (labels == i).any():
                updated[i] = features[labels == i].mean(axis=0)
        if np.array_equal(updated, centers):
            break
        centers = updated
    chosen = []
    for i, center in enumerate(centers):
        members = np.flatnonzero(labels == i)
        if len(members):
            chosen.append(int(members[np.linalg.norm(features[members] - center, axis=1).argmin()]))
    # Empty clusters on repeated/constant frames: fill uncovered time spans.
    while len(chosen) < count:
        gap = np.min(np.abs(np.arange(len(features))[:, None] - np.array(chosen)), axis=1)
        chosen.append(int(gap.argmax()))
    return sorted(chosen)


def _select(times, scores, features, count, selector, duration, fps):
    import numpy as np

    if len(times) < count:
        raise ValueError(f"Only {len(times)} candidates for {count} frames, increase --candidate-fps")
    if selector == "uniform":
        return list(range(count))
    if selector == "kmeans":
        return _cluster(features, count)

    # Split by PTS, reserving at least one candidate for each remaining segment.
    kept = []
    left = 0
    for part in range(count):
        stop = int(np.searchsorted(times, (part + 1) * duration // count))
        right = min(max(stop, left + 1), len(times) - (count - part - 1))
        if part == count - 1:
            right = len(times)
        if kept:
            left = min(right - 1, max(left, int(np.searchsorted(times, times[kept[-1]] + NS))))
        choice = (left + right) // 2
        if selector == "diff-trigger":
            choice = right - 1
            for i in range(left, right):
                history = scores["diff"][max(1, i - max(1, round(4 * fps))):i]
                if len(history) < max(1, round(2 * fps)):
                    continue
                median = np.median(history)
                threshold = median + max(2 * np.median(np.abs(history - median)), 0.02)
                if scores["diff"][i] > threshold:
                    choice = i
                    break
        elif selector != "diversity" or kept:
            if selector == "diversity":
                values = np.linalg.norm(features[left:right, None] - features[kept], axis=2).min(axis=1)
            else:
                values = scores[selector][left:right]
            if values.max() > 0:
                choice = left + int(values.argmax())
        kept.append(choice)
        left = right
    return kept


def _upgrades(indices, scores, features, policy, high_frames):
    import numpy as np

    if policy == "fixed":
        return set()
    if policy == "diversity":
        # Novelty relative to earlier selected frames, never to the question.
        scores[policy] = np.zeros(len(features))
        for pos, index in enumerate(indices[1:], 1):
            scores[policy][index] = np.linalg.norm(features[indices[:pos]] - features[index], axis=1).min()
    high = set()
    for group in np.array_split(indices, high_frames):
        values = scores[policy][group] if policy != "uniform" else None
        offset = int(values.argmax()) if values is not None and values.max() > 0 else len(group) // 2
        high.add(int(group[offset]))
    return high


def selected_frames(path, *, start_s, stop_s, max_frame_bytes, uniform_frames, crop_video_side,
                    frame_selector, candidate_fps, quality_policy, high_frames=0, high_side=None,
                    jpeg_quality=None, uniform_interior=False):
    """Analyze previews first, then encode only the chosen native frames at their assigned sides."""
    try:
        import av
        import cv2
        import numpy as np
    except ImportError as exc:
        raise ValueError("Visual selection requires pip install '.[selection]'") from exc

    start, stop = round(start_s * NS), round(stop_s * NS)
    duration = stop - start

    def decode(fps=None):
        with av.open(str(path)) as video:
            if not video.streams.video:
                raise ValueError(f"No video track in {path.name}")
            origin = Fraction(video.start_time or 0, av.time_base)
            if start:
                video.seek(round((origin + Fraction(start, NS)) * av.time_base))
            yield from video_frames(video, video.streams.video[0], origin, start, stop, fps, None)

    started = perf_counter()
    try:
        source = decode(None if frame_selector == "uniform" else candidate_fps)
        rows = list(_observations(source, duration, uniform_frames, uniform_interior,
                                  frame_selector, quality_policy, candidate_fps))
        times = [ts for ts, _, _ in rows]
        scores = {name: np.array([s[name] for _, s, _ in rows]) for name in rows[0][1]}
        features = np.array([f for _, _, f in rows], dtype=np.float32) if rows[0][2] is not None else None
        indices = _select(times, scores, features, uniform_frames, frame_selector, duration, candidate_fps)
        high = _upgrades(indices, scores, features, quality_policy, high_frames)
        sides = {times[i]: high_side if i in high else crop_video_side for i in indices}
        selection_ms = (perf_counter() - started) * 1000
        samples = []
        for frame, ts in decode():
            if ts in sides:
                with frame.to_image() as image, center_crop(image, sides[ts]) as crop:
                    body = encode_jpeg(crop, max_frame_bytes, None, jpeg_quality=jpeg_quality)
                samples.append(ReplaySample("image", ts, body))
                if len(samples) == uniform_frames:
                    break
        if len(samples) != uniform_frames:
            raise ValueError("Could not recover every selected timestamp on the second decode")
    except (av.FFmpegError, cv2.error) as exc:
        raise ValueError(f"Cannot select frames from {path.name}: {exc}") from exc
    return samples, dict(candidate_count=len(rows), sides=list(sides.values()), selection_ms=selection_ms,
                         scores={name: values[indices].tolist() for name, values in scores.items()},
                         jpeg_bytes=[len(sample.body) for sample in samples])
