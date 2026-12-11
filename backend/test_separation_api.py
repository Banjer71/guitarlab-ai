"""FastAPI tests for submitting stored songs to the mocked Disband client."""

from __future__ import annotations

import asyncio
import hashlib
import json
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import AsyncMock, patch

import httpx

import disband
import diagnose_audio_integrity
import main
from separation_manager import SeparationManager
from separation_storage import SeparationStorage, SeparationStorageError


class SeparationEndpointTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        root = Path(self.temp_dir.name)
        self.songs_dir = root / "songs"
        self.metadata_dir = self.songs_dir / "metadata"
        self.waveforms_dir = root / "waveforms"
        self.separations_dir = root / "separations"
        self.songs_dir.mkdir()
        self.metadata_dir.mkdir()
        self.song_id = "a" * 32
        self.audio_content = b"ID3-local-test-audio-data"
        self.audio_path = self.songs_dir / f"{self.song_id}.mp3"
        self.audio_path.write_bytes(self.audio_content)
        self._write_metadata(self.song_id, self.audio_path.name, len(self.audio_content))

        for name, value in (
            ("SONGS_DIRECTORY", self.songs_dir),
            ("METADATA_DIRECTORY", self.metadata_dir),
            ("WAVEFORMS_DIRECTORY", self.waveforms_dir),
            ("SEPARATION_DIRECTORY", self.separations_dir / "stems"),
        ):
            patcher = patch.object(main, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.manager = SeparationManager(SeparationStorage(self.separations_dir))
        manager_patcher = patch.object(main, "SEPARATION_MANAGER", self.manager)
        manager_patcher.start()
        self.addCleanup(manager_patcher.stop)

    def _write_metadata(self, song_id: str, filename: str, size: int) -> None:
        (self.metadata_dir / f"{song_id}.json").write_text(
            json.dumps(
                {
                    "id": song_id,
                    "original_filename": "practice.mp3",
                    "stored_filename": filename,
                    "size_bytes": size,
                    "content_type": "audio/mpeg",
                    "uploaded_at": datetime.now(timezone.utc).isoformat(),
                }
            ),
            encoding="utf-8",
        )

    def _post(self, song_id: str | None = None):
        async def send_request():
            transport = httpx.ASGITransport(app=main.app)
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                return await client.post(f"/songs/{song_id or self.song_id}/separation")

        return asyncio.run(send_request())

    def _request(self, method: str, path: str, **kwargs):
        async def send_request():
            transport = httpx.ASGITransport(app=main.app)
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                return await client.request(method, path, **kwargs)
        return asyncio.run(send_request())

    def _ready_separation(self) -> str:
        reservation = self.manager.reserve(self.song_id)
        job_name = reservation["job_name"]
        job_dir = main.SEPARATION_DIRECTORY / self.song_id / job_name
        job_dir.mkdir(parents=True)
        (job_dir / "vocals.mp3").write_bytes(b"audio-data")
        self.manager.transition(
            self.song_id, job_name, "ready", expected_revision=reservation["revision"],
            details={
                "separation_id": "remote-job",
                "stems": {
                    "vocals": {"mp3": f"{self.song_id}/{job_name}/vocals.mp3", "bytes": 10},
                    "instrumental.drums": {"silent": True},
                },
            },
        )
        return job_name

    def test_success_persists_remote_id_and_status(self) -> None:
        create = AsyncMock(return_value={"id": "remote-123", "status": "queued"})
        with patch.object(main.disband, "create_separation", create):
            response = self._post()

        self.assertEqual(response.status_code, 202)
        payload = response.json()
        self.assertEqual(payload["song_id"], self.song_id)
        self.assertEqual(payload["separation_id"], "remote-123")
        self.assertEqual(payload["status"], "queued")
        self.assertTrue(payload["job_name"].startswith("separation-"))
        create.assert_awaited_once_with(self.audio_content, name=payload["job_name"])
        state = self.manager.read_state()
        self.assertEqual(state["active_job"]["status"], "queued")
        self.assertEqual(state["songs"][self.song_id]["separation_id"], "remote-123")
        self.assertEqual(state["songs"][self.song_id]["status"], "queued")

    def test_audio_integrity_hashes_match_stored_file_and_submission_bytes(self) -> None:
        result = main._audio_integrity(self.audio_path, self.audio_content)
        expected = hashlib.sha256(self.audio_content).hexdigest()
        self.assertEqual(result, {
            "stored_sha256": expected,
            "submitted_sha256": expected,
            "matches": True,
        })

    def test_audio_integrity_detects_mismatched_submission_bytes(self) -> None:
        result = main._audio_integrity(self.audio_path, b"different synthetic payload")
        self.assertEqual(result["stored_sha256"], hashlib.sha256(self.audio_content).hexdigest())
        self.assertEqual(result["submitted_sha256"], hashlib.sha256(b"different synthetic payload").hexdigest())
        self.assertFalse(result["matches"])

    def test_submission_read_helper_matches_endpoint_byte_limit_and_content(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "synthetic.mp3"
            path.write_bytes(self.audio_content)
            self.assertEqual(main._read_audio_bytes_for_submission(path), self.audio_content)
            with patch.object(main, "MAX_UPLOAD_SIZE", len(self.audio_content) - 1):
                self.assertEqual(
                    main._read_audio_bytes_for_submission(path),
                    self.audio_content,
                )

    def test_local_diagnostic_hashes_prepared_bytes_without_reserving_or_submitting(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "synthetic.mp3"
            path.write_bytes(self.audio_content)
            with (
                patch.object(diagnose_audio_integrity, "_probe_audio", return_value={"format": {"format_name": "mp3"}}),
                patch.object(main.disband, "create_separation", new=AsyncMock()) as create,
            ):
                report = diagnose_audio_integrity.diagnose(path)

        expected = hashlib.sha256(self.audio_content).hexdigest()
        self.assertEqual(report["stored_sha256"], expected)
        self.assertEqual(report["submitted_sha256"], expected)
        self.assertTrue(report["matches"])
        self.assertEqual(report["file_size_bytes"], len(self.audio_content))
        self.assertEqual(report["prepared_size_bytes"], len(self.audio_content))
        self.assertTrue(report["within_separation_size_limit"])
        self.assertEqual(self.manager.read_state()["revision"], 0)
        create.assert_not_awaited()

    def test_audio_integrity_mismatch_prevents_disband_submission(self) -> None:
        create = AsyncMock(return_value={"id": "remote-123", "status": "queued"})
        # Simulate a file changing after its request bytes were read.
        with (
            patch.object(main, "_audio_integrity", return_value={
                "stored_sha256": "different", "submitted_sha256": "original", "matches": False,
            }),
            patch.object(main.disband, "create_separation", create),
        ):
            response = self._post()

        self.assertEqual(response.status_code, 409)
        create.assert_not_awaited()
        self.assertEqual(self.manager.read_state()["revision"], 0)

    def test_storage_lock_is_not_held_during_disband_call(self) -> None:
        async def inspect_reservation(audio_content: bytes, *, name: str):
            state = self.manager.read_state()
            self.assertEqual(state["active_job"]["job_name"], name)
            self.assertEqual(state["active_job"]["status"], "submitting")
            return {"id": "remote-456", "status": "queued"}

        with patch.object(main.disband, "create_separation", side_effect=inspect_reservation):
            response = self._post()

        self.assertEqual(response.status_code, 202)

    def test_post_preparation_uses_delete_per_song_lock(self) -> None:
        song_lock = main._waveform_lock(self.song_id)
        lock_requested = threading.Event()
        real_lock_factory = main._waveform_lock

        def tracking_lock(song_id: str):
            lock = real_lock_factory(song_id)
            lock_requested.set()
            return lock

        create = AsyncMock(return_value={"id": "remote-789", "status": "queued"})
        song_lock.acquire()
        try:
            with (
                patch.object(main, "_waveform_lock", side_effect=tracking_lock),
                patch.object(main.disband, "create_separation", create),
                ThreadPoolExecutor(max_workers=1) as executor,
            ):
                post_future = executor.submit(self._post)
                self.assertTrue(lock_requested.wait(timeout=5))
                self.assertFalse(post_future.done())
                # DELETE holds this same per-song lock while resolving/removing files.
                song_lock.release()
                response = post_future.result(timeout=10)
        finally:
            if song_lock.locked():
                song_lock.release()

        self.assertEqual(response.status_code, 202)
        create.assert_awaited_once_with(self.audio_content, name=response.json()["job_name"])

    def test_invalid_song_or_audio_does_not_reserve_or_submit(self) -> None:
        create = AsyncMock(return_value={"id": "remote", "status": "queued"})
        with patch.object(main.disband, "create_separation", create):
            invalid_id = self._post("not-a-song-id")
            missing_song = self._post("b" * 32)
            self.audio_path.write_bytes(b"")
            empty_audio = self._post()

        self.assertEqual(invalid_id.status_code, 400)
        self.assertEqual(missing_song.status_code, 404)
        self.assertEqual(empty_audio.status_code, 422)
        create.assert_not_awaited()
        self.assertEqual(self.manager.read_state()["revision"], 0)

    def test_audio_size_limit_is_enforced_before_reservation(self) -> None:
        self.audio_path.write_bytes(b"123456")
        with (
            patch.object(main, "MAX_UPLOAD_SIZE", 5),
            patch.object(main.disband, "create_separation", new=AsyncMock()) as create,
        ):
            response = self._post()

        self.assertEqual(response.status_code, 413)
        create.assert_not_awaited()
        self.assertEqual(self.manager.read_state()["revision"], 0)

    def test_definite_upstream_4xx_rejection_releases_reservation(self) -> None:
        create = AsyncMock(side_effect=disband.DisbandHTTPError(
            422, "unsupported-audio", "8a1f2c3d4e5f6a7b",
        ))
        with patch.object(main.disband, "create_separation", create):
            response = self._post()

        self.assertEqual(response.status_code, 502)
        self.assertNotIn("unsupported-audio", response.text)
        state = self.manager.read_state()
        self.assertIsNone(state["active_job"])
        self.assertEqual(state["songs"][self.song_id]["status"], "rejected")
        self.assertEqual(state["songs"][self.song_id]["disband_error"], {
            "status_code": 422, "problem_type": "unsupported-audio", "request_id": "8a1f2c3d4e5f6a7b",
        })

        status = self._request("GET", f"/songs/{self.song_id}/separation")
        self.assertEqual(status.status_code, 200)
        self.assertEqual(status.json()["disband_error"], {
            "status_code": 422, "problem_type": "unsupported-audio", "request_id": "8a1f2c3d4e5f6a7b",
        })
        self.assertNotIn("Authorization", status.text)
        self.assertNotIn("Bearer", status.text)

    def test_rejection_status_api_omits_unsafe_problem_type(self) -> None:
        create = AsyncMock(side_effect=disband.DisbandHTTPError(422, "Bearer secret with details"))
        with patch.object(main.disband, "create_separation", create):
            self.assertEqual(self._post().status_code, 502)
        status = self._request("GET", f"/songs/{self.song_id}/separation")
        self.assertEqual(status.status_code, 200)
        self.assertEqual(status.json()["disband_error"], {"status_code": 422})
        self.assertNotIn("secret", status.text)

    def test_rejection_does_not_persist_unsafe_request_id_or_unrelated_error_fields(self) -> None:
        create = AsyncMock(side_effect=disband.DisbandHTTPError(
            415, "unsupported-audio", "Bearer secret-value",
        ))
        with patch.object(main.disband, "create_separation", create):
            self.assertEqual(self._post().status_code, 502)
        status = self._request("GET", f"/songs/{self.song_id}/separation")
        self.assertEqual(status.status_code, 200)
        self.assertEqual(status.json()["disband_error"], {
            "status_code": 415,
            "problem_type": "unsupported-audio",
        })
        record = self.manager.read_state()["songs"][self.song_id]
        self.assertEqual(set(record["disband_error"]), {"status_code", "problem_type"})
        self.assertNotIn("Bearer", status.text)

    def test_status_api_supports_legacy_rejection_record_without_diagnostics(self) -> None:
        reservation = self.manager.reserve(self.song_id)
        self.manager.record_rejection(
            self.song_id, reservation["job_name"], expected_revision=reservation["revision"]
        )
        status = self._request("GET", f"/songs/{self.song_id}/separation")
        self.assertEqual(status.status_code, 200)
        self.assertIsNone(status.json()["disband_error"])

    def test_timeout_marks_submission_unknown(self) -> None:
        create = AsyncMock(side_effect=disband.DisbandTimeoutError("secret timeout detail"))
        with patch.object(main.disband, "create_separation", create):
            response = self._post()

        self.assertEqual(response.status_code, 504)
        self.assertNotIn("secret timeout detail", response.text)
        self.assertEqual(self.manager.read_state()["active_job"]["status"], "submission_unknown")

    def test_network_and_server_errors_mark_submission_unknown(self) -> None:
        cases = (
            ("network", disband.DisbandTransportError("private network detail"), 502),
            ("server", disband.DisbandHTTPError(503, "private-server-detail"), 502),
            ("response", disband.DisbandResponseError("private-response-detail"), 502),
        )
        for name, error, expected_status in cases:
            with self.subTest(name=name):
                manager = SeparationManager(SeparationStorage(self.separations_dir / name))
                with (
                    patch.object(main, "SEPARATION_MANAGER", manager),
                    patch.object(main.disband, "create_separation", new=AsyncMock(side_effect=error)),
                ):
                    response = self._post()
                self.assertEqual(response.status_code, expected_status)
                self.assertNotIn("private", response.text)
                self.assertEqual(manager.read_state()["active_job"]["status"], "submission_unknown")
                self.assertNotIn("disband_error", manager.read_state()["songs"][self.song_id])

    def test_malformed_success_response_is_ambiguous(self) -> None:
        create = AsyncMock(return_value={"id": "", "status": "queued"})
        with patch.object(main.disband, "create_separation", create):
            response = self._post()

        self.assertEqual(response.status_code, 502)
        self.assertEqual(self.manager.read_state()["active_job"]["status"], "submission_unknown")

    def test_existing_active_song_is_not_submitted_again(self) -> None:
        reservation = self.manager.reserve(self.song_id)
        create = AsyncMock(return_value={"id": "remote-123", "status": "queued"})
        with patch.object(main.disband, "create_separation", create):
            response = self._post()

        self.assertEqual(response.status_code, 409)
        create.assert_not_awaited()
        self.assertEqual(self.manager.read_state()["active_job"]["job_name"], reservation["job_name"])

    def test_concurrent_posts_for_same_song_submit_only_once(self) -> None:
        call_count = 0

        async def delayed_create(audio_content: bytes, *, name: str):
            nonlocal call_count
            call_count += 1
            await asyncio.sleep(0.15)
            return {"id": "remote-123", "status": "queued"}

        def send_post():
            return self._post()

        with patch.object(main.disband, "create_separation", side_effect=delayed_create):
            with ThreadPoolExecutor(max_workers=2) as executor:
                first = executor.submit(send_post)
                second = executor.submit(send_post)
                responses = [first.result(timeout=10), second.result(timeout=10)]

        self.assertEqual(sorted(response.status_code for response in responses), [202, 409])
        self.assertEqual(call_count, 1)

    def test_successful_remote_response_persistence_failure_is_recoverable(self) -> None:
        create = AsyncMock(return_value={"id": "remote-recoverable", "status": "queued"})
        real_write = self.manager.storage._write_unlocked

        def fail_remote_status_write(state):
            if state["songs"][self.song_id]["status"] != "submitting":
                raise SeparationStorageError("private local persistence detail")
            real_write(state)

        with (
            patch.object(self.manager.storage, "_write_unlocked", side_effect=fail_remote_status_write),
            patch.object(main.disband, "create_separation", create),
        ):
            response = self._post()

        self.assertEqual(response.status_code, 503)
        self.assertNotIn("private local persistence detail", response.text)
        persisted = SeparationManager(SeparationStorage(self.separations_dir)).read_state()
        self.assertEqual(persisted["active_job"]["status"], "submitting")
        self.assertEqual(persisted["active_job"]["job_name"], persisted["songs"][self.song_id]["job_name"])
        self.assertEqual(persisted["songs"][self.song_id]["status"], "submitting")

        duplicate_response = self._post()
        self.assertEqual(duplicate_response.status_code, 409)
        create.assert_awaited_once()

        async def remote_pages(method, path, *, params=None, **kwargs):
            job_name = persisted["active_job"]["job_name"]
            if params is None:
                return {
                    "separations": [{"id": "other-id", "name": "another-job", "status": "processing"}],
                    "next": "page-2",
                }
            self.assertIn(("cursor", "page-2"), params)
            return {
                "separations": [
                    {"id": "remote-recoverable", "name": job_name, "status": "queued"}
                ]
            }

        with patch.object(main.disband, "_request_json", new=AsyncMock(side_effect=remote_pages)) as request:
            reconciliation = asyncio.run(main._reconcile_active_separation())

        self.assertEqual(reconciliation["outcome"], "reconciled")
        self.assertEqual(reconciliation["separation_id"], "remote-recoverable")
        self.assertEqual(reconciliation["status"], "queued")
        self.assertEqual(request.await_count, 2)
        recovered = self.manager.read_state()
        self.assertEqual(recovered["active_job"]["status"], "queued")
        self.assertEqual(recovered["songs"][self.song_id]["separation_id"], "remote-recoverable")

    def test_reconciliation_no_match_keeps_slot_and_never_retries_post(self) -> None:
        create = AsyncMock(return_value={"id": "unused", "status": "queued"})
        reservation = self.manager.reserve(self.song_id)
        with (
            patch.object(main.disband, "create_separation", create),
            patch.object(main.disband, "_request_json", new=AsyncMock(return_value={"separations": []})),
        ):
            result = asyncio.run(main._reconcile_active_separation())

        self.assertEqual(result["outcome"], "not_found")
        state = self.manager.read_state()
        self.assertEqual(state["active_job"]["job_name"], reservation["job_name"])
        self.assertEqual(state["active_job"]["status"], "submission_unknown")
        self.assertEqual(state["songs"][self.song_id]["status"], "submission_unknown")
        create.assert_not_awaited()

    def test_reconciliation_recovers_submission_unknown(self) -> None:
        reservation = self.manager.reserve(self.song_id)
        unknown = self.manager.mark_submission_unknown(
            self.song_id,
            reservation["job_name"],
            expected_revision=reservation["revision"],
        )
        page = {
            "separations": [
                {"id": "remote-after-timeout", "name": reservation["job_name"], "status": "processing"}
            ]
        }
        with patch.object(main.disband, "_request_json", new=AsyncMock(return_value=page)):
            result = asyncio.run(main._reconcile_active_separation())

        self.assertEqual(result["outcome"], "reconciled")
        self.assertEqual(result["revision"], unknown["revision"] + 1)
        state = self.manager.read_state()
        self.assertEqual(state["active_job"]["status"], "processing")
        self.assertEqual(state["songs"][self.song_id]["separation_id"], "remote-after-timeout")

    def test_reconciliation_rejects_malformed_remote_pages_without_state_change(self) -> None:
        reservation = self.manager.reserve(self.song_id)
        malformed_page = {"separations": [{"name": reservation["job_name"], "status": "queued"}]}
        with patch.object(main.disband, "_request_json", new=AsyncMock(return_value=malformed_page)):
            result = asyncio.run(main._reconcile_active_separation())

        self.assertEqual(result["outcome"], "invalid_response")
        state = self.manager.read_state()
        self.assertEqual(state["active_job"]["status"], "submitting")
        self.assertEqual(state["revision"], reservation["revision"])

    def test_reconciliation_duplicate_remote_name_remains_ambiguous_and_active(self) -> None:
        reservation = self.manager.reserve(self.song_id)
        page = {
            "separations": [
                {"id": "remote-1", "name": reservation["job_name"], "status": "queued"},
                {"id": "remote-2", "name": reservation["job_name"], "status": "processing"},
            ]
        }
        with patch.object(main.disband, "_request_json", new=AsyncMock(return_value=page)):
            result = asyncio.run(main._reconcile_active_separation())

        self.assertEqual(result["outcome"], "ambiguous")
        state = self.manager.read_state()
        self.assertEqual(state["active_job"]["status"], "submission_unknown")
        self.assertEqual(state["active_job"]["job_name"], reservation["job_name"])

    def test_reconciliation_api_failure_preserves_reservation(self) -> None:
        reservation = self.manager.reserve(self.song_id)
        with patch.object(
            main.disband,
            "_request_json",
            new=AsyncMock(side_effect=disband.DisbandTransportError("private network detail")),
        ):
            result = asyncio.run(main._reconcile_active_separation())

        self.assertEqual(result["outcome"], "unavailable")
        state = self.manager.read_state()
        self.assertEqual(state["active_job"]["status"], "submitting")
        self.assertEqual(state["active_job"]["job_name"], reservation["job_name"])

    def test_monitor_polls_and_persists_ready_non_silent_stems_atomically(self) -> None:
        reservation = self.manager.reserve(self.song_id)
        self.manager.transition(
            self.song_id, reservation["job_name"], "processing",
            expected_revision=reservation["revision"], details={"separation_id": "remote-ready"},
        )
        ready = {
            "id": "remote-ready", "status": "ready",
            "stems": {
                "vocals": {"mp3": {"url": "https://files.example/v.mp3", "bytes": 4}},
                "instrumental.drums": {"silent": True},
            },
        }
        with (
            patch.object(main.disband, "get_separation_status", new=AsyncMock(return_value=ready)) as status,
            patch.object(main.disband, "download_stem", new=AsyncMock(return_value=b"MP3!")) as download,
        ):
            result = asyncio.run(main._monitor_active_separation())

        self.assertEqual(result, {"outcome": "updated", "status": "ready"})
        status.assert_awaited_once_with("remote-ready", wait_seconds=0)
        download.assert_awaited_once()
        self.assertEqual(download.await_args.args[0], "https://files.example/v.mp3")
        self.assertEqual(download.await_args.kwargs["expected_bytes"], 4)
        self.assertEqual(download.await_args.kwargs["destination"].parent.name, reservation["job_name"])
        record = self.manager.read_state()["songs"][self.song_id]
        self.assertEqual(record["status"], "ready")
        self.assertEqual(record["stems"]["instrumental.drums"], {"silent": True})
        relative = record["stems"]["vocals"]["mp3"]
        self.assertEqual((main.SEPARATION_DIRECTORY / relative).read_bytes(), b"MP3!")

    def test_ready_stem_persistence_reuses_completed_file_on_retry(self) -> None:
        reservation = self.manager.reserve(self.song_id)
        separation = {
            "id": "remote-ready", "status": "ready",
            "stems": {"vocals": {"mp3": {"url": "https://files.example/v.mp3", "bytes": 4}}},
        }
        with patch.object(main.disband, "download_stem", new=AsyncMock(return_value=b"MP3!")) as download:
            first = asyncio.run(main._persist_ready_stems(self.song_id, reservation["job_name"], separation))
            second = asyncio.run(main._persist_ready_stems(self.song_id, reservation["job_name"], separation))
        self.assertEqual(first, second)
        download.assert_awaited_once()

    def test_interrupted_stem_download_leaves_no_partial_final_file(self) -> None:
        reservation = self.manager.reserve(self.song_id)
        separation = {
            "id": "remote-ready", "status": "ready",
            "stems": {"vocals": {"mp3": {"url": "https://files.example/v.mp3", "bytes": 4}}},
        }
        with patch.object(main.disband, "download_stem", new=AsyncMock(side_effect=disband.DisbandTransportError("offline"))):
            with self.assertRaises(disband.DisbandTransportError):
                asyncio.run(main._persist_ready_stems(self.song_id, reservation["job_name"], separation))
        job_dir = main.SEPARATION_DIRECTORY / self.song_id / reservation["job_name"]
        self.assertFalse((job_dir / "vocals.mp3").exists())
        self.assertEqual(list(job_dir.glob(".stem-*.tmp")), [])

    def test_monitor_failed_and_unknown_statuses_are_persisted_safely(self) -> None:
        reservation = self.manager.reserve(self.song_id)
        self.manager.transition(
            self.song_id, reservation["job_name"], "queued",
            expected_revision=reservation["revision"], details={"separation_id": "remote-status"},
        )
        with patch.object(main.disband, "get_separation_status", new=AsyncMock(return_value={
            "id": "remote-status", "status": "provider-paused-v2",
        })):
            result = asyncio.run(main._monitor_active_separation())
        self.assertEqual(result, {"outcome": "updated", "status": "provider-paused-v2"})
        self.assertEqual(self.manager.read_state()["active_job"]["status"], "provider-paused-v2")
        with patch.object(main.disband, "get_separation_status", new=AsyncMock(return_value={
            "id": "remote-status", "status": "failed",
        })):
            result = asyncio.run(main._monitor_active_separation())
        self.assertEqual(result, {"outcome": "updated", "status": "failed"})
        state = self.manager.read_state()
        self.assertIsNone(state["active_job"])
        self.assertEqual(state["songs"][self.song_id]["status"], "failed")

    def test_lifespan_monitor_stops_cleanly_on_shutdown(self) -> None:
        async def run_lifespan():
            with patch.object(main, "_monitor_active_separation", new=AsyncMock(return_value={"outcome": "idle"})):
                async with main.lifespan(main.app):
                    task = main.app.state.separation_monitor
                    await asyncio.sleep(0)
                self.assertTrue(task.done())
                self.assertTrue(task.cancelled())
        asyncio.run(run_lifespan())

    def test_separation_and_stem_metadata_endpoints(self) -> None:
        separation_id = self._ready_separation()
        status = self._request("GET", f"/songs/{self.song_id}/separations/{separation_id}")
        remote_status = self._request("GET", f"/songs/{self.song_id}/separations/remote-job")
        current_status = self._request("GET", f"/songs/{self.song_id}/separation")
        stems = self._request("GET", f"/songs/{self.song_id}/separations/{separation_id}/stems")
        silent = self._request("GET", f"/songs/{self.song_id}/separations/{separation_id}/stems/instrumental.drums")
        self.assertEqual(status.status_code, 200)
        self.assertEqual(status.json()["status"], "ready")
        self.assertEqual(status.json()["disband_id"], "remote-job")
        self.assertEqual(remote_status.status_code, 200)
        self.assertEqual(current_status.json()["job_name"], separation_id)
        self.assertEqual(stems.status_code, 200)
        self.assertEqual([item["name"] for item in stems.json()["stems"]], ["instrumental.drums", "vocals"])
        self.assertEqual(silent.json()["silent"], True)
        self.assertIsNone(silent.json()["bytes"])

    def test_stem_audio_stream_supports_range_and_missing_or_invalid_ids(self) -> None:
        separation_id = self._ready_separation()
        path = f"/songs/{self.song_id}/separations/{separation_id}/stems/vocals/audio"
        response = self._request("GET", path, headers={"Range": "bytes=2-5"})
        self.assertEqual(response.status_code, 206)
        self.assertEqual(response.content, b"dio-")
        self.assertEqual(response.headers["content-range"], "bytes 2-5/10")
        self.assertEqual(self._request("GET", path.replace("vocals/audio", "missing/audio")).status_code, 404)
        self.assertIn(self._request("GET", path.replace(separation_id, "../escape")).status_code, {400, 404})
        self.assertIn(self._request("GET", path.replace("vocals", "%2e%2e%2fsecret")).status_code, {400, 404})
        invalid_song = self._request("GET", path.replace(self.song_id, "invalid"))
        self.assertEqual(invalid_song.status_code, 400)
        missing_file = main.SEPARATION_DIRECTORY / self.song_id / separation_id / "vocals.mp3"
        missing_file.unlink()
        self.assertEqual(self._request("GET", path).status_code, 404)
        listing = self._request("GET", f"/songs/{self.song_id}/separations/{separation_id}/stems")
        self.assertEqual([item["name"] for item in listing.json()["stems"]], ["instrumental.drums"])

    def test_song_delete_removes_separation_records_and_stems(self) -> None:
        separation_id = self._ready_separation()
        stem_dir = main.SEPARATION_DIRECTORY / self.song_id / separation_id
        response = self._request("DELETE", f"/songs/{self.song_id}")
        self.assertEqual(response.status_code, 200)
        self.assertFalse(stem_dir.exists())
        self.assertNotIn(self.song_id, self.manager.read_state()["songs"])

    def test_song_delete_rejects_active_separation(self) -> None:
        self.manager.reserve(self.song_id)
        response = self._request("DELETE", f"/songs/{self.song_id}")
        self.assertEqual(response.status_code, 409)
        self.assertTrue(self.audio_path.exists())

    def test_monitor_stale_revision_does_not_overwrite_concurrent_transition(self) -> None:
        reservation = self.manager.reserve(self.song_id)
        self.manager.transition(
            self.song_id, reservation["job_name"], "queued",
            expected_revision=reservation["revision"], details={"separation_id": "remote-1"},
        )
        original_read = self.manager.read_state
        calls = 0

        def concurrent_read():
            nonlocal calls
            snapshot = original_read()
            calls += 1
            if calls == 1:
                self.manager.transition(
                    self.song_id, reservation["job_name"], "processing",
                    expected_revision=snapshot["revision"], details={"separation_id": "remote-1"},
                )
            return snapshot

        with (
            patch.object(self.manager, "read_state", side_effect=concurrent_read),
            patch.object(main.disband, "get_separation_status", new=AsyncMock(return_value={"id": "remote-1", "status": "failed"})),
        ):
            result = asyncio.run(main._monitor_active_separation())
        self.assertEqual(result["outcome"], "stale")
        self.assertEqual(original_read()["active_job"]["status"], "processing")


if __name__ == "__main__":
    unittest.main()
