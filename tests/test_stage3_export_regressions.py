"""Regression cases for XML preparation, companion media and build downloads."""

import json
from xml.etree import ElementTree as ET

import pytest

import api_stage3_routes
from stage2.timeline_parser import parse_normalized_timeline
from stage2.xml_export import build_xml
from stage3 import media_catalog
from test_stage3_api import _ImmediateThread, _complete_setup, _segment, client  # noqa: F401


def test_normalized_life_has_a_legacy_card_without_audio(tmp_path):
    block = {"type": "life", "uid": "life-1", "normalized_text": "Шум улицы", "order": 1}
    timeline = parse_normalized_timeline(
        {"status": "confirmed", "blocks": [block]}, tmp_path, tmp_path, "BRIK"
    )
    sequence = ET.fromstring(build_xml(timeline)).find("sequence")
    clip = sequence.find("media/video/track/clipitem")
    assert clip.findtext("name") == "RC_BLOCK life-1 | ЛАЙФ []"
    assert clip.findtext("file/pathurl").endswith("life1_placeholder.png")
    assert sequence.find("media/audio/track/clipitem") is None


def _write_timeline(paths, segment):
    paths["work"].mkdir(parents=True, exist_ok=True)
    data = {"project": "BRIK", "fps": 25, "normalization_revision": "norm-1", "segments": [segment]}
    (paths["work"] / "full_timeline.json").write_text(json.dumps(data), encoding="utf-8")


def _prepare_job(http, monkeypatch, **options):
    monkeypatch.setattr(api_stage3_routes.threading, "Thread", _ImmediateThread)
    started = http.post("/stage3/jobs/prepare/start", json={"project": "BRIK", **options})
    return http.get(started.json["result"]["status_url"]).json["result"]


def test_prepare_without_viewings_rejects_active_translation(client):  # noqa: F811
    http, app, monkeypatch = client
    paths = app.config["TEST_STAGE3_SERVICES"]._ensure_project("BRIK")
    (paths["root"] / "media/reviews").mkdir(parents=True)
    _write_timeline(paths, _segment("s1", "snh", 0, 2, translation_audio={"path": "ru.wav"}))
    response = http.post("/stage3/timeline/prepare", json={"project": "BRIK"})
    assert response.status_code == 409
    assert "перевод" in response.json["error"]
    job = _prepare_job(http, monkeypatch)
    assert job["status"] == "failed"
    assert "просмотровк" in job["error"]
    assert not job.get("result")


@pytest.fixture
def reviews(client):  # noqa: F811
    http, app, monkeypatch = client
    services = app.config["TEST_STAGE3_SERVICES"]
    paths = services._ensure_project("BRIK")
    folder = paths["root"] / "media/reviews"
    folder.mkdir(parents=True)
    (folder / "speaker.mov").write_bytes(b"movie")

    def probe(path, **kwargs):
        audio = path.suffix in {".wav", ".mp3"}
        return {
            "duration_sec": 3.0,
            "media_kind": "audio" if audio else "video",
            "has_audio": audio,
            "audio_channels": 1 if audio else 0,
            "audio_sample_rate": 48000 if audio else 0,
            "fps": None if audio else 50 if path.name == "extra.mp4" else 25,
            "width": None if audio else 640,
            "height": None if audio else 480,
        }

    monkeypatch.setattr(media_catalog, "probe_media", probe)
    result = http.post("/stage3/media/scan", json={"project": "BRIK"}).json["result"]
    source_id = result["sources"][0]["source_id"]
    _write_timeline(
        paths,
        _segment(
            "s1",
            "snh",
            0,
            0.28,
            source_id=source_id,
            source_in_sec=0.28,
            source_out_sec=0.56,
            match_status="confirmed",
        ),
    )
    return http, folder, services._sync_stores(paths)[0], source_id


def test_silent_video_then_added_wav_reaches_xml_and_build_status(reviews, monkeypatch):
    http, folder, store, source_id = reviews
    monkeypatch.setenv("ROUGH_CUT_HOST_PROJECTS_ROOT", "/Volumes/Montage")
    request = {"project": "BRIK", "mode": "complete"}
    silent = http.post("/stage3/timeline/prepare", json=request).json["result"]
    assert silent["silent_sources"] == ["media/reviews/speaker.mov"]
    root = ET.fromstring(http.get(silent["download_url"]).data)
    assert not root.findall(".//audio/track/clipitem")

    wav = folder / "speaker.wav"
    wav.write_bytes(b"voice")
    (folder / "speaker.mp3").write_bytes(b"alternative")
    assert http.post("/stage3/media/scan", json=request).status_code == 200
    assert store.get(source_id).guide_audio.endswith("speaker.wav")
    paired = http.post("/stage3/timeline/prepare", json=request).json["result"]
    assert paired["build_id"] != silent["build_id"]
    assert not paired["silent_sources"]
    root = ET.fromstring(http.get(paired["download_url"]).data)
    source = root.find("./project/children/bin/children/sequence/media")
    audio = source.find("audio/track/clipitem/file")
    assert audio.findtext("pathurl") == "file:///Volumes/Montage/BRIK/media/reviews/speaker.wav"
    assert audio.findtext("media/audio/channelcount") == "1"
    assert audio.findtext("media/audio/samplecharacteristics/samplerate") == "48000"
    assert audio.get("id") != source.find("video/track/clipitem/file").get("id")
    assert root.find("./project/children/sequence/media/audio/track/clipitem/sequence") is not None
    assert http.get("/stage3/status?project=BRIK").json["build"]["is_current"]
    wav.rename(folder / "removed.wav")
    assert "missing_audio" in http.get("/stage3/status?project=BRIK").json["build"]["stale_reasons"]


def test_unused_fps_conflict_needs_explicit_exclusion_and_rechecks_usage(reviews, monkeypatch):
    http, folder, _, _ = reviews
    (folder / "extra.mp4").write_bytes(b"unused")
    http.post("/stage3/media/scan", json={"project": "BRIK"})
    (conflict,) = http.get("/stage3/plan?project=BRIK").json["blockers"]
    assert conflict["fps"] == 50 and conflict["timeline_fps"] == 25
    assert not conflict["used"]
    job = _prepare_job(http, monkeypatch, mode="complete")
    assert job["error_code"] == "fps_conflict"
    assert job["blockers"] == [conflict]
    options = {"exclude_unused_source_ids": [conflict["source_id"]], "mode": "complete"}
    retry = _prepare_job(http, monkeypatch, **options)
    assert retry["status"] == "completed"
    assert retry["result"]["excluded_sources"] == [conflict]
    assert "extra.mp4" not in http.get(retry["result"]["download_url"]).text
    assert (folder / "extra.mp4").is_file()
    timeline = folder.parents[1] / "work/full_timeline.json"
    data = json.loads(timeline.read_text())
    data["segments"][0]["source_id"] = conflict["source_id"]
    timeline.write_text(json.dumps(data))
    blocked = http.post("/stage3/timeline/prepare", json={"project": "BRIK", **options})
    assert blocked.status_code == 409
    assert blocked.json["blockers"][0]["used"]


@pytest.mark.parametrize("reason", ["missing_wav", "changed_wav", "missing_media"])
def test_stale_media_rejects_latest_but_preserves_history(client, reason):  # noqa: F811
    http, paths = _complete_setup(client)
    response = http.post("/stage3/timeline/prepare", json={"project": "BRIK", "mode": "complete"})
    url = response.json["result"]["download_url"]
    assert "X-RC-Build-Stale" not in http.get(url).headers
    media = (
        paths["root"] / "media/v1.mp4" if reason == "missing_media" else paths["work"] / "zk.wav"
    )
    if reason == "changed_wav":
        media.write_bytes(b"y")
    else:
        media.rename(media.with_suffix(".old"))
    for route, key in [("status", "build"), ("builds", "latest")]:
        result = http.get(f"/stage3/{route}?project=BRIK").json[key]
        assert not result["is_current"]
        assert reason in result["stale_reasons"]
    assert http.get("/stage3/export/xml?project=BRIK").status_code == 409
    assert http.get(url).headers["X-RC-Build-Stale"] == "1"
