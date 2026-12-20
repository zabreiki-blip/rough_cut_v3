"""Build a self-contained FCP7 XML rough cut from rendered viewing files.

The exporter does not talk to Premiere.  Every viewing file is wrapped in an
``RC_SRC_*`` sequence and the final sequence contains cuts of those nested
sequences.  Replacing the media in an imported source sequence can therefore
be done once without rebuilding the rough cut.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
import logging
import math
from pathlib import Path
import re
from typing import Any, Mapping, Sequence
from urllib.request import pathname2url
import wave
from xml.etree import ElementTree as ET

from stage2.assembly_plan import build_assembly_plan
from stage2.models import FullTimeline, TimelineSegment
from stage2.xml_frames import finalize_sequence, frames as _xml_frames, source_range
from stage_common import is_exportable_match

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class MediaSource:
    """The rendered viewing file used by one or more matched segments."""

    id: str
    path: str
    duration: float
    fps: float = 25.0
    width: int = 1920
    height: int = 1080
    name: str = ""
    media_kind: str = "video"
    placeholder_path: str = ""
    has_audio: bool | None = None
    audio_channels: int | None = None
    external_audio_path: str = ""
    external_audio_duration_sec: float | None = None
    external_audio_channels: int | None = None

    @property
    def has_video(self) -> bool:
        return self.media_kind != "audio"

    @classmethod
    def from_value(cls, source_id: str, value: object) -> "MediaSource":
        if isinstance(value, cls):
            return value
        if isinstance(value, Mapping):
            # Accept both the compact Stage 3 catalog and Stage 2 SyncSource
            # naming so the API layer need not reshape stored metadata.
            media = value.get("media")
            raw = media if isinstance(media, Mapping) else value
            return cls(
                id=str(raw.get("id") or raw.get("source_id") or source_id),
                path=str(
                    raw.get("path") or raw.get("media_path") or raw.get("container_path") or ""
                ),
                duration=_number(raw.get("duration", raw.get("duration_sec"))),
                fps=_number(raw.get("fps"), 25.0),
                width=_integer(raw.get("width"), 1920),
                height=_integer(raw.get("height"), 1080),
                name=str(
                    raw.get("name")
                    or raw.get("proxy_sequence_name")
                    or raw.get("sequence_name")
                    or ""
                ),
                media_kind=_media_kind(raw),
                placeholder_path=str(raw.get("placeholder_path") or ""),
                has_audio=raw["has_audio"] if isinstance(raw.get("has_audio"), bool) else None,
                audio_channels=_optional_integer(raw.get("audio_channels")),
                external_audio_path=str(raw.get("external_audio_path") or ""),
                external_audio_duration_sec=(
                    _number(raw.get("external_audio_duration_sec"))
                    if raw.get("external_audio_duration_sec") is not None
                    else None
                ),
                external_audio_channels=_optional_integer(raw.get("external_audio_channels")),
            )
        return cls(
            id=str(getattr(value, "id", getattr(value, "source_id", source_id))),
            path=str(
                getattr(
                    value,
                    "path",
                    getattr(value, "media_path", getattr(value, "container_path", "")),
                )
            ),
            duration=_number(getattr(value, "duration", getattr(value, "duration_sec", 0.0))),
            fps=_number(getattr(value, "fps", 25.0), 25.0),
            width=_integer(getattr(value, "width", 1920), 1920),
            height=_integer(getattr(value, "height", 1080), 1080),
            name=str(
                getattr(
                    value,
                    "name",
                    getattr(value, "proxy_sequence_name", ""),
                )
            ),
            media_kind=str(getattr(value, "media_kind", "video")),
            placeholder_path=str(getattr(value, "placeholder_path", "")),
            has_audio=getattr(value, "has_audio", None),
            audio_channels=_optional_integer(getattr(value, "audio_channels", None)),
            external_audio_path=str(getattr(value, "external_audio_path", "") or ""),
            external_audio_duration_sec=(
                _number(getattr(value, "external_audio_duration_sec"))
                if getattr(value, "external_audio_duration_sec", None) is not None
                else None
            ),
            external_audio_channels=_optional_integer(
                getattr(value, "external_audio_channels", None)
            ),
        )

    @property
    def has_audio_track(self) -> bool:
        return bool(self.external_audio_path) or self.has_audio is not False


def _number(value: Any, default: float = 0.0) -> float:
    try:
        result = float(value)
    except (TypeError, ValueError):
        return default
    return result


def _integer(value: Any, default: int) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _optional_integer(value: Any) -> int | None:
    if value is None:
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _sub(parent: ET.Element, tag: str, text: object = "") -> ET.Element:
    element = ET.SubElement(parent, tag)
    if text != "":
        element.text = str(text)
    return element


def _rate(parent: ET.Element, fps: int) -> None:
    rate = _sub(parent, "rate")
    _sub(rate, "timebase", fps)
    _sub(rate, "ntsc", "FALSE")


def _frames(seconds: float, fps: int) -> int:
    return _xml_frames(seconds, fps)


def _source_frames(seconds: float, fps: int) -> int:
    """Frames of an absolute source position; float noise (10.04 * 25) must not add a frame."""
    return _frames(seconds, fps)


def _path_url(path: str) -> str:
    return "file://" + pathname2url(str(Path(path).expanduser().resolve()))


def _safe_id(value: str) -> str:
    token = re.sub(r"[^A-Za-z0-9_.-]+", "-", value.strip()).strip("-.")
    return token or "source"


def _display_token(value: str) -> str:
    token = re.sub(r"[^\w.-]+", "_", value.strip(), flags=re.UNICODE).strip("_.")
    return token or "SOURCE"


def _wav_params(
    path: str, path_resolver: Callable[[str], str] | None = None
) -> tuple[int, int, int]:
    if path_resolver is not None:
        # The XML keeps the host path; the file itself is read at its container location.
        path = path_resolver(path)
    if not Path(path).is_file():
        # In Docker the XMEML path intentionally points at the macOS host and
        # cannot be opened from the container. Stage 1 TTS defaults are stable.
        return 24000, 16, 1
    try:
        with wave.open(path, "rb") as stream:
            return stream.getframerate(), stream.getsampwidth() * 8, stream.getnchannels()
    except Exception as exc:  # keep parity with the Stage 2 exporter
        logger.warning("Could not read WAV parameters path=%s error=%s", path, exc)
        return 24000, 16, 1


def _coerce_timeline(value: FullTimeline | Mapping[str, Any]) -> FullTimeline:
    if isinstance(value, FullTimeline):
        return value
    return FullTimeline.from_dict(dict(value))


def _coerce_sources(
    value: Mapping[str, object] | Sequence[object],
) -> dict[str, MediaSource]:
    raw: object = value.get("sources", value) if isinstance(value, Mapping) else value
    items: list[tuple[object, object]]
    if isinstance(raw, Mapping):
        items = list(raw.items())
    elif isinstance(raw, Sequence) and not isinstance(raw, (str, bytes)):
        items = []
        for item in raw:
            if isinstance(item, Mapping):
                source_id = str(item.get("source_id") or item.get("id") or "").strip()
            else:
                source_id = str(getattr(item, "source_id", getattr(item, "id", ""))).strip()
            items.append((source_id, item))
    else:
        raise ValueError("catalog sources must be a mapping or list")
    result: dict[str, MediaSource] = {}
    for key, raw_source in items:
        source_id = str(key).strip()
        if not source_id:
            raise ValueError("catalog source_id must not be empty")
        source = MediaSource.from_value(source_id, raw_source)
        if source_id in result:
            raise ValueError(f"duplicate catalog source_id: {source_id}")
        result[source_id] = source
    return result


def _media_kind(value: Mapping[str, object]) -> str:
    explicit = str(value.get("media_kind") or "").strip().lower()
    if explicit in {"audio", "video"}:
        return explicit
    path = str(
        value.get("path")
        or value.get("media_path")
        or value.get("container_path")
        or value.get("name")
        or ""
    )
    return "audio" if Path(path).suffix.lower() in {".mp3", ".wav"} else "video"


def _plan_items(
    timeline: FullTimeline, plan: Mapping[str, Any] | None
) -> dict[int, Mapping[str, Any]]:
    """Plan item for every timeline segment, keyed by the segment's position (plan ``order``)."""
    if plan is None:
        plan = build_assembly_plan(timeline)
    raw_items = plan.get("items")
    by_order: dict[int, Mapping[str, Any]] = {}
    for item in raw_items if isinstance(raw_items, list) else []:
        if isinstance(item, Mapping) and isinstance(item.get("order"), int):
            by_order[item["order"]] = item
    for index, segment in enumerate(timeline.segments):
        item = by_order.get(index)
        if item is None or str(item.get("segment_id") or "") != str(segment.id or ""):
            raise ValueError(f"assembly plan has no item for segment {segment.id}")
    return by_order


def _validate(
    timeline: FullTimeline,
    sources: Mapping[str, MediaSource],
    items: Mapping[int, Mapping[str, Any]],
) -> None:
    if timeline.fps <= 0:
        raise ValueError("timeline fps must be positive")
    seen_segment_ids: set[str] = set()
    for source_id, source in sources.items():
        if not source.path.strip():
            raise ValueError(f"source {source_id} has no media path")
        if not math.isfinite(source.duration) or source.duration <= 0:
            raise ValueError(f"source {source_id} duration must be positive")
        if not math.isfinite(source.fps) or source.fps <= 0:
            raise ValueError(f"source {source_id} fps must be positive")
        if not float(source.fps).is_integer():
            raise ValueError(f"source {source_id} fps must be an integer for XMEML")
        if int(source.fps) != timeline.fps:
            raise ValueError(
                f"source {source_id} fps ({source.fps:g}) does not match timeline fps "
                f"({timeline.fps})"
            )
        if source.width <= 0 or source.height <= 0:
            raise ValueError(f"source {source_id} dimensions must be positive")
        if (
            source.external_audio_path
            and source.external_audio_duration_sec is not None
            and (
                not math.isfinite(source.external_audio_duration_sec)
                or source.external_audio_duration_sec <= 0
            )
        ):
            raise ValueError(f"source {source_id} external audio duration must be positive")
        if not source.has_video and not source.placeholder_path.strip():
            raise ValueError(f"audio source {source_id} has no placeholder card")

    previous_end = 0.0
    for index, segment in enumerate(timeline.segments):
        if segment.id in seen_segment_ids:
            raise ValueError(f"duplicate timeline segment id: {segment.id}")
        seen_segment_ids.add(segment.id)
        for label, value in (
            ("start", segment.start_sec),
            ("duration", segment.duration_sec),
            ("source in", segment.source_in_sec),
            ("source out", segment.source_out_sec),
        ):
            if not math.isfinite(value) or value < 0:
                raise ValueError(f"segment {segment.id} {label} must be non-negative")
        if segment.start_sec + 1e-9 < previous_end and segment.type != "tech":
            raise ValueError(f"segment {segment.id} overlaps the previous timeline segment")
        if segment.type != "tech":
            previous_end = segment.end_sec

        matched = is_exportable_match(
            segment.type,
            segment.match_status,
            segment.source_id,
            segment.source_in_sec,
            segment.source_out_sec,
        )
        if segment.match_status in {"auto_matched", "confirmed"} and not matched:
            raise ValueError(f"matched segment {segment.id} has no valid source range")
        if not matched or items[index].get("status") != "ready":
            continue
        matched_source = sources.get(segment.source_id)
        if matched_source is None:
            raise ValueError(f"segment {segment.id} references unknown source {segment.source_id}")
        tolerance = 1.0 / timeline.fps
        if _source_frames(segment.source_out_sec, int(matched_source.fps)) > _frames(
            matched_source.duration, int(matched_source.fps)
        ):
            raise ValueError(f"segment {segment.id} source range exceeds media duration")
        range_duration = segment.source_out_sec - segment.source_in_sec
        if (
            not segment.translation_audio and abs(range_duration - segment.duration_sec) > tolerance
        ) or (segment.translation_audio and segment.duration_sec + tolerance < range_duration):
            raise ValueError(f"segment {segment.id} duration does not match its source range")


def _sequence_header(
    parent: ET.Element,
    *,
    sequence_id: str,
    name: str,
    duration: int,
    fps: int,
) -> ET.Element:
    sequence = ET.SubElement(parent, "sequence", {"id": sequence_id})
    _sub(sequence, "name", name)
    _sub(sequence, "duration", duration)
    _rate(sequence, fps)
    timecode = _sub(sequence, "timecode")
    _rate(timecode, fps)
    _sub(timecode, "string", "00:00:00:00")
    _sub(timecode, "frame", "0")
    _sub(timecode, "displayformat", "NDF")
    return sequence


def _video_format(video: ET.Element, width: int, height: int, fps: int) -> None:
    fmt = _sub(video, "format")
    characteristics = _sub(fmt, "samplecharacteristics")
    _sub(characteristics, "width", width)
    _sub(characteristics, "height", height)
    _sub(characteristics, "pixelaspectratio", "square")
    _rate(characteristics, fps)


def _audio_format(audio: ET.Element) -> None:
    fmt = _sub(audio, "format")
    characteristics = _sub(fmt, "samplecharacteristics")
    _sub(characteristics, "depth", "16")
    _sub(characteristics, "samplerate", "48000")


def _media_file(
    parent: ET.Element,
    source: MediaSource,
    file_id: str,
    duration_frames: int,
) -> None:
    fps = int(source.fps)
    file_element = ET.SubElement(parent, "file", {"id": file_id})
    _sub(file_element, "name", Path(source.path).name)
    _sub(file_element, "pathurl", _path_url(source.path))
    _rate(file_element, fps)
    _sub(file_element, "duration", duration_frames)
    media = _sub(file_element, "media")
    if source.has_video:
        video = _sub(media, "video")
        characteristics = _sub(video, "samplecharacteristics")
        _sub(characteristics, "width", source.width)
        _sub(characteristics, "height", source.height)
        _sub(characteristics, "pixelaspectratio", "square")
        _rate(characteristics, fps)
    if source.has_audio_track and not source.external_audio_path:
        audio = _sub(media, "audio")
        _sub(audio, "channelcount", source.audio_channels or 2)


def _source_sequence(
    parent: ET.Element,
    source: MediaSource,
    sequence_id: str,
    file_id: str,
    sequence_name: str,
) -> None:
    fps = int(source.fps)
    duration = _frames(source.duration, fps)
    sequence = _sequence_header(
        parent,
        sequence_id=sequence_id,
        name=sequence_name,
        duration=duration,
        fps=fps,
    )
    media = _sub(sequence, "media")
    video = _sub(media, "video")
    _video_format(video, source.width, source.height, fps)
    video_track = _sub(video, "track")
    video_clip = ET.SubElement(video_track, "clipitem", {"id": f"clip-{file_id}-v"})
    video_path = source.path if source.has_video else source.placeholder_path
    _sub(video_clip, "name", Path(video_path).name)
    _sub(video_clip, "duration", duration)
    _rate(video_clip, fps)
    _sub(video_clip, "start", 0)
    _sub(video_clip, "end", duration)
    _sub(video_clip, "in", 0)
    _sub(video_clip, "out", duration)
    if source.has_video:
        _media_file(video_clip, source, file_id, duration)
    else:
        card_file = ET.SubElement(video_clip, "file", {"id": f"card-{file_id}"})
        _sub(card_file, "name", Path(video_path).name)
        _sub(card_file, "pathurl", _path_url(video_path))
        _rate(card_file, fps)
        _sub(card_file, "duration", duration)
        card_media = _sub(card_file, "media")
        card_video = _sub(card_media, "video")
        characteristics = _sub(card_video, "samplecharacteristics")
        _sub(characteristics, "width", source.width)
        _sub(characteristics, "height", source.height)
        _sub(characteristics, "pixelaspectratio", "square")
        _rate(characteristics, fps)
    source_track = _sub(video_clip, "sourcetrack")
    _sub(source_track, "mediatype", "video")
    _sub(source_track, "trackindex", 1)

    if source.has_audio_track:
        audio = _sub(media, "audio")
        _audio_format(audio)
        audio_track = _sub(audio, "track")
        audio_clip = ET.SubElement(audio_track, "clipitem", {"id": f"clip-{file_id}-a"})
        audio_path = source.external_audio_path or source.path
        audio_duration = (
            min(source.duration, source.external_audio_duration_sec)
            if (source.external_audio_path and source.external_audio_duration_sec is not None)
            else source.duration
        )
        audio_frames = _frames(audio_duration, fps)
        _sub(audio_clip, "name", Path(audio_path).name)
        _sub(audio_clip, "duration", audio_frames)
        _rate(audio_clip, fps)
        _sub(audio_clip, "start", 0)
        _sub(audio_clip, "end", audio_frames)
        _sub(audio_clip, "in", 0)
        _sub(audio_clip, "out", audio_frames)
        if source.external_audio_path:
            audio_file_id = f"{file_id}-external-audio"
            audio_file = ET.SubElement(audio_clip, "file", {"id": audio_file_id})
            _sub(audio_file, "name", Path(audio_path).name)
            _sub(audio_file, "pathurl", _path_url(audio_path))
            _rate(audio_file, fps)
            _sub(audio_file, "duration", audio_frames)
            file_media = _sub(audio_file, "media")
            file_audio = _sub(file_media, "audio")
            _sub(file_audio, "channelcount", source.external_audio_channels or 2)
        elif source.has_video:
            ET.SubElement(audio_clip, "file", {"id": file_id})
        else:
            _media_file(audio_clip, source, file_id, audio_frames)
        source_track = _sub(audio_clip, "sourcetrack")
        _sub(source_track, "mediatype", "audio")
        _sub(source_track, "trackindex", 1)


def _marker(parent: ET.Element, segment: TimelineSegment, name: str) -> None:
    marker = _sub(parent, "marker")
    _sub(marker, "name", name)
    _sub(marker, "comment", segment.text[:200])
    _sub(marker, "in", 0)
    _sub(marker, "out", -1)


def _revision_label(parent: ET.Element, segment: TimelineSegment) -> None:
    if segment.revision_status not in {"", "unchanged"}:
        labels = _sub(parent, "labels")
        # Premiere's built-in red/pink label is named "Rose" in FCP7 XML.
        _sub(labels, "label2", "Rose")


def _volume_filter(clip: ET.Element, keys: list[tuple[float, float]], fps: int) -> None:
    effect = _sub(_sub(clip, "filter"), "effect")
    for tag, value in (
        ("name", "Audio Levels"),
        ("effectid", "audiolevels"),
        ("effectcategory", "audio"),
        ("effecttype", "audio"),
        ("mediatype", "audio"),
    ):
        _sub(effect, tag, value)
    parameter = _sub(effect, "parameter")
    _sub(parameter, "parameterid", "level")
    _sub(parameter, "name", "Level")
    if len(keys) == 1:
        _sub(parameter, "value", keys[0][1])
    else:
        for when, gain in keys:
            keyframe = _sub(parameter, "keyframe")
            _sub(keyframe, "when", max(0, _frames(when, fps)))
            _sub(keyframe, "value", gain)


def _translation_clip(track: ET.Element, segment: TimelineSegment, fps: int, path_resolver) -> None:
    audio = segment.translation_audio
    if audio is None:
        raise ValueError(f"segment {segment.id} has no translation audio")
    start = _frames(segment.start_sec + audio["timeline_offset_sec"], fps)
    source_in, source_out, source_duration = source_range(
        audio["source_in_sec"], audio["source_out_sec"], audio["source_duration_sec"], fps
    )
    clip = ET.SubElement(track, "clipitem", {"id": f"clip-translation-{segment.id}"})
    _sub(clip, "name", f"{segment.id} translation")
    _sub(clip, "duration", source_duration)
    _rate(clip, fps)
    _sub(clip, "start", start)
    _sub(clip, "end", start + source_out - source_in)
    _sub(clip, "in", source_in)
    _sub(clip, "out", source_out)
    file_el = ET.SubElement(clip, "file", {"id": f"file-translation-{segment.id}"})
    _sub(file_el, "name", Path(audio["path"]).name)
    _sub(file_el, "pathurl", _path_url(audio["path"]))
    _rate(file_el, fps)
    _sub(file_el, "duration", source_duration)
    rate, depth, channels = _wav_params(audio["path"], path_resolver)
    audio_el = _sub(_sub(file_el, "media"), "audio")
    characteristics = _sub(audio_el, "samplecharacteristics")
    _sub(characteristics, "depth", depth)
    _sub(characteristics, "samplerate", rate)
    _sub(audio_el, "channelcount", channels)
    _volume_filter(clip, [(0, 10 ** (audio["gain_db"] / 20))], fps)
    source_track = _sub(clip, "sourcetrack")
    _sub(source_track, "mediatype", "audio")
    _sub(source_track, "trackindex", 1)


def _nested_clip(
    track: ET.Element,
    segment: TimelineSegment,
    *,
    clip_id: str,
    source: MediaSource,
    sequence_id: str,
    sequence_name: str,
    media_type: str,
    timeline_fps: int,
) -> None:
    source_fps = int(source.fps)
    start = _frames(segment.start_sec, timeline_fps)
    clip_end = (
        segment.start_sec + segment.source_out_sec - segment.source_in_sec
        if segment.translation_audio
        else segment.end_sec
    )
    source_in, source_out, source_limit = source_range(
        segment.source_in_sec, segment.source_out_sec, source.duration, source_fps
    )
    if media_type == "audio" and source.external_audio_path:
        audio_seconds = (
            min(source.duration, source.external_audio_duration_sec)
            if source.external_audio_duration_sec is not None
            else source.duration
        )
        source_out = min(source_out, _frames(audio_seconds, source_fps))
        if segment.source_in_sec >= audio_seconds or source_out <= source_in:
            return
    preferred_frames = max(1, _frames(clip_end, timeline_fps) - start)
    clip_frames = min(preferred_frames, source_out - source_in)
    source_out = source_in + clip_frames
    end = start + clip_frames
    clip = ET.SubElement(track, "clipitem", {"id": clip_id})
    _sub(clip, "name", sequence_name)
    _sub(clip, "duration", source_limit)
    _rate(clip, source_fps)
    _sub(clip, "start", start)
    _sub(clip, "end", end)
    _sub(clip, "in", source_in)
    _sub(clip, "out", source_out)
    _marker(clip, segment, segment.id)
    _revision_label(clip, segment)
    if media_type == "audio" and segment.translation_audio:
        audio = segment.translation_audio
        onset = segment.source_in_sec + audio["timeline_offset_sec"]
        finish = min(
            segment.source_out_sec, onset + audio["source_out_sec"] - audio["source_in_sec"]
        )
        if onset < finish:
            fade = min(audio["fade_sec"], (finish - onset) / 2)
            duck = 10 ** (audio["duck_db"] / 20)
            keys = [(onset - fade, 1.0), (onset, duck)]
            if onset + audio["source_out_sec"] - audio["source_in_sec"] >= segment.source_out_sec:
                keys.append((finish, duck))
            else:
                keys.extend([(finish - fade, duck), (finish, 1.0)])
            _volume_filter(clip, keys, timeline_fps)
    ET.SubElement(clip, "sequence", {"id": sequence_id})
    source_track = _sub(clip, "sourcetrack")
    _sub(source_track, "mediatype", media_type)
    _sub(source_track, "trackindex", 1)


def _placeholder_clip(
    track: ET.Element,
    segment: TimelineSegment,
    *,
    clip_id: str,
    timeline: FullTimeline,
) -> None:
    start = _frames(segment.start_sec, timeline.fps)
    end = max(_frames(segment.end_sec, timeline.fps), start + 1)
    duration = end - start
    label = f"RC_BLOCK {segment.block_uid} | {segment.speaker} [{segment.timecode}]"
    clip = ET.SubElement(track, "clipitem", {"id": clip_id})
    _sub(clip, "name", label)
    _sub(clip, "duration", duration)
    _rate(clip, timeline.fps)
    _sub(clip, "start", start)
    _sub(clip, "end", end)
    _sub(clip, "in", 0)
    _sub(clip, "out", duration)
    _marker(clip, segment, label)
    _revision_label(clip, segment)
    file_element = ET.SubElement(clip, "file", {"id": f"file-{clip_id}"})
    _sub(file_element, "name", Path(segment.placeholder_path).name)
    _sub(file_element, "pathurl", _path_url(segment.placeholder_path))
    _rate(file_element, timeline.fps)
    _sub(file_element, "duration", duration)
    media = _sub(file_element, "media")
    video = _sub(media, "video")
    characteristics = _sub(video, "samplecharacteristics")
    _sub(characteristics, "width", timeline.width)
    _sub(characteristics, "height", timeline.height)
    _sub(characteristics, "pixelaspectratio", "square")
    _rate(characteristics, timeline.fps)


def _voiceover_clip(
    track: ET.Element,
    segment: TimelineSegment,
    *,
    clip_id: str,
    fps: int,
    recorded_files: dict[str, str] | None = None,
    path_resolver: Callable[[str], str] | None = None,
) -> None:
    start = _frames(segment.start_sec, fps)
    end = max(_frames(segment.end_sec, fps), start + 1)
    duration = end - start
    recorded = segment.voiceover_kind == "recorded"
    in_frame, out_frame, file_duration = 0, duration, duration
    if recorded:
        try:
            in_frame, requested_out, file_duration = source_range(
                segment.source_in_sec,
                segment.source_out_sec,
                segment.audio_source_duration_sec or segment.source_out_sec,
                fps,
            )
        except ValueError as exc:
            raise ValueError(
                f"segment {segment.id} has no valid recorded voiceover range for XML export"
            ) from exc
        out_frame = min(in_frame + duration, requested_out)
        end = start + out_frame - in_frame
    clip = ET.SubElement(track, "clipitem", {"id": clip_id})
    _sub(clip, "name", segment.id)
    _sub(clip, "duration", file_duration if recorded else duration)
    _rate(clip, fps)
    _sub(clip, "start", start)
    _sub(clip, "end", end)
    _sub(clip, "in", in_frame)
    _sub(clip, "out", out_frame)
    _marker(clip, segment, segment.id)
    _revision_label(clip, segment)
    file_id = f"file-{clip_id}"
    if recorded and recorded_files is not None:
        # One full <file> per shared recording path; later clips only reference its id.
        path_key = str(Path(segment.wav_path).expanduser().resolve())
        known_id = recorded_files.get(path_key)
        if known_id is not None:
            ET.SubElement(clip, "file", {"id": known_id})
            file_id = ""
        else:
            file_id = f"file-voiceover-{len(recorded_files) + 1}"
            recorded_files[path_key] = file_id
    if file_id:
        file_element = ET.SubElement(clip, "file", {"id": file_id})
        _sub(file_element, "name", Path(segment.wav_path).name)
        _sub(file_element, "pathurl", _path_url(segment.wav_path))
        _rate(file_element, fps)
        _sub(file_element, "duration", file_duration)
        sample_rate, depth, channels = _wav_params(segment.wav_path, path_resolver)
        media = _sub(file_element, "media")
        audio = _sub(media, "audio")
        characteristics = _sub(audio, "samplecharacteristics")
        _sub(characteristics, "depth", depth)
        _sub(characteristics, "samplerate", sample_rate)
        _sub(audio, "channelcount", channels)
    source_track = _sub(clip, "sourcetrack")
    _sub(source_track, "mediatype", "audio")
    _sub(source_track, "trackindex", 1)


def build_nested_xml(
    timeline: FullTimeline | Mapping[str, Any],
    catalog: Mapping[str, object] | Sequence[object],
    *,
    plan: Mapping[str, Any] | None = None,
    path_resolver: Callable[[str], str] | None = None,
) -> str:
    """Return an XMEML v5 project containing viewing and final sequences.

    ``plan`` is the assembly plan (``stage2.assembly_plan.build_assembly_plan``) that decides
    whether each segment becomes a nested clip, a placeholder or nothing.  Without it the plan
    is built from the timeline alone, i.e. without a media mapping.  ``path_resolver`` maps a
    path written into the XML (host path) to the path readable by this process; it only affects
    WAV parameter probing, never the emitted ``pathurl``.
    """

    full_timeline = _coerce_timeline(timeline)
    sources = _coerce_sources(catalog)
    items = _plan_items(full_timeline, plan)
    _validate(full_timeline, sources, items)

    # Every rendered viewing belongs in RC_VIEWINGS, including files without a
    # selected quote yet. Entries pointing at the same physical file share one
    # RC_SRC sequence.
    sequence_by_source: dict[str, tuple[MediaSource, str, str, str]] = {}
    by_path: dict[str, tuple[MediaSource, str, str, str]] = {}
    used_xml_ids: set[str] = set()
    used_sequence_names: set[str] = set()
    for source_id in sorted(sources):
        source = sources[source_id]
        media_key = str(Path(source.path).expanduser().resolve())
        entry = by_path.get(media_key)
        if entry is None:
            base_id = f"sequence-rc-src-{_safe_id(source_id)}"
            sequence_id = base_id
            suffix = 2
            while sequence_id in used_xml_ids:
                sequence_id = f"{base_id}-{suffix}"
                suffix += 1
            used_xml_ids.add(sequence_id)
            desired_name = source.name.strip()
            if desired_name and Path(desired_name).suffix:
                desired_name = Path(desired_name).stem
            base_name = (
                desired_name
                if desired_name.startswith("RC_SRC_")
                else f"RC_SRC_{_display_token(desired_name or Path(source.path).stem)}"
            )
            sequence_name = base_name
            name_suffix = 2
            while sequence_name in used_sequence_names:
                sequence_name = f"{base_name}_{name_suffix}"
                name_suffix += 1
            used_sequence_names.add(sequence_name)
            entry = (source, sequence_id, f"file-{sequence_id}", sequence_name)
            by_path[media_key] = entry
        else:
            canonical = entry[0]
            if (
                abs(canonical.duration - source.duration) > 1.0 / full_timeline.fps
                or canonical.fps != source.fps
                or canonical.width != source.width
                or canonical.height != source.height
                or canonical.media_kind != source.media_kind
                or canonical.placeholder_path != source.placeholder_path
                or canonical.has_audio != source.has_audio
                or canonical.audio_channels != source.audio_channels
                or canonical.external_audio_path != source.external_audio_path
                or canonical.external_audio_duration_sec != source.external_audio_duration_sec
                or canonical.external_audio_channels != source.external_audio_channels
            ):
                raise ValueError(
                    f"catalog entries for {source.path} have inconsistent media metadata"
                )
        sequence_by_source[source_id] = entry

    root = ET.Element("xmeml", {"version": "5"})
    project = _sub(root, "project")
    _sub(project, "name", full_timeline.project)
    children = _sub(project, "children")
    viewing_bin = _sub(children, "bin")
    _sub(viewing_bin, "name", "RC_VIEWINGS")
    bin_children = _sub(viewing_bin, "children")
    for source, sequence_id, file_id, sequence_name in by_path.values():
        _source_sequence(bin_children, source, sequence_id, file_id, sequence_name)

    total_seconds = max(
        (segment.end_sec for segment in full_timeline.segments if segment.type != "tech"),
        default=0.0,
    )
    total_frames = _frames(total_seconds, full_timeline.fps)
    final = _sequence_header(
        children,
        sequence_id="sequence-rough-cut",
        name=f"ROUGH_CUT_{full_timeline.project}",
        duration=total_frames,
        fps=full_timeline.fps,
    )
    media = _sub(final, "media")
    video = _sub(media, "video")
    _video_format(video, full_timeline.width, full_timeline.height, full_timeline.fps)
    video_track = _sub(video, "track")
    audio = _sub(media, "audio")
    _audio_format(audio)
    source_audio_track = _sub(audio, "track")
    voiceover_track = _sub(audio, "track")
    translation_track = (
        _sub(audio, "track") if any(s.translation_audio for s in full_timeline.segments) else None
    )

    clip_number = 0
    recorded_files: dict[str, str] = {}
    for index, segment in enumerate(full_timeline.segments):
        status = items[index].get("status")
        if status == "skipped" or segment.type == "tech" or segment.duration_sec <= 0:
            continue
        entry = sequence_by_source.get(segment.source_id)
        if status == "ready" and segment.type in {"snh", "host", "life"}:
            if entry is None:
                raise ValueError(
                    f"segment {segment.id} is ready but source {segment.source_id!r} "
                    "is not in the media catalog"
                )
            source, sequence_id, _, sequence_name = entry
            clip_number += 1
            _nested_clip(
                video_track,
                segment,
                clip_id=f"clip-final-{clip_number}-v",
                source=source,
                sequence_id=sequence_id,
                sequence_name=sequence_name,
                media_type="video",
                timeline_fps=full_timeline.fps,
            )
            if source.has_audio_track:
                _nested_clip(
                    source_audio_track,
                    segment,
                    clip_id=f"clip-final-{clip_number}-a",
                    source=source,
                    sequence_id=sequence_id,
                    sequence_name=sequence_name,
                    media_type="audio",
                    timeline_fps=full_timeline.fps,
                )
            if segment.translation_audio and translation_track is not None:
                _translation_clip(translation_track, segment, full_timeline.fps, path_resolver)
        elif status == "placeholder" and segment.type in {"snh", "host", "life"}:
            if not segment.placeholder_path:
                raise ValueError(
                    f"segment {segment.id} is a placeholder but has no placeholder_path"
                )
            clip_number += 1
            _placeholder_clip(
                video_track,
                segment,
                clip_id=f"clip-final-{clip_number}-placeholder",
                timeline=full_timeline,
            )
            if segment.translation_audio and translation_track is not None:
                _translation_clip(translation_track, segment, full_timeline.fps, path_resolver)
        elif status == "ready" and segment.type == "zk" and segment.wav_path:
            clip_number += 1
            _voiceover_clip(
                voiceover_track,
                segment,
                clip_id=f"clip-final-{clip_number}-zk",
                fps=full_timeline.fps,
                recorded_files=recorded_files,
                path_resolver=path_resolver,
            )

    finalize_sequence(final, total_frames)
    ET.indent(root, space="  ")
    declaration = '<?xml version="1.0" encoding="UTF-8"?>\n'
    doctype = (
        '<!DOCTYPE xmeml PUBLIC "//Apple//DTD XMEML 1.0//EN" '
        '"http://www.apple.com/DTDs/XMEML-1.dtd">\n'
    )
    return declaration + doctype + ET.tostring(root, encoding="unicode")


# A compact alias is useful to callers that select the exporter module first.
build_xml = build_nested_xml
