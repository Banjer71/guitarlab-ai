"""FastAPI tests for submitting stored songs to the mocked Disband client."""

from __future__ import annotations

import asyncio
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
        create = AsyncMock(side_effect=disband.DisbandHTTPError(422, "private-upstream-detail"))
        with patch.object(main.disband, "create_separation", create):
            response = self._post()

        self.assertEqual(response.status_code, 502)
        self.assertNotIn("private-upstream-detail", response.text)
        state = self.manager.read_state()
        self.assertIsNone(state["active_job"])
        self.assertEqual(state["songs"][self.song_id]["status"], "rejected")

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


if __name__ == "__main__":
    unittest.main()
