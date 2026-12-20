"""Shared seconds-to-frame conversion for XMEML exporters."""

import math
from xml.etree import ElementTree as ET


def frames(seconds: float, fps: int) -> int:
    """Round values that are floating-point noise around a frame boundary, then ceil."""
    scaled = seconds * fps
    nearest = round(scaled)
    if abs(scaled - nearest) < 1e-9:
        return int(nearest)
    return math.ceil(scaled)


def source_range(start: float, end: float, media_duration: float, fps: int) -> tuple[int, int, int]:
    """Return a positive source range within the quantized media duration."""
    limit = frames(media_duration, fps)
    if not 0 <= start < min(end, media_duration) or not limit or frames(end, fps) > limit:
        raise ValueError("Selected source range falls outside media duration")
    first = min(frames(start, fps), limit - 1)
    return first, max(first + 1, frames(end, fps)), limit


def finalize_sequence(sequence: ET.Element, nominal_duration: int) -> None:
    """Validate emitted clip frame ranges and extend the sequence to contain them."""
    actual_end = 0
    for track in sequence.findall("./media/*/track"):
        intervals: list[tuple[int, int, str]] = []
        for clip in track.findall("clipitem"):
            try:
                start, end, source_in, source_out = (
                    int(clip.findtext(tag, default="")) for tag in ("start", "end", "in", "out")
                )
            except (TypeError, ValueError) as exc:
                raise ValueError("XML clip has invalid frame boundaries") from exc
            name = clip.findtext("name") or clip.get("id") or "clip"
            if start < 0 or source_in < 0 or end <= start or source_out <= source_in:
                raise ValueError(f"XML clip {name} has a non-positive frame range")
            if end - start != source_out - source_in:
                raise ValueError(f"XML clip {name} timeline and source frame spans differ")
            intervals.append((start, end, name))
            actual_end = max(actual_end, end)
        intervals.sort()
        for previous, current in zip(intervals, intervals[1:]):
            if current[0] < previous[1]:
                raise ValueError(
                    f"XML clips {previous[2]} and {current[2]} overlap after frame quantization"
                )
    duration = max(nominal_duration, actual_end)
    duration_element = sequence.find("duration")
    if duration_element is not None:
        duration_element.text = str(duration)
