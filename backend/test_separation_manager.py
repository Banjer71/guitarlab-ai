"""Tests for separation state transitions and global reservations."""

from __future__ import annotations

import multiprocessing
import tempfile
import unittest
from pathlib import Path

from separation_manager import (
    DuplicateReservation,
    InvalidSeparationState,
    InvalidSeparationTransition,
    ReservationConflict,
    SeparationManager,
    StaleSeparationUpdate,
    is_terminal_status,
)
from separation_storage import SeparationStorage


def _reserve_in_process(directory: str, song_id: str, result_queue) -> None:
    manager = SeparationManager(SeparationStorage(directory))
    try:
        reservation = manager.reserve(song_id)
    except ReservationConflict:
        result_queue.put((song_id, "blocked"))
    else:
        result_queue.put((song_id, reservation["job_name"]))


class SeparationManagerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.directory = Path(self.temp_dir.name) / "separations"
        self.storage = SeparationStorage(self.directory)
        self.manager = SeparationManager(self.storage)

    def test_successful_reservation(self) -> None:
        reservation = self.manager.reserve("song-a")
        state = self.manager.read_state()
        self.assertTrue(reservation["job_name"])
        self.assertEqual(reservation["status"], "submitting")
        self.assertEqual(state["active_job"]["song_id"], "song-a")
        self.assertEqual(state["active_job"]["job_name"], reservation["job_name"])
        self.assertEqual(state["songs"]["song-a"]["job_name"], reservation["job_name"])
        self.assertEqual(state["revision"], 1)

    def test_reservation_blocked_when_another_song_owns_slot(self) -> None:
        self.manager.reserve("song-a")
        with self.assertRaises(ReservationConflict):
            self.manager.reserve("song-b")
        self.assertEqual(self.manager.read_state()["active_job"]["song_id"], "song-a")

    def test_duplicate_request_for_same_song(self) -> None:
        self.manager.reserve("song-a")
        with self.assertRaises(DuplicateReservation):
            self.manager.reserve("song-a")

    def test_successful_transition_through_remote_states(self) -> None:
        reservation = self.manager.reserve("song-a")
        revision = reservation["revision"]
        for status in ("uploading", "queued", "processing"):
            result = self.manager.transition(
                "song-a", reservation["job_name"], status, expected_revision=revision
            )
            revision = result["revision"]
            state = self.manager.read_state()
            self.assertEqual(state["active_job"]["status"], status)
            self.assertEqual(state["songs"]["song-a"]["status"], status)
        self.assertEqual(revision, 4)

    def test_unknown_remote_status_remains_active(self) -> None:
        reservation = self.manager.reserve("song-a")
        self.manager.transition(
            "song-a", reservation["job_name"], "future_state_v2",
            expected_revision=reservation["revision"],
        )
        state = self.manager.read_state()
        self.assertEqual(state["active_job"]["status"], "future_state_v2")
        self.assertEqual(state["songs"]["song-a"]["status"], "future_state_v2")

    def test_ready_and_failed_release_slot(self) -> None:
        for song_id, terminal in (("song-ready", "ready"), ("song-failed", "failed")):
            reservation = self.manager.reserve(song_id)
            self.manager.transition(
                song_id, reservation["job_name"], terminal,
                expected_revision=reservation["revision"],
            )
            state = self.manager.read_state()
            self.assertIsNone(state["active_job"])
            self.assertEqual(state["songs"][song_id]["status"], terminal)

    def test_definite_rejection_releases_slot(self) -> None:
        reservation = self.manager.reserve("song-a")
        self.manager.record_rejection(
            "song-a", reservation["job_name"], expected_revision=reservation["revision"]
        )
        state = self.manager.read_state()
        self.assertIsNone(state["active_job"])
        self.assertEqual(state["songs"]["song-a"]["status"], "rejected")
        self.assertFalse(is_terminal_status("rejected"))

    def test_only_ready_and_failed_are_terminal_remote_states(self) -> None:
        self.assertTrue(is_terminal_status("ready"))
        self.assertTrue(is_terminal_status("failed"))
        for status in ("uploading", "queued", "processing", "future_state", "rejected"):
            with self.subTest(status=status):
                self.assertFalse(is_terminal_status(status))

    def test_rejected_cannot_be_used_as_remote_status(self) -> None:
        reservation = self.manager.reserve("song-a")
        with self.assertRaises(InvalidSeparationTransition):
            self.manager.transition(
                "song-a", reservation["job_name"], "rejected",
                expected_revision=reservation["revision"],
            )

    def test_submitting_survives_reload_and_requires_reconciliation(self) -> None:
        reservation = self.manager.reserve("song-a", job_name="stable-job")
        restarted_manager = SeparationManager(SeparationStorage(self.directory))
        self.assertEqual(restarted_manager.read_state()["active_job"]["job_name"], "stable-job")
        self.assertEqual(
            restarted_manager.reservations_requiring_reconciliation(),
            [{"song_id": "song-a", "job_name": "stable-job", "status": "submitting", "revision": reservation["revision"]}],
        )

    def test_submission_unknown_remains_active_and_requires_reconciliation(self) -> None:
        reservation = self.manager.reserve("song-a")
        result = self.manager.mark_submission_unknown(
            "song-a", reservation["job_name"], expected_revision=reservation["revision"]
        )
        state = self.manager.read_state()
        self.assertEqual(state["active_job"]["status"], "submission_unknown")
        self.assertEqual(state["songs"]["song-a"]["status"], "submission_unknown")
        self.assertEqual(result["revision"], reservation["revision"] + 1)
        self.assertEqual(self.manager.reservations_requiring_reconciliation()[0]["status"], "submission_unknown")
        with self.assertRaises(InvalidSeparationTransition):
            self.manager.transition(
                "song-a", reservation["job_name"], "submission_unknown",
                expected_revision=result["revision"],
            )

    def test_invalid_or_inconsistent_state_is_rejected(self) -> None:
        self.storage.update_state(
            lambda state: (
                state.__setitem__("active_job", {"song_id": "song-a", "job_name": "job-a", "status": "queued"}),
                state["songs"].__setitem__("song-a", {"job_name": "other-job", "status": "queued"}),
            )
        )
        with self.assertRaises(InvalidSeparationState):
            self.manager.read_state()
        with self.assertRaises(InvalidSeparationState):
            self.manager.reserve("song-b")

    def test_non_terminal_song_without_active_job_is_rejected(self) -> None:
        self.storage.update_state(
            song_updates={"song-a": {"job_name": "job-a", "status": "queued"}}
        )
        with self.assertRaises(InvalidSeparationState):
            self.manager.read_state()

    def test_terminal_records_may_remain_without_active_reservation(self) -> None:
        self.storage.update_state(
            song_updates={
                "song-ready": {"job_name": "job-ready", "status": "ready"},
                "song-failed": {"job_name": "job-failed", "status": "failed"},
                "song-rejected": {"job_name": "job-rejected", "status": "rejected"},
            }
        )
        state = self.manager.read_state()
        self.assertIsNone(state["active_job"])

    def test_stale_job_or_revision_cannot_overwrite_newer_state(self) -> None:
        old = self.manager.reserve("song-a")
        queued = self.manager.transition(
            "song-a", old["job_name"], "queued", expected_revision=old["revision"]
        )
        with self.assertRaises(StaleSeparationUpdate):
            self.manager.transition(
                "song-a", old["job_name"], "failed", expected_revision=old["revision"]
            )
        ready = self.manager.transition(
            "song-a", old["job_name"], "ready", expected_revision=queued["revision"]
        )
        newer = self.manager.reserve("song-a")
        with self.assertRaises(StaleSeparationUpdate):
            self.manager.transition(
                "song-a", old["job_name"], "failed", expected_revision=ready["revision"]
            )
        self.assertEqual(self.manager.read_state()["active_job"]["job_name"], newer["job_name"])

    def test_remote_transitions_require_expected_revision(self) -> None:
        reservation = self.manager.reserve("song-a")
        with self.assertRaises(TypeError):
            self.manager.transition("song-a", reservation["job_name"], "queued")
        with self.assertRaises(TypeError):
            self.manager.mark_submission_unknown("song-a", reservation["job_name"])
        with self.assertRaises(TypeError):
            self.manager.record_rejection("song-a", reservation["job_name"])

    def test_local_submission_outcomes_are_invalid_after_remote_processing_starts(self) -> None:
        reservation = self.manager.reserve("song-a")
        processing = self.manager.transition(
            "song-a", reservation["job_name"], "processing",
            expected_revision=reservation["revision"],
        )
        with self.assertRaises(InvalidSeparationTransition):
            self.manager.mark_submission_unknown(
                "song-a", reservation["job_name"], expected_revision=processing["revision"]
            )
        with self.assertRaises(InvalidSeparationTransition):
            self.manager.record_rejection(
                "song-a", reservation["job_name"], expected_revision=processing["revision"]
            )
        state = self.manager.read_state()
        self.assertEqual(state["revision"], processing["revision"])
        self.assertEqual(state["active_job"]["status"], "processing")

    def test_concurrent_reservations_cannot_both_succeed(self) -> None:
        context = multiprocessing.get_context("spawn")
        result_queue = context.Queue()
        processes = [
            context.Process(target=_reserve_in_process, args=(str(self.directory), song_id, result_queue))
            for song_id in ("song-a", "song-b")
        ]
        for process in processes:
            process.start()
        results = [result_queue.get(timeout=20) for _ in processes]
        for process in processes:
            process.join(20)
            self.assertFalse(process.is_alive())
            self.assertEqual(process.exitcode, 0)
        self.assertEqual(sum(value != "blocked" for _, value in results), 1)
        self.assertEqual(sum(value == "blocked" for _, value in results), 1)
        state = self.manager.read_state()
        self.assertIn(state["active_job"]["song_id"], {"song-a", "song-b"})


if __name__ == "__main__":
    unittest.main()
