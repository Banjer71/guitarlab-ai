"""Persistent, process-safe storage for Disband separation tracking.

This module intentionally has no FastAPI or Disband dependencies. State changes
are serialized through a stable lock file and committed with an atomic replace.
"""

from __future__ import annotations

import copy
import fcntl
import json
import os
import tempfile
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any


SCHEMA_VERSION = 1
PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_DIRECTORY = PROJECT_ROOT / "storage" / "separations"
_UNSET = object()


class SeparationStorageError(RuntimeError):
    """Base error for separation state storage failures."""


class SeparationStateCorruptError(SeparationStorageError):
    """Raised when persisted state is unreadable or structurally invalid."""


class UnsupportedSchemaError(SeparationStateCorruptError):
    """Raised when persisted state uses an unsupported schema version."""


def _empty_state() -> dict[str, Any]:
    return {
        "schema_version": SCHEMA_VERSION,
        "revision": 0,
        "active_job": None,
        "songs": {},
    }


def _validate_state(state: object) -> dict[str, Any]:
    if not isinstance(state, dict):
        raise SeparationStateCorruptError("Separation state must be a JSON object.")
    version = state.get("schema_version")
    if type(version) is not int or version != SCHEMA_VERSION:
        raise UnsupportedSchemaError(f"Unsupported separation state schema: {version!r}.")
    revision = state.get("revision")
    active_job = state.get("active_job")
    songs = state.get("songs")
    if (
        type(revision) is not int
        or revision < 0
        or (active_job is not None and not isinstance(active_job, dict))
        or not isinstance(songs, dict)
        or any(not isinstance(song_id, str) or not isinstance(record, dict)
               for song_id, record in songs.items())
    ):
        raise SeparationStateCorruptError("Separation state has an invalid structure.")
    # Reject unknown top-level fields: this prevents silently discarding state
    # written by a future or incompatible implementation.
    if set(state) != {"schema_version", "revision", "active_job", "songs"}:
        raise SeparationStateCorruptError("Separation state has unknown fields.")
    return state


class SeparationStorage:
    """Read and transactionally update one JSON separation state file."""

    def __init__(self, directory: str | os.PathLike[str] = DEFAULT_DIRECTORY) -> None:
        self.directory = Path(directory)
        self.state_path = self.directory / "state.json"
        self.lock_path = self.directory / "state.lock"

    def _locked(self):
        self.directory.mkdir(parents=True, exist_ok=True)
        lock_file = self.lock_path.open("a+b")
        try:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
        except BaseException:
            lock_file.close()
            raise
        return lock_file

    @staticmethod
    def _unlock(lock_file) -> None:
        try:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)
        finally:
            lock_file.close()

    def _read_unlocked(self) -> dict[str, Any]:
        try:
            with self.state_path.open("r", encoding="utf-8") as state_file:
                state = json.load(state_file)
        except FileNotFoundError:
            return _empty_state()
        except (OSError, UnicodeError, json.JSONDecodeError) as error:
            raise SeparationStateCorruptError("Could not read separation state.") from error
        return _validate_state(state)

    def read(self) -> dict[str, Any]:
        """Return a detached snapshot, creating no state file if absent."""
        lock_file = self._locked()
        try:
            return copy.deepcopy(self._read_unlocked())
        finally:
            self._unlock(lock_file)

    def _write_unlocked(self, state: dict[str, Any]) -> None:
        state = _validate_state(state)
        temporary_path: str | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w", encoding="utf-8", dir=self.directory,
                prefix=".state-", suffix=".tmp", delete=False,
            ) as temporary_file:
                temporary_path = temporary_file.name
                json.dump(state, temporary_file, ensure_ascii=False, sort_keys=True)
                temporary_file.write("\n")
                temporary_file.flush()
                os.fsync(temporary_file.fileno())
            os.replace(temporary_path, self.state_path)
            temporary_path = None
            directory_fd = os.open(self.directory, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
            try:
                os.fsync(directory_fd)
            finally:
                os.close(directory_fd)
        except (OSError, TypeError, ValueError) as error:
            raise SeparationStorageError("Could not commit separation state.") from error
        finally:
            if temporary_path is not None:
                try:
                    os.unlink(temporary_path)
                except FileNotFoundError:
                    pass

    def update_state(
        self,
        updater: Callable[[dict[str, Any]], Any] | None = None,
        *,
        active_job: Any = _UNSET,
        song_updates: Mapping[str, dict[str, Any] | None] | None = None,
    ) -> dict[str, Any]:
        """Apply changes under one lock and return the committed snapshot.

        ``updater`` can make related changes atomically. Alternatively, set
        ``active_job`` and/or pass song records (``None`` removes a song).
        The callback receives a mutable state copy and must not retain it.
        """
        if updater is not None and (active_job is not _UNSET or song_updates is not None):
            raise ValueError("Use either updater or field updates, not both.")
        lock_file = self._locked()
        try:
            current = self._read_unlocked()
            updated = copy.deepcopy(current)
            if updater is not None:
                updater(updated)
            else:
                if active_job is not _UNSET:
                    if active_job is not None and not isinstance(active_job, dict):
                        raise ValueError("active_job must be an object or None.")
                    updated["active_job"] = copy.deepcopy(active_job)
                for song_id, record in (song_updates or {}).items():
                    if not isinstance(song_id, str) or not song_id:
                        raise ValueError("song IDs must be non-empty strings.")
                    if record is None:
                        updated["songs"].pop(song_id, None)
                    elif isinstance(record, dict):
                        updated["songs"][song_id] = copy.deepcopy(record)
                    else:
                        raise ValueError("song records must be objects or None.")
            updated["revision"] = current["revision"] + 1
            _validate_state(updated)
            self._write_unlocked(updated)
            return copy.deepcopy(updated)
        finally:
            self._unlock(lock_file)


_DEFAULT_STORAGE = SeparationStorage()


def read_state() -> dict[str, Any]:
    """Read the default application's separation state."""
    return _DEFAULT_STORAGE.read()


def update_state(
    updater: Callable[[dict[str, Any]], Any] | None = None,
    *,
    active_job: Any = _UNSET,
    song_updates: Mapping[str, dict[str, Any] | None] | None = None,
) -> dict[str, Any]:
    """Update the default application's separation state atomically."""
    return _DEFAULT_STORAGE.update_state(
        updater, active_job=active_job, song_updates=song_updates
    )
