"""Frame boundaries shared by the timeline and both XMEML exporters."""

from dataclasses import dataclass
import math

from .models import TimelineSegment


def frames(seconds: float, fps: int) -> int:
    """Round upward except for floating-point noise at exact frame edges."""
    return math.ceil(seconds * fps - 1e-9)


def source_range(start: float, end: float, fps: int) -> tuple[int, int]:
    """A positive subframe range occupies the frame immediately before its out point."""
    if not end > start >= 0:
        raise ValueError("invalid source range")
    out_frame = max(1, frames(end, fps))
    return min(frames(start, fps), out_frame - 1), out_frame


@dataclass(frozen=True)
class ClipFrames:
    start: int
    end: int
    source_in: int
    source_out: int


def clip_frames(
    segment: TimelineSegment, fps: int, after: int, *, matched: bool = False
) -> ClipFrames:
    """Place a segment once so linked tracks share the same edit and source bounds."""
    start = max(frames(segment.start_sec, fps), after)
    if matched or (segment.type == "zk" and segment.voiceover_kind == "recorded"):
        if not segment.source_out_sec > segment.source_in_sec >= 0:
            raise ValueError(f"{segment.id} has no valid source range for XML export")
        source_in, source_out = source_range(segment.source_in_sec, segment.source_out_sec, fps)
        if not matched and segment.audio_source_duration_sec > 0:
            if source_out > frames(segment.audio_source_duration_sec, fps):
                raise ValueError(f"{segment.id} exceeds recorded voiceover duration")
        return ClipFrames(start, start + source_out - source_in, source_in, source_out)
    end = max(frames(segment.end_sec, fps), start + 1)
    return ClipFrames(start, end, 0, end - start)
