"""State transitions and global job reservations for song separations.

The manager contains no HTTP or framework code. Reservations and their song
records are changed together through :class:`SeparationStorage` transactions.
"""

from __future__ import annotations

import uuid
from typing import Any

try:
    from .separation_storage import SeparationStorage
except ImportError:  # Support running backend tests directly from backend/.
    from separation_storage import SeparationStorage


LOCAL_SUBMITTING = "submitting"
LOCAL_SUBMISSION_UNKNOWN = "submission_unknown"
LOCAL_REJECTED = "rejected"
TERMINAL_STATUSES = frozenset({"ready", "failed"})
RELEASED_STATUSES = TERMINAL_STATUSES | {LOCAL_REJECTED}
RECONCILIATION_STATUSES = frozenset({LOCAL_SUBMITTING, LOCAL_SUBMISSION_UNKNOWN})


class SeparationManagerError(RuntimeError):
    """Base error for separation state management."""


class ReservationConflict(SeparationManagerError):
    """The global slot is reserved by another song or job."""


class DuplicateReservation(ReservationConflict):
    """The song already has an active reservation."""


class InvalidSeparationState(SeparationManagerError):
    """Persisted manager state is invalid or internally inconsistent."""


class StaleSeparationUpdate(SeparationManagerError):
    """An update refers to a superseded job or storage revision."""


class InvalidSeparationTransition(SeparationManagerError):
    """A requested transition is not valid."""


def is_terminal_status(status: object) -> bool:
    """Return whether local tracking has definitive terminal status."""
    return isinstance(status, str) and status in TERMINAL_STATUSES


def is_remote_status(status: object) -> bool:
    """Validate a remote status while allowing future remote status values."""
    return (
        isinstance(status, str)
        and bool(status.strip())
        and status not in {LOCAL_SUBMITTING, LOCAL_SUBMISSION_UNKNOWN, LOCAL_REJECTED}
    )


class SeparationManager:
    """Manage one globally active Disband job and per-song history."""

    def __init__(self, storage: SeparationStorage | None = None) -> None:
        self.storage = storage or SeparationStorage()

    @staticmethod
    def _validate_state(state: dict[str, Any]) -> None:
        active = state.get("active_job")
        songs = state.get("songs")
        if not isinstance(songs, dict):
            raise InvalidSeparationState("Separation song records must be an object.")
        for song_id, record in songs.items():
            if (
                not isinstance(song_id, str)
                or not song_id
                or not isinstance(record, dict)
                or not isinstance(record.get("job_name"), str)
                or not record["job_name"]
                or not isinstance(record.get("status"), str)
                or not record["status"]
            ):
                raise InvalidSeparationState("A separation song record is invalid.")
            status = record["status"]
            if status == LOCAL_SUBMISSION_UNKNOWN or status == LOCAL_SUBMITTING:
                continue
            if not is_remote_status(status) and status != LOCAL_REJECTED:
                raise InvalidSeparationState("A separation song status is invalid.")

        if active is not None:
            if (
                not isinstance(active, dict)
                or not isinstance(active.get("song_id"), str)
                or not active["song_id"]
                or not isinstance(active.get("job_name"), str)
                or not active["job_name"]
                or not isinstance(active.get("status"), str)
                or not active["status"]
            ):
                raise InvalidSeparationState("The active separation job is invalid.")
            active_status = active["status"]
            if active_status in RELEASED_STATUSES or not (
                is_remote_status(active_status)
                or active_status in {LOCAL_SUBMITTING, LOCAL_SUBMISSION_UNKNOWN}
            ):
                raise InvalidSeparationState("The active separation job has a terminal or invalid status.")
            record = songs.get(active["song_id"])
            if (
                not isinstance(record, dict)
                or record.get("job_name") != active["job_name"]
                or record.get("status") != active_status
            ):
                raise InvalidSeparationState("Active job and song record do not refer to the same job.")

        # Every live local or remote status must own the one active slot.
        for song_id, record in songs.items():
            if record.get("status") not in RELEASED_STATUSES:
                if (
                    active is None
                    or song_id != active["song_id"]
                    or record.get("job_name") != active["job_name"]
                ):
                    raise InvalidSeparationState("An active song record has no matching reservation.")

    def read_state(self) -> dict[str, Any]:
        state = self.storage.read()
        self._validate_state(state)
        return state

    def reserve(self, song_id: str, *, job_name: str | None = None) -> dict[str, Any]:
        """Reserve the global slot with a unique name and ``submitting`` status."""
        if not isinstance(song_id, str) or not song_id.strip():
            raise ValueError("song_id must be a non-empty string.")
        proposed_name = job_name if job_name is not None else f"separation-{uuid.uuid4().hex}"
        if not isinstance(proposed_name, str) or not proposed_name.strip():
            raise ValueError("job_name must be a non-empty string.")
        reservation: dict[str, Any] = {}

        def mutate(state: dict[str, Any]) -> None:
            self._validate_state(state)
            current = state["active_job"]
            if current is not None:
                if current["song_id"] == song_id:
                    raise DuplicateReservation("This song already has an active separation.")
                raise ReservationConflict("The global separation slot is already reserved.")
            existing = state["songs"].get(song_id)
            if isinstance(existing, dict) and existing.get("status") not in RELEASED_STATUSES:
                raise DuplicateReservation("This song already has an active separation.")
            if any(record.get("job_name") == proposed_name for record in state["songs"].values()):
                raise ReservationConflict("The job name has already been used.")
            record = {"job_name": proposed_name, "status": LOCAL_SUBMITTING}
            state["active_job"] = {
                "song_id": song_id,
                "job_name": proposed_name,
                "status": LOCAL_SUBMITTING,
            }
            state["songs"][song_id] = record
            reservation.update(state["active_job"])

        saved = self.storage.update_state(mutate)
        self._validate_state(saved)
        reservation["revision"] = saved["revision"]
        return reservation

    def transition(
        self,
        song_id: str,
        job_name: str,
        status: str,
        *,
        expected_revision: int,
        details: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Record a remote status; ``ready`` and ``failed`` release the slot."""
        if not is_remote_status(status):
            raise InvalidSeparationTransition("Remote status must be a non-empty non-local value.")
        return self._apply_transition(
            song_id, job_name, status, expected_revision=expected_revision, details=details
        )

    def mark_submission_unknown(
        self, song_id: str, job_name: str, *, expected_revision: int
    ) -> dict[str, Any]:
        """Keep an ambiguous submission reserved until reconciliation resolves it."""
        return self._apply_transition(
            song_id,
            job_name,
            LOCAL_SUBMISSION_UNKNOWN,
            expected_revision=expected_revision,
        )

    def record_rejection(
        self,
        song_id: str,
        job_name: str,
        *,
        expected_revision: int,
        details: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Record a definite local rejection and release the slot."""
        return self._apply_transition(
            song_id, job_name, LOCAL_REJECTED,
            expected_revision=expected_revision, details=details,
        )

    def _apply_transition(
        self,
        song_id: str,
        job_name: str,
        status: str,
        *,
        expected_revision: int,
        details: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        if not isinstance(song_id, str) or not song_id or not isinstance(job_name, str) or not job_name:
            raise ValueError("song_id and job_name must be non-empty strings.")
        if type(expected_revision) is not int or expected_revision < 0:
            raise ValueError("expected_revision must be a non-negative integer.")
        if details is not None and not isinstance(details, dict):
            raise ValueError("details must be an object.")
        result: dict[str, Any] = {}

        def mutate(state: dict[str, Any]) -> None:
            self._validate_state(state)
            if expected_revision is not None and state["revision"] != expected_revision:
                raise StaleSeparationUpdate("Separation state revision has changed.")
            active = state["active_job"]
            if (
                active is None
                or active["song_id"] != song_id
                or active["job_name"] != job_name
            ):
                raise StaleSeparationUpdate("The separation job is no longer active.")
            if status in {LOCAL_SUBMISSION_UNKNOWN, LOCAL_REJECTED} and active["status"] != LOCAL_SUBMITTING:
                raise InvalidSeparationTransition(
                    "Local submission outcomes can only be recorded while submitting."
                )
            record = dict(state["songs"][song_id])
            record["status"] = status
            if details is not None:
                record.update(details)
                # Caller data cannot change manager-owned identity or status.
                record["job_name"] = job_name
                record["status"] = status
            state["songs"][song_id] = record
            if status in RELEASED_STATUSES:
                state["active_job"] = None
            else:
                state["active_job"] = {"song_id": song_id, "job_name": job_name, "status": status}
            result.update({"song_id": song_id, "job_name": job_name, "status": status})

        saved = self.storage.update_state(mutate)
        self._validate_state(saved)
        result["revision"] = saved["revision"]
        return result

    def reservations_requiring_reconciliation(self) -> list[dict[str, Any]]:
        """Return persisted in-flight local submissions that need reconciliation."""
        state = self.read_state()
        active = state["active_job"]
        if active is None or active["status"] not in RECONCILIATION_STATUSES:
            return []
        return [dict(active, revision=state["revision"])]

    def remove_song_record(self, song_id: str) -> dict[str, Any] | None:
        """Remove terminal history for a song, refusing to discard an active job."""
        removed: dict[str, Any] = {}

        def mutate(state: dict[str, Any]) -> None:
            self._validate_state(state)
            active = state["active_job"]
            if active is not None and active["song_id"] == song_id:
                raise ReservationConflict("Cannot delete a song with an active separation.")
            record = state["songs"].pop(song_id, None)
            if record is not None:
                removed.update(record)

        self.storage.update_state(mutate)
        return removed or None
