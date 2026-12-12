from xml.etree import ElementTree as ET

import pytest

from stage2.models import FullTimeline, TimelineSegment
from stage2.xml_export import build_xml
from stage3.nested_xml import build_nested_xml


def _root(xml: str) -> ET.Element:
    return ET.fromstring(xml.split("\n", 2)[2])


@pytest.mark.parametrize("boundary,frame", [(7 / 25, 7), (14 / 25, 14)])
def test_legacy_export_snaps_float_noise_to_exact_frame(boundary: float, frame: int) -> None:
    timeline = FullTimeline(
        project="P",
        fps=25,
        segments=[
            TimelineSegment(
                id="zk",
                type="zk",
                text="x",
                start_sec=0,
                duration_sec=boundary,
                wav_path="/tmp/x.wav",
            )
        ],
    )
    root = _root(build_xml(timeline))
    clip = root.find("./sequence/media/audio/track/clipitem")
    assert clip is not None
    assert clip.findtext("end") == str(frame)
    assert clip.findtext("duration") == str(frame)
    assert root.findtext("./sequence/duration") == str(frame)


def test_nested_same_fps_source_clip_and_master_share_exact_frame_duration() -> None:
    timeline = FullTimeline(
        project="P",
        fps=25,
        segments=[
            TimelineSegment(
                id="s",
                type="snh",
                text="x",
                start_sec=0,
                duration_sec=14 / 25,
                source_id="v",
                source_in_sec=7 / 25,
                source_out_sec=21 / 25,
                match_status="confirmed",
            )
        ],
    )
    root = _root(
        build_nested_xml(
            timeline,
            {
                "v": {
                    "path": "/tmp/v.mp4",
                    "duration": 2,
                    "fps": 25,
                }
            },
        )
    )
    master = root.find("./project/children/sequence")
    clip = master.find("./media/video/track/clipitem")
    assert clip is not None
    # `duration` describes the nested source sequence; clip out-in is the used range.
    assert clip.findtext("duration") == "50"
    assert clip.findtext("end") == "14"
    assert clip.findtext("in") == "7"
    assert clip.findtext("out") == "21"
    assert master.findtext("duration") == "14"


def test_short_legacy_clip_does_not_extend_past_master_sequence() -> None:
    timeline = FullTimeline(
        project="P",
        fps=25,
        segments=[
            TimelineSegment(
                id="zk",
                type="zk",
                text="x",
                start_sec=0.001,
                duration_sec=0.001,
                wav_path="/tmp/x.wav",
            )
        ],
    )
    root = _root(build_xml(timeline))
    clip = root.find("./sequence/media/audio/track/clipitem")
    assert clip is not None
    assert int(clip.findtext("end")) <= int(root.findtext("./sequence/duration"))


def test_nested_rejects_source_out_beyond_media_without_frame_tolerance() -> None:
    timeline = FullTimeline(
        project="P",
        fps=25,
        segments=[
            TimelineSegment(
                id="s",
                type="snh",
                text="x",
                duration_sec=1.04,
                source_id="v",
                source_in_sec=0,
                source_out_sec=1.04,
                match_status="confirmed",
            )
        ],
    )
    with pytest.raises(ValueError, match="exceeds media duration"):
        build_nested_xml(
            timeline,
            {
                "v": {
                    "path": "/tmp/v.mp4",
                    "duration": 1,
                    "fps": 25,
                }
            },
        )


def test_nested_arbitrary_origins_keep_timeline_and_source_spans_equal() -> None:
    timeline = FullTimeline(
        project="P",
        fps=25,
        segments=[
            TimelineSegment(
                id="s",
                type="snh",
                text="x",
                start_sec=0.103,
                duration_sec=0.28,
                source_id="v",
                source_in_sec=0.037,
                source_out_sec=0.317,
                match_status="confirmed",
            )
        ],
    )
    root = _root(
        build_nested_xml(
            timeline,
            {
                "v": {
                    "path": "/tmp/v.mp4",
                    "duration": 2,
                    "fps": 25,
                }
            },
        )
    )
    clip = root.find("./project/children/sequence/media/video/track/clipitem")
    assert clip is not None
    timeline_span = int(clip.findtext("end")) - int(clip.findtext("start"))
    source_span = int(clip.findtext("out")) - int(clip.findtext("in"))
    assert timeline_span == source_span == 7


def test_external_audio_ending_before_source_in_emits_no_final_audio_clip() -> None:
    timeline = FullTimeline(
        project="P",
        fps=25,
        segments=[
            TimelineSegment(
                id="s",
                type="snh",
                text="x",
                duration_sec=1,
                source_id="v",
                source_in_sec=3,
                source_out_sec=4,
                match_status="confirmed",
            )
        ],
    )
    root = _root(
        build_nested_xml(
            timeline,
            {
                "v": {
                    "path": "/tmp/v.mp4",
                    "duration": 5,
                    "fps": 25,
                    "has_audio": False,
                    "external_audio_path": "/tmp/v.wav",
                    "external_audio_duration_sec": 2,
                }
            },
        )
    )
    final = root.find("./project/children/sequence")
    assert final is not None
    assert len(final.findall("./media/video/track/clipitem")) == 1
    assert len(final.findall("./media/audio/track/clipitem")) == 0


def test_positive_subframe_source_span_expands_to_one_frame_within_media() -> None:
    timeline = FullTimeline(
        project="P",
        fps=25,
        segments=[
            TimelineSegment(
                id="s",
                type="snh",
                text="x",
                duration_sec=0.001,
                source_id="v",
                source_in_sec=0.041,
                source_out_sec=0.042,
                match_status="confirmed",
            )
        ],
    )
    root = _root(
        build_nested_xml(
            timeline,
            {
                "v": {
                    "path": "/tmp/v.mp4",
                    "duration": 2,
                    "fps": 25,
                }
            },
        )
    )
    clip = root.find("./project/children/sequence/media/video/track/clipitem")
    assert clip is not None
    assert int(clip.findtext("out")) - int(clip.findtext("in")) == 1
    assert int(clip.findtext("end")) - int(clip.findtext("start")) == 1


def test_nested_translation_tail_extends_master_duration() -> None:
    timeline = FullTimeline(
        project="P",
        fps=25,
        segments=[
            TimelineSegment(
                id="s",
                type="snh",
                text="x",
                duration_sec=1,
                source_id="v",
                source_in_sec=0,
                source_out_sec=1,
                match_status="confirmed",
                translation_audio={
                    "path": "/tmp/translation.wav",
                    "source_in_sec": 0,
                    "source_out_sec": 2,
                    "source_duration_sec": 2,
                    "timeline_offset_sec": 0.5,
                    "gain_db": 0,
                    "duck_db": -18,
                    "fade_sec": 0.1,
                },
            )
        ],
    )
    root = _root(
        build_nested_xml(
            timeline,
            {
                "v": {
                    "path": "/tmp/v.mp4",
                    "duration": 5,
                    "fps": 25,
                }
            },
        )
    )
    final = root.find("./project/children/sequence")
    assert final is not None
    assert final.findtext("duration") == "63"
    assert final.findtext("./media/audio/track[3]/clipitem/end") == "63"


def test_source_end_with_float_noise_inside_same_media_frame_is_allowed() -> None:
    timeline = FullTimeline(
        project="P",
        fps=25,
        segments=[
            TimelineSegment(
                id="s",
                type="snh",
                text="x",
                duration_sec=1,
                source_id="v",
                source_in_sec=0,
                source_out_sec=1 + 1e-12,
                match_status="confirmed",
            )
        ],
    )
    build_nested_xml(
        timeline,
        {
            "v": {
                "path": "/tmp/v.mp4",
                "duration": 1,
                "fps": 25,
            }
        },
    )


def test_legacy_rejects_same_track_overlap_created_by_frame_quantization() -> None:
    timeline = FullTimeline(
        project="P",
        fps=25,
        segments=[
            TimelineSegment(
                id="a",
                type="zk",
                text="a",
                start_sec=0.001,
                duration_sec=0.001,
                wav_path="/tmp/a.wav",
            ),
            TimelineSegment(
                id="b",
                type="zk",
                text="b",
                start_sec=0.002,
                duration_sec=0.001,
                wav_path="/tmp/b.wav",
            ),
        ],
    )
    with pytest.raises(ValueError, match="overlap after frame quantization"):
        build_xml(timeline)


@pytest.mark.parametrize("nested", [False, True])
def test_recorded_subframe_at_media_end_uses_last_available_frame(nested: bool) -> None:
    timeline = FullTimeline(
        project="P",
        fps=25,
        segments=[
            TimelineSegment(
                id="zk",
                type="zk",
                text="x",
                duration_sec=0.005,
                wav_path="/tmp/take.wav",
                voiceover_kind="recorded",
                source_in_sec=0.995,
                source_out_sec=1,
                audio_source_duration_sec=1,
            )
        ],
    )
    root = _root(build_nested_xml(timeline, {}) if nested else build_xml(timeline))
    path = "./project/children/sequence" if nested else "./sequence"
    clip = root.find(path + "/media/audio/track/clipitem")
    assert clip is not None
    assert (clip.findtext("in"), clip.findtext("out"), clip.findtext("file/duration")) == (
        "24",
        "25",
        "25",
    )
