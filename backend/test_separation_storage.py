"""Tests for the process-safe separation state store."""

from __future__ import annotations

import json
import multiprocessing
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import separation_storage as storage_module
from separation_storage import (
    SeparationStateCorruptError,
    SeparationStorage,
    SeparationStorageError,
    UnsupportedSchemaError,
)


def _concurrent_writer(directory: str, worker: int, updates: int) -> None:
    store = SeparationStorage(directory)
    for index in range(updates):
        store.update_state(song_updates={f"{worker}-{index}": {"status": "queued"}})


class SeparationStorageTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.directory = Path(self.temp_dir.name) / "separations"
        self.store = SeparationStorage(self.directory)

    def test_initial_empty_state(self) -> None:
        self.assertEqual(
            self.store.read(),
            {"schema_version": 1, "revision": 0, "active_job": None, "songs": {}},
        )
        self.assertFalse(self.store.state_path.exists())

    def test_json_persistence_and_reload(self) -> None:
        saved = self.store.update_state(
            active_job={"id": "job-1"},
            song_updates={"song-a": {"separation_id": "job-1", "status": "queued"}},
        )
        self.assertEqual(saved["revision"], 1)
        self.assertEqual(json.loads(self.store.state_path.read_text()), saved)
        self.assertEqual(SeparationStorage(self.directory).read(), saved)

    def test_active_job_and_song_record_update_in_one_transaction(self) -> None:
        saved = self.store.update_state(
            lambda state: (
                state.__setitem__("active_job", {"id": "job-2"}),
                state["songs"].__setitem__("song-b", {"status": "processing"}),
            )
        )
        self.assertEqual(saved["active_job"], {"id": "job-2"})
        self.assertEqual(saved["songs"]["song-b"], {"status": "processing"})

    def test_concurrent_process_updates_are_not_lost(self) -> None:
        context = multiprocessing.get_context("spawn")
        workers = 4
        updates_per_worker = 12
        processes = [
            context.Process(
                target=_concurrent_writer,
                args=(str(self.directory), worker, updates_per_worker),
            )
            for worker in range(workers)
        ]
        for process in processes:
            process.start()
        for process in processes:
            process.join(20)
            self.assertFalse(process.is_alive(), "writer process did not finish")
            self.assertEqual(process.exitcode, 0)
        state = self.store.read()
        self.assertEqual(state["revision"], workers * updates_per_worker)
        self.assertEqual(len(state["songs"]), workers * updates_per_worker)

    def test_corrupted_json_fails_closed(self) -> None:
        self.directory.mkdir(parents=True)
        self.store.state_path.write_text('{"active_job":', encoding="utf-8")
        with self.assertRaises(SeparationStateCorruptError):
            self.store.read()
        with self.assertRaises(SeparationStateCorruptError):
            self.store.update_state(active_job=None)

    def test_unsupported_schema_fails_closed(self) -> None:
        self.directory.mkdir(parents=True)
        self.store.state_path.write_text(
            json.dumps({"schema_version": 99, "revision": 0, "active_job": None, "songs": {}}),
            encoding="utf-8",
        )
        with self.assertRaises(UnsupportedSchemaError):
            self.store.read()

    def test_atomic_write_failure_preserves_previous_valid_state(self) -> None:
        prior = self.store.update_state(active_job={"id": "prior"})
        with patch.object(storage_module.os, "replace", side_effect=OSError("injected")):
            with self.assertRaises(SeparationStorageError):
                self.store.update_state(active_job={"id": "new"})
        self.assertEqual(self.store.read(), prior)
        self.assertTrue(self.store.lock_path.exists())

    def test_lock_is_acquired_and_released(self) -> None:
        real_flock = storage_module.fcntl.flock
        calls: list[int] = []

        def tracking_flock(fd: int, operation: int) -> None:
            calls.append(operation)
            real_flock(fd, operation)

        with patch.object(storage_module.fcntl, "flock", side_effect=tracking_flock):
            self.store.read()
        self.assertEqual(calls, [storage_module.fcntl.LOCK_EX, storage_module.fcntl.LOCK_UN])
        lock_inode = self.store.lock_path.stat().st_ino
        self.store.update_state(active_job={"id": "a"})
        self.assertEqual(self.store.lock_path.stat().st_ino, lock_inode)

    def test_lock_handle_closes_when_acquisition_fails(self) -> None:
        opened_handles = []
        real_open = Path.open

        def tracking_open(path: Path, *args, **kwargs):
            handle = real_open(path, *args, **kwargs)
            if path == self.store.lock_path:
                opened_handles.append(handle)
            return handle

        with (
            patch.object(Path, "open", tracking_open),
            patch.object(storage_module.fcntl, "flock", side_effect=OSError("lock failed")),
        ):
            with self.assertRaises(OSError):
                self.store.read()

        self.assertEqual(len(opened_handles), 1)
        self.assertTrue(opened_handles[0].closed)


if __name__ == "__main__":
    unittest.main()
