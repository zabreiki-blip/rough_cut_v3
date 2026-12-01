from __future__ import annotations

from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
import json
import unittest

import api
from stage1.normalization_memory import NormalizationMemory


class NormalizationApiTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = TemporaryDirectory()
        base = Path(self.temp.name).resolve()
        self.projects = base / "projects"
        self.memory = base / "data" / "normalization.sqlite3"
        self.projects.mkdir()
        self.projects_patch = patch.object(api, "PROJECTS_DIR", self.projects)
        self.root_patch = patch.object(api, "ROOT_DIR", base)
        self.memory_patch = patch.object(api, "NORMALIZATION_MEMORY_PATH", self.memory)
        self.projects_patch.start()
        self.root_patch.start()
        self.memory_patch.start()
        api.app.config.update(TESTING=True)
        self.client = api.app.test_client()

    def tearDown(self) -> None:
        self.memory_patch.stop()
        self.root_patch.stop()
        self.projects_patch.stop()
        self.temp.cleanup()

    def _source(self, project: str = "demo") -> Path:
        source = self.projects / project / "input" / "scenario.txt"
        source.parent.mkdir(parents=True, exist_ok=True)
        source.write_text(
            "ДИКТОР: Первый закадровый блок.\nСНХ, Герой: Ответ героя.\n",
            encoding="utf-8",
        )
        return source

    def test_list_projects_returns_only_valid_directories_sorted(self) -> None:
        for name in ("zeta", "alpha_02", "Русский_проект-01", "invalid project"):
            (self.projects / name).mkdir()
        (self.projects / "plain-file").write_text("not a project", encoding="utf-8")

        response = self.client.get("/projects")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.get_json(),
            {
                "ok": True,
                "projects": ["alpha_02", "zeta", "Русский_проект-01"],
            },
        )

    def test_cyrillic_project_name_is_accepted_end_to_end(self) -> None:
        source = self._source("Монтаж_01")

        response = self.client.post(
            "/stage1/normalization/generate",
            json={"project": "Монтаж_01", "input_path": str(source), "use_llm": False},
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()["project"], "Монтаж_01")

    def test_inbox_scenario_starts_normalization_with_repository_relative_path(self) -> None:
        source = self.projects / "demo" / "ЗАГРУЗИТЬ" / "Сценарии" / "Новый выпуск.txt"
        source.parent.mkdir(parents=True)
        source.write_text("ЗК: Первый закадровый блок.\n", encoding="utf-8")
        inbox = self.client.get("/stage4/inbox?project=demo").get_json()["result"]
        selected = inbox["scenario_files"][0]["relative_path"]
        self.assertEqual(selected, "ЗАГРУЗИТЬ/Сценарии/Новый выпуск.txt")

        class ImmediateThread:
            def __init__(self, target, args=(), kwargs=None, **_options):
                self.target, self.args, self.kwargs = target, args, kwargs or {}

            def start(self):
                self.target(*self.args, **self.kwargs)

        with patch.object(api.threading, "Thread", ImmediateThread):
            response = self.client.post(
                "/stage1/normalization-jobs/start",
                json={
                    "project": "demo",
                    "input_path": "projects/demo/" + selected,
                    "use_llm": False,
                },
            )
        self.assertEqual(response.status_code, 202)
        job = self.client.get(
            "/stage1/normalization-jobs/" + response.get_json()["result"]["id"]
        ).get_json()["result"]
        self.assertEqual(job["status"], "completed")
        self.assertEqual(Path(job["result"]["source"]), source)

    def test_normalization_job_accepts_fast_preset_and_rejects_unknown_preset(self) -> None:
        source = self._source()
        with patch.object(api.threading.Thread, "start"):
            response = self.client.post(
                "/stage1/normalization-jobs/start",
                json={"project": "demo", "input_path": str(source), "llm_preset": "fast"},
            )
        self.assertEqual(response.status_code, 202, response.get_json())
        self.assertEqual(response.get_json()["result"]["llm_preset"], "fast")
        api._release_normalization_project("demo")

        rejected = self.client.post(
            "/stage1/normalization-jobs/start",
            json={"project": "demo", "input_path": str(source), "llm_preset": "anything"},
        )
        self.assertEqual(rejected.status_code, 400)
        self.assertIn("llm_preset", rejected.get_json()["error"])

    def test_normalization_generate_endpoint_rejects_unknown_llm_preset(self) -> None:
        source = self._source()

        rejected = self.client.post(
            "/stage1/normalization/generate",
            json={
                "project": "demo",
                "input_path": str(source),
                "use_llm": False,
                "llm_preset": "turbo",
            },
        )

        self.assertEqual(rejected.status_code, 400)
        self.assertIn("llm_preset", rejected.get_json()["error"])

    def test_project_name_rejects_path_syntax(self) -> None:
        for project in ("../demo", "demo/test", "demo.test", "имя проекта"):
            with self.subTest(project=project):
                response = self.client.post(
                    "/stage1/normalization/generate",
                    json={"project": project},
                )
                self.assertEqual(response.status_code, 400)

    def test_generate_save_confirm_and_get(self) -> None:
        source = self._source()
        generated_response = self.client.post(
            "/stage1/normalization/generate",
            json={
                "project": "demo",
                "input_path": str(source),
                "use_llm": False,
                "hint": "ДИКТОР означает закадр",
            },
        )
        self.assertEqual(generated_response.status_code, 200, generated_response.get_json())
        generated = generated_response.get_json()["result"]
        self.assertEqual(generated["status"], "draft")
        self.assertEqual(generated["revision"], 1)
        self.assertEqual([block["type"] for block in generated["blocks"]], ["voiceover", "sync"])

        generated["blocks"][0]["normalized_text"] = "Исправленный текст."
        saved_response = self.client.put(
            "/stage1/normalization",
            json={"project": "demo", "revision": 1, "blocks": generated["blocks"]},
        )
        self.assertEqual(saved_response.status_code, 200, saved_response.get_json())
        saved = saved_response.get_json()["result"]
        self.assertEqual(saved["revision"], 2)
        self.assertEqual(saved["blocks"][0]["source"], "builtin_rule")

        confirmed_response = self.client.post(
            "/stage1/normalization/confirm",
            json={"project": "demo", "revision": 2},
        )
        self.assertEqual(confirmed_response.status_code, 200, confirmed_response.get_json())
        confirmed = confirmed_response.get_json()["result"]
        self.assertEqual(confirmed["status"], "confirmed")
        self.assertTrue((self.projects / "demo" / "work" / "scenario_prepared.json").exists())
        alternate = self.projects / "demo" / "work" / "alternate.json"
        alternate.write_text('{"items": []}', encoding="utf-8")
        bypass = self.client.post(
            "/stage1/tts",
            json={"project": "demo", "prepared_path": str(alternate), "dry_run": True},
        )
        self.assertEqual(bypass.status_code, 400)

        get_response = self.client.get("/stage1/normalization?project=demo")
        self.assertEqual(get_response.status_code, 200)
        self.assertEqual(get_response.get_json()["result"]["revision"], confirmed["revision"])

        timeline_response = self.client.post("/stage2/build", json={"project": "demo"})
        self.assertEqual(timeline_response.status_code, 200, timeline_response.get_json())
        timeline_result = timeline_response.get_json()["result"]
        self.assertEqual(timeline_result["zk"], 1)
        self.assertEqual(timeline_result["snh"], 1)
        exported = self.client.get("/stage2/export/xml?project=demo")
        self.assertEqual(exported.status_code, 200)
        self.assertRegex(
            exported.headers["Content-Disposition"],
            r'filename="demo_V\d+_\d{8}_\d{6}\.xml"',
        )
        timeline_path = self.projects / "demo" / "work" / "full_timeline.json"
        timeline_payload = json.loads(timeline_path.read_text(encoding="utf-8"))
        self.assertEqual(timeline_payload["schema_version"], 1)
        timeline_payload["segments"][0]["future_field"] = "ignored"
        timeline_path.write_text(
            json.dumps(timeline_payload, ensure_ascii=False),
            encoding="utf-8",
        )
        self.assertEqual(self.client.get("/stage2/export/xml?project=demo").status_code, 200)

        confirmed["blocks"][0]["normalized_text"] = "Ещё одна редакция."
        saved_again = self.client.put(
            "/stage1/normalization",
            json={
                "project": "demo",
                "revision": confirmed["revision"],
                "blocks": confirmed["blocks"],
            },
        ).get_json()["result"]
        reconfirmed = self.client.post(
            "/stage1/normalization/confirm",
            json={"project": "demo", "revision": saved_again["revision"]},
        )
        self.assertEqual(reconfirmed.status_code, 200, reconfirmed.get_json())
        self.assertEqual(
            self.client.get("/stage2/export/xml?project=demo").status_code,
            409,
        )

    def test_normalization_responses_include_current_confirmation_validation(self) -> None:
        source = self.projects / "demo" / "input" / "scenario.txt"
        source.parent.mkdir(parents=True, exist_ok=True)
        source.write_text("СНХ: Ответ без подписи.\n", encoding="utf-8")

        generated_response = self.client.post(
            "/stage1/normalization/generate",
            json={"project": "demo", "input_path": str(source), "use_llm": False},
        )
        self.assertEqual(generated_response.status_code, 200)
        generated = generated_response.get_json()["result"]
        self.assertEqual(generated["revision"], 1)
        self.assertEqual(
            [(issue["code"], issue["order"]) for issue in generated["validation"]],
            [("sync_no_speaker", 1)],
        )

        loaded = self.client.get("/stage1/normalization?project=demo").get_json()["result"]
        self.assertEqual(loaded["revision"], 1)
        self.assertEqual(loaded["validation"], generated["validation"])

        generated["blocks"][0]["speaker"] = "Иван Иванов"
        saved_response = self.client.put(
            "/stage1/normalization",
            json={
                "project": "demo",
                "revision": 1,
                "blocks": generated["blocks"],
            },
        )
        self.assertEqual(saved_response.status_code, 200)
        saved = saved_response.get_json()["result"]
        self.assertEqual(saved["revision"], 2)
        self.assertEqual(saved["validation"], [])
        self.assertIn("speaker", saved["blocks"][0]["manual_fields"])
        normalized_path = self.projects / "demo" / "work" / "scenario_normalized.json"
        self.assertNotIn("validation", json.loads(normalized_path.read_text(encoding="utf-8")))

    def test_async_normalization_job_returns_pollable_result(self) -> None:
        source = self._source()

        class ImmediateThread:
            def __init__(self, *, target, kwargs, **_unused):
                self.target = target
                self.kwargs = kwargs

            def start(self):
                self.target(**self.kwargs)

        with patch.object(api.threading, "Thread", ImmediateThread):
            response = self.client.post(
                "/stage1/normalization-jobs/start",
                json={"project": "demo", "input_path": str(source), "use_llm": False},
            )

        self.assertEqual(response.status_code, 202)
        job_id = response.get_json()["result"]["id"]
        status = self.client.get(f"/stage1/normalization-jobs/{job_id}")
        self.assertEqual(status.status_code, 200)
        self.assertEqual(status.get_json()["result"]["status"], "completed")
        self.assertTrue(status.get_json()["result"]["result"]["blocks"])
        self.assertIn("validation", status.get_json()["result"]["result"])
        with api._NORMALIZATION_JOBS_LOCK:
            api._NORMALIZATION_JOBS.clear()
        restored = self.client.get("/stage1/normalization-jobs/status?project=demo")
        self.assertEqual(restored.status_code, 200)
        self.assertEqual(restored.get_json()["result"]["status"], "completed")

    def _create_job(self, project: str = "demo") -> dict:
        return api._create_normalization_job(
            project,
            input_path=self._source(project),
            use_llm=False,
            hint="",
            llm_preset="fast",
        )

    def test_create_trims_oldest_terminal_jobs_and_keeps_active(self) -> None:
        with api._NORMALIZATION_JOBS_LOCK:
            api._NORMALIZATION_JOBS.clear()
            api._NORMALIZATION_JOBS["active"] = {
                "id": "active",
                "status": "running",
                "created_at": "2020-01-01T00:00:00+00:00",
            }
            for index in range(api._NORMALIZATION_JOBS_MAX):
                stamp = f"2099-01-01T00:00:{index:02d}+00:00"
                api._NORMALIZATION_JOBS[f"done-{index:02d}"] = {
                    "id": f"done-{index:02d}",
                    "status": "completed",
                    "created_at": stamp,
                    "finished_at": stamp,
                }
        try:
            created = self._create_job()
            with api._NORMALIZATION_JOBS_LOCK:
                ids = set(api._NORMALIZATION_JOBS)
            self.assertEqual(len(ids), api._NORMALIZATION_JOBS_MAX)
            self.assertIn("active", ids)
            self.assertIn(created["id"], ids)
            self.assertNotIn("done-00", ids)
            self.assertNotIn("done-01", ids)
            self.assertIn("done-02", ids)
        finally:
            with api._NORMALIZATION_JOBS_LOCK:
                api._NORMALIZATION_JOBS.clear()

    def test_create_expires_terminal_jobs_by_ttl_but_not_active(self) -> None:
        old = "2020-01-01T00:00:00+00:00"
        with api._NORMALIZATION_JOBS_LOCK:
            api._NORMALIZATION_JOBS.clear()
            api._NORMALIZATION_JOBS.update(
                {
                    "queued": {"id": "queued", "status": "queued", "created_at": old},
                    "stale": {
                        "id": "stale",
                        "status": "failed",
                        "created_at": old,
                        "finished_at": old,
                    },
                }
            )
        try:
            created = self._create_job()
            with api._NORMALIZATION_JOBS_LOCK:
                ids = set(api._NORMALIZATION_JOBS)
            self.assertEqual(ids, {"queued", created["id"]})
        finally:
            with api._NORMALIZATION_JOBS_LOCK:
                api._NORMALIZATION_JOBS.clear()

    def test_status_restores_interrupted_job_after_memory_reset(self) -> None:
        created = self._create_job()
        api._update_normalization_job(created["id"], status="running")
        with api._NORMALIZATION_JOBS_LOCK:
            api._NORMALIZATION_JOBS.clear()
        restored = self.client.get("/stage1/normalization-jobs/status?project=demo")
        self.assertEqual(restored.status_code, 200)
        result = restored.get_json()["result"]
        self.assertEqual(result["id"], created["id"])
        self.assertEqual(result["status"], "interrupted")
        self.assertTrue(result["finished_at"])

    def test_revision_conflict_is_409(self) -> None:
        source = self._source()
        response = self.client.post(
            "/stage1/normalization/generate",
            json={"project": "demo", "input_path": str(source), "use_llm": False},
        )
        blocks = response.get_json()["result"]["blocks"]
        conflict = self.client.put(
            "/stage1/normalization",
            json={"project": "demo", "revision": 99, "blocks": blocks},
        )
        self.assertEqual(conflict.status_code, 409)

    def test_reset_restores_source_without_touching_outputs_or_wav(self) -> None:
        source = self._source()
        generated = self.client.post(
            "/stage1/normalization/generate",
            json={"project": "demo", "input_path": str(source), "use_llm": False},
        ).get_json()["result"]
        confirmed_response = self.client.post(
            "/stage1/normalization/confirm",
            json={"project": "demo", "revision": generated["revision"]},
        )
        confirmed = confirmed_response.get_json()["result"]
        project = self.projects / "demo"
        prepared = project / "work" / "scenario_prepared.json"
        raw = project / "work" / "scenario_raw.txt"
        wav = project / "speaker" / "zk1.wav"
        wav.parent.mkdir(parents=True, exist_ok=True)
        wav.write_bytes(b"existing wav sentinel")
        prepared_before = prepared.read_bytes()
        raw_before = raw.read_bytes()

        response = self.client.post(
            "/stage1/normalization/reset",
            json={"project": "demo", "revision": confirmed["revision"]},
        )

        self.assertEqual(response.status_code, 200, response.get_json())
        reset = response.get_json()["result"]
        self.assertEqual(reset["status"], "draft")
        self.assertEqual(reset["revision"], confirmed["revision"] + 1)
        self.assertEqual(reset["blocks"], [])
        self.assertEqual(prepared.read_bytes(), prepared_before)
        self.assertEqual(raw.read_bytes(), raw_before)
        self.assertEqual(wav.read_bytes(), b"existing wav sentinel")
        self.assertEqual(
            self.client.post("/stage1/tts", json={"project": "demo", "dry_run": True}).status_code,
            409,
        )
        stale = self.client.post(
            "/stage1/normalization/reset",
            json={"project": "demo", "revision": confirmed["revision"]},
        )
        self.assertEqual(stale.status_code, 409)

    def test_get_imports_legacy_outputs_as_unconfirmed_draft(self) -> None:
        source = self._source()
        work = source.parent.parent / "work"
        work.mkdir(parents=True)
        (work / "scenario_prepared.json").write_text(
            json.dumps(
                {
                    "source": str(source),
                    "items": [
                        {
                            "id": "zk1",
                            "text_original": "Старый текст",
                            "text_for_tts": "Старый текст",
                            "pause_ms": 300,
                        }
                    ],
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        (work / "scenario_raw.txt").write_text("ЗК1: Старый текст\n", encoding="utf-8")

        response = self.client.get("/stage1/normalization?project=demo")
        self.assertEqual(response.status_code, 200, response.get_json())
        result = response.get_json()["result"]
        self.assertEqual(result["status"], "draft")
        self.assertEqual(result["blocks"][0]["type"], "voiceover")
        self.assertIn("Imported legacy", result["warnings"][0])

    def test_pipeline_is_gated_but_phrase_preview_is_not(self) -> None:
        gated = self.client.post("/stage1/tts", json={"project": "demo", "dry_run": True})
        self.assertEqual(gated.status_code, 409)
        self.assertEqual(gated.get_json()["error"], "normalization_confirmation_required")

        with patch.object(api, "synthesize_phrase", return_value={"file": "", "dry_run": True}):
            preview = self.client.post(
                "/stage1/tts-phrase",
                json={"project": "demo", "text": "Проверка", "dry_run": True},
            )
        self.assertEqual(preview.status_code, 200, preview.get_json())

    def test_tts_clear_removes_current_outputs_but_preserves_versioned_assets(self) -> None:
        paths = api._ensure_project("demo")
        (paths["speaker"] / "zk1.wav").write_bytes(b"current wav")
        (paths["speaker"] / "zk1.wav.meta").write_text('{"fingerprint":"old"}', encoding="utf-8")
        (paths["speaker"] / "manifest.json").write_text('{"items":[]}', encoding="utf-8")
        historic = paths["voiceover_assets"] / "uid-1" / "old.wav"
        historic.parent.mkdir(parents=True, exist_ok=True)
        historic.write_bytes(b"historic wav")
        paths["normalized"].write_text('{"scenario_revision_id":"rev_7"}', encoding="utf-8")
        paths["tts_job_status"].write_text(
            '{"id":"old-job","project":"demo","status":"completed"}', encoding="utf-8"
        )
        with api._TTS_JOBS_LOCK:
            api._TTS_JOBS["old-job"] = {"id": "old-job", "project": "demo", "status": "completed"}

        response = self.client.post("/stage1/tts/clear", json={"project": "demo"})

        self.assertEqual(response.status_code, 200, response.get_json())
        self.assertFalse((paths["speaker"] / "zk1.wav").exists())
        self.assertFalse((paths["speaker"] / "zk1.wav.meta").exists())
        self.assertFalse((paths["speaker"] / "manifest.json").exists())
        self.assertFalse(paths["tts_job_status"].exists())
        self.assertEqual(historic.read_bytes(), b"historic wav")
        active_manifest = json.loads(paths["active_voiceover_manifest"].read_text(encoding="utf-8"))
        self.assertEqual(active_manifest["scenario_revision_id"], "rev_7")
        self.assertEqual(active_manifest["items"], [])
        with api._TTS_JOBS_LOCK:
            self.assertNotIn("old-job", api._TTS_JOBS)

    def test_tts_clear_is_rejected_while_project_job_is_active(self) -> None:
        api._ensure_project("demo")
        with api._TTS_JOBS_LOCK:
            api._TTS_ACTIVE_PROJECTS.add("demo")
        try:
            response = self.client.post("/stage1/tts/clear", json={"project": "demo"})
        finally:
            with api._TTS_JOBS_LOCK:
                api._TTS_ACTIVE_PROJECTS.discard("demo")

        self.assertEqual(response.status_code, 409, response.get_json())

    def test_confirmed_pipeline_is_gated_after_source_changes(self) -> None:
        source = self._source()
        generated = self.client.post(
            "/stage1/normalization/generate",
            json={"project": "demo", "input_path": str(source), "use_llm": False},
        ).get_json()["result"]
        confirmed = self.client.post(
            "/stage1/normalization/confirm",
            json={"project": "demo", "revision": generated["revision"]},
        )
        self.assertEqual(confirmed.status_code, 200, confirmed.get_json())

        source.write_text("ДИКТОР: Изменённый сценарий\n", encoding="utf-8")
        gated = self.client.post("/stage1/tts", json={"project": "demo", "dry_run": True})

        self.assertEqual(gated.status_code, 409)
        self.assertEqual(gated.get_json()["reason"], "source_changed")

    def test_tts_rejects_prepared_file_overwritten_after_confirmation(self) -> None:
        source = self._source()
        generated = self.client.post(
            "/stage1/normalization/generate",
            json={"project": "demo", "input_path": str(source), "use_llm": False},
        ).get_json()["result"]
        confirmed = self.client.post(
            "/stage1/normalization/confirm",
            json={"project": "demo", "revision": generated["revision"]},
        )
        self.assertEqual(confirmed.status_code, 200, confirmed.get_json())
        prepared = self.projects / "demo" / "work" / "scenario_prepared.json"
        prepared.write_text('{"items": []}', encoding="utf-8")

        gated = self.client.post("/stage1/tts", json={"project": "demo", "dry_run": True})

        self.assertEqual(gated.status_code, 409)
        self.assertEqual(gated.get_json()["error"], "normalization_projection_stale")

    def test_memory_crud(self) -> None:
        created_response = self.client.post(
            "/stage1/normalization/memory",
            json={"alias": "Голос автора", "block_type": "voiceover"},
        )
        self.assertEqual(created_response.status_code, 201, created_response.get_json())
        rule_id = created_response.get_json()["result"]["id"]

        listed = self.client.get("/stage1/normalization/memory?block_type=voiceover")
        self.assertEqual(len(listed.get_json()["result"]["rules"]), 1)

        updated = self.client.patch(
            f"/stage1/normalization/memory/{rule_id}", json={"status": "disabled"}
        )
        self.assertEqual(updated.status_code, 200, updated.get_json())
        self.assertEqual(updated.get_json()["result"]["status"], "disabled")

        deleted = self.client.delete(f"/stage1/normalization/memory/{rule_id}")
        self.assertEqual(deleted.status_code, 200, deleted.get_json())
        self.assertTrue(deleted.get_json()["result"])

    def test_learning_preview_is_read_only_and_this_time_does_not_learn(self) -> None:
        source = self.projects / "demo" / "input" / "scenario.txt"
        source.parent.mkdir(parents=True, exist_ok=True)
        source.write_text("ГОЛОС ЛЕТОПИСЦА: Текст\n", encoding="utf-8")
        draft = self.client.post(
            "/stage1/normalization/generate",
            json={"project": "demo", "input_path": str(source), "use_llm": False},
        ).get_json()["result"]
        draft["blocks"][0]["type"] = "voiceover"
        draft["blocks"][0]["text_for_tts"] = "Текст"
        saved = self.client.put(
            "/stage1/normalization",
            json={"project": "demo", "revision": 1, "blocks": draft["blocks"]},
        ).get_json()["result"]
        normalized_path = self.projects / "demo" / "work" / "scenario_normalized.json"
        before = normalized_path.read_bytes()

        preview = self.client.post(
            "/stage1/normalization/confirm/preview",
            json={"project": "demo", "revision": saved["revision"]},
        )
        self.assertEqual(preview.status_code, 200, preview.get_json())
        candidates = preview.get_json()["result"]["candidates"]
        self.assertEqual(len(candidates), 1)
        self.assertEqual(normalized_path.read_bytes(), before)
        confirmed = self.client.post(
            "/stage1/normalization/confirm",
            json={
                "project": "demo",
                "revision": saved["revision"],
                "learning_decisions": [
                    {
                        "candidate_id": candidates[0]["id"],
                        "action": "this_time",
                    }
                ],
            },
        )
        self.assertEqual(confirmed.status_code, 200, confirmed.get_json())
        with NormalizationMemory(self.memory) as memory:
            self.assertEqual(memory.list_rules(scope="marker"), [])

    def test_confirm_preview_reports_validation_and_tts_projection(self) -> None:
        source = self._source()
        generated = self.client.post(
            "/stage1/normalization/generate",
            json={"project": "demo", "input_path": str(source), "use_llm": False},
        ).get_json()["result"]
        blocks = generated["blocks"]
        bad = dict(blocks[0], normalized_text="СНХ Первый закадровый блок.")
        bad["text_for_tts"] = "СНХ Первый закадровый блок."
        saved = self.client.put(
            "/stage1/normalization",
            json={"project": "demo", "revision": 1, "blocks": [bad, *blocks[1:]]},
        ).get_json()["result"]
        normalized_path = self.projects / "demo" / "work" / "scenario_normalized.json"
        before = normalized_path.read_bytes()

        preview = self.client.post(
            "/stage1/normalization/confirm/preview",
            json={"project": "demo", "revision": saved["revision"]},
        )

        self.assertEqual(preview.status_code, 200, preview.get_json())
        result = preview.get_json()["result"]
        self.assertEqual(result["revision"], saved["revision"])
        self.assertEqual(result["validation"], saved["validation"])
        self.assertIn("candidates", result)
        blocking = [i for i in result["validation"] if i["severity"] == "error"]
        self.assertIn("service_label_in_tts", {i["code"] for i in blocking})
        hit = [i for i in blocking if i["code"] == "service_label_in_tts"]
        self.assertEqual([i["uid"] for i in hit], [bad["uid"]])
        self.assertEqual(set(hit[0]), {"code", "uid", "order", "message", "severity"})
        self.assertEqual(
            result["tts_preview"],
            [
                {
                    "uid": bad["uid"],
                    "order": bad["order"],
                    "text_for_tts": bad["text_for_tts"],
                }
            ],
        )
        self.assertEqual(normalized_path.read_bytes(), before, "preview must stay read-only")
        self.assertFalse((self.projects / "demo" / "work" / "scenario_prepared.json").exists())

    def test_preview_cleans_legacy_splice_markers_without_writing_draft(self) -> None:
        source = self._source()
        generated = self.client.post(
            "/stage1/normalization/generate",
            json={"project": "demo", "input_path": str(source), "use_llm": False},
        ).get_json()["result"]
        block = generated["blocks"][0]
        block["normalized_text"] = block["text_for_tts"] = "Первый СКЛ закадровый блок."
        normalized_path = self.projects / "demo" / "work" / "scenario_normalized.json"
        normalized_path.write_text(json.dumps(generated, ensure_ascii=False), encoding="utf-8")
        before = normalized_path.read_bytes()

        response = self.client.post(
            "/stage1/normalization/confirm/preview",
            json={"project": "demo", "revision": generated["revision"]},
        )
        self.assertEqual(response.status_code, 200, response.get_json())
        preview = response.get_json()["result"]
        self.assertFalse([i for i in preview["validation"] if i["severity"] == "error"])
        self.assertEqual(preview["tts_preview"][0]["text_for_tts"], "Первый закадровый блок.")
        self.assertEqual(normalized_path.read_bytes(), before)

        response = self.client.post(
            "/stage1/normalization/confirm",
            json={"project": "demo", "revision": generated["revision"]},
        )
        self.assertEqual(response.status_code, 200, response.get_json())
        confirmed = response.get_json()["result"]
        self.assertEqual(
            confirmed["blocks"][0]["text_for_tts"], preview["tts_preview"][0]["text_for_tts"]
        )
        self.assertEqual(confirmed["blocks"][0]["original_text"], block["original_text"])

    def test_defective_block_cannot_be_confirmed_by_any_request(self) -> None:
        source = self._source()
        generated = self.client.post(
            "/stage1/normalization/generate",
            json={"project": "demo", "input_path": str(source), "use_llm": False},
        ).get_json()["result"]
        blocks = generated["blocks"]
        bad = dict(blocks[0], normalized_text="СНХ Первый закадровый блок.")
        bad["text_for_tts"] = "СНХ Первый закадровый блок."
        defective = [bad, *blocks[1:]]

        # 1. Save the defect, then confirm it plainly.
        saved = self.client.put(
            "/stage1/normalization",
            json={
                "project": "demo",
                "revision": 1,
                "blocks": defective,
                "status": "confirmed",
                "confirmed_at": "2026-01-01T00:00:00+00:00",
            },
        ).get_json()["result"]
        self.assertEqual(saved["status"], "draft")
        direct = self.client.post(
            "/stage1/normalization/confirm", json={"project": "demo", "revision": 2}
        )
        # 2. Save-and-confirm in one request.
        combined = self.client.post(
            "/stage1/normalization/confirm",
            json={"project": "demo", "revision": 2, "blocks": defective},
        )
        for response in (direct, combined):
            self.assertEqual(response.status_code, 422, response.get_json())
            body = response.get_json()
            self.assertEqual(body["error"], "normalization_validation_failed")
            self.assertTrue(body["errors"])
            self.assertIn("service_label_in_tts", body["codes"])
            hit = [i for i in body["issues"] if i["code"] == "service_label_in_tts"]
            self.assertEqual([i["uid"] for i in hit], [bad["uid"]])
        # Nothing was published: TTS and the confirmed gate stay closed.
        self.assertFalse((self.projects / "demo" / "work" / "scenario_prepared.json").exists())
        current = self.client.get("/stage1/normalization?project=demo").get_json()["result"]
        self.assertEqual(current["status"], "draft")
        tts = self.client.post("/stage1/tts", json={"project": "demo", "dry_run": True})
        self.assertGreaterEqual(tts.status_code, 400)

        # The same data after the fix is confirmable.
        fixed = self.client.post(
            "/stage1/normalization/confirm",
            json={"project": "demo", "revision": current["revision"], "blocks": blocks},
        )
        self.assertEqual(fixed.status_code, 200, fixed.get_json())

    def test_confirm_rejects_forged_learning_candidate(self) -> None:
        source = self.projects / "demo" / "input" / "scenario.txt"
        source.parent.mkdir(parents=True, exist_ok=True)
        source.write_text("ГОЛОС ЛЕТОПИСЦА: Текст\n", encoding="utf-8")
        draft = self.client.post(
            "/stage1/normalization/generate",
            json={"project": "demo", "input_path": str(source), "use_llm": False},
        ).get_json()["result"]
        draft["blocks"][0]["type"] = "voiceover"
        draft["blocks"][0]["text_for_tts"] = "Текст"
        saved = self.client.put(
            "/stage1/normalization",
            json={"project": "demo", "revision": 1, "blocks": draft["blocks"]},
        ).get_json()["result"]

        response = self.client.post(
            "/stage1/normalization/confirm",
            json={
                "project": "demo",
                "revision": saved["revision"],
                "learning_decisions": [
                    {
                        "candidate_id": "forged-candidate",
                        "action": "remember",
                    }
                ],
            },
        )

        self.assertEqual(response.status_code, 400, response.get_json())
        with NormalizationMemory(self.memory) as memory:
            self.assertEqual(memory.list_rules(scope="marker"), [])

    def _history_project(self) -> tuple[dict, Path]:
        """generate, edit, confirm, regenerate, edit again.

        History then holds the confirmed revision (edited text); the current draft differs.
        """
        source = self._source()
        generate = {"project": "demo", "input_path": str(source), "use_llm": False}
        draft = self.client.post("/stage1/normalization/generate", json=generate).get_json()[
            "result"
        ]
        draft["blocks"][0]["normalized_text"] = "Исправленный текст."
        saved = self.client.put(
            "/stage1/normalization",
            json={"project": "demo", "revision": 1, "blocks": draft["blocks"]},
        ).get_json()["result"]
        confirmed = self.client.post(
            "/stage1/normalization/confirm",
            json={"project": "demo", "revision": saved["revision"]},
        )
        self.assertEqual(confirmed.status_code, 200, confirmed.get_json())
        regenerated = self.client.post("/stage1/normalization/generate", json=generate)
        self.assertEqual(regenerated.status_code, 200, regenerated.get_json())
        current = regenerated.get_json()["result"]
        current["blocks"][1]["normalized_text"] = "Другой ответ героя."
        edited = self.client.put(
            "/stage1/normalization",
            json={"project": "demo", "revision": current["revision"], "blocks": current["blocks"]},
        )
        self.assertEqual(edited.status_code, 200, edited.get_json())
        return edited.get_json()["result"], source

    def _first_snapshot(self) -> dict:
        response = self.client.get("/stage1/normalization/history?project=demo")
        self.assertEqual(response.status_code, 200, response.get_json())
        return response.get_json()["history"][0]

    def test_history_lists_snapshots_without_filesystem_paths(self) -> None:
        self._history_project()

        response = self.client.get("/stage1/normalization/history?project=demo")

        self.assertEqual(response.status_code, 200, response.get_json())
        items = response.get_json()["history"]
        self.assertEqual(len(items), 1)
        self.assertEqual(
            sorted(items[0]),
            ["blocks", "confirmed_at", "created_at", "name", "revision", "status"],
        )
        self.assertEqual(items[0]["status"], "confirmed")
        self.assertNotIn(self.temp.name, json.dumps(response.get_json()))
        self.assertNotIn("path", items[0])
        empty = self.client.get("/stage1/normalization/history?project=empty")
        self.assertEqual(empty.get_json()["history"], [])

    def test_history_diff_and_error_statuses(self) -> None:
        self._history_project()
        name = self._first_snapshot()["name"]

        ok = self.client.get(f"/stage1/normalization/history/{name}/diff?project=demo")

        self.assertEqual(ok.status_code, 200, ok.get_json())
        result = ok.get_json()["result"]
        self.assertIn("summary", result)
        self.assertTrue([c for c in result["changes"] if c["status"] != "unchanged"])
        bad = self.client.get("/stage1/normalization/history/evil.json/diff?project=demo")
        self.assertEqual(bad.status_code, 400)
        missing = self.client.get(
            "/stage1/normalization/history/20000101T000000000000Z_rev1.json/diff?project=demo"
        )
        self.assertEqual(missing.status_code, 404)

    def test_history_restore_makes_draft_and_keeps_prepared(self) -> None:
        current, _ = self._history_project()
        prepared = self.projects / "demo" / "work" / "scenario_prepared.json"
        prepared_before = prepared.read_bytes()
        name = self._first_snapshot()["name"]
        url = f"/stage1/normalization/history/{name}/restore"
        revision = current["revision"]

        no_revision = self.client.post(url, json={"project": "demo"})
        self.assertEqual(no_revision.status_code, 400)
        conflict = self.client.post(url, json={"project": "demo", "expected_revision": 1})
        self.assertEqual(conflict.status_code, 409)
        bad_name = self.client.post(
            "/stage1/normalization/history/evil.json/restore",
            json={"project": "demo", "expected_revision": revision},
        )
        self.assertEqual(bad_name.status_code, 400)
        missing = self.client.post(
            "/stage1/normalization/history/20000101T000000000000Z_rev1.json/restore",
            json={"project": "demo", "expected_revision": revision},
        )
        self.assertEqual(missing.status_code, 404)

        response = self.client.post(url, json={"project": "demo", "expected_revision": revision})

        self.assertEqual(response.status_code, 200, response.get_json())
        restored = response.get_json()["result"]
        self.assertEqual(restored["status"], "draft")
        self.assertEqual(restored["revision"], revision + 1)
        self.assertEqual(restored["blocks"][0]["normalized_text"], "Исправленный текст.")
        self.assertNotEqual(restored["blocks"][1]["normalized_text"], "Другой ответ героя.")
        self.assertEqual(prepared.read_bytes(), prepared_before)
        loaded = self.client.get("/stage1/normalization?project=demo").get_json()["result"]
        self.assertEqual(loaded["status"], "draft")
        self.assertEqual(loaded["revision"], revision + 1)

    def test_history_restore_source_changed_is_409(self) -> None:
        current, source = self._history_project()
        name = self._first_snapshot()["name"]
        source.write_text("ДИКТОР: Совсем другой текст.\n", encoding="utf-8")

        response = self.client.post(
            f"/stage1/normalization/history/{name}/restore",
            json={"project": "demo", "expected_revision": current["revision"]},
        )

        self.assertEqual(response.status_code, 409, response.get_json())


if __name__ == "__main__":
    unittest.main()
