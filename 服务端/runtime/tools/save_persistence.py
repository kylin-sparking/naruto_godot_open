"""Character saves: the game changes its state in memory and says so; one background thread writes the files.

The in-memory state is the truth while the server runs. A change calls `SaveFile.mark_changed()` (a counter and a timestamp, no IO); the
writer thread picks the file up once its merge interval has passed, takes one consistent snapshot, serializes and writes it
(temp file, fsync, atomic replace) and never holds a game lock while doing so. A write that fails leaves the file marked changed and is
retried; a version counter makes sure what is on disk is never older than what an earlier write put there.

Saves that must be on disk when the call returns (trades between characters, GM edits, logout) use `SaveFile.write_now()`.
`flush_all()` runs at exit and when the stop script drops the flush-request file, so a restart loses nothing.
"""
from __future__ import annotations

import atexit
import json
import os
import secrets
import threading
import time
from pathlib import Path
from typing import Any, Callable

SAVE_INTERVAL_SECONDS = float(os.environ.get("PICTO_SAVE_INTERVAL_SECONDS", "2"))
RETRY_DELAYS_SECONDS = (1.0, 2.0, 5.0)         # after the n-th failed write in a row; the last one repeats
REPLACE_ATTEMPTS = 5                           # Windows refuses a replace while a scanner or reader has the file open
STALE_TEMP_SECONDS = 60.0
POLL_SECONDS = 1.0                             # how often an idle writer looks for the stop script's flush request
FLUSH_REQUEST_ENV = "PICTO_FLUSH_REQUEST_FILE"


def replace_with_retries(temporary: Path, target: Path) -> None:
    """Atomic replace; on Windows it is refused for a moment while a scanner or reader has the target open, so it is tried a few times."""
    for attempt in range(REPLACE_ATTEMPTS):
        try:
            temporary.replace(target)
            return
        except PermissionError:
            if attempt == REPLACE_ATTEMPTS - 1:
                raise
            time.sleep(0.02 * (attempt + 1))


def _path_key(path: Path) -> str:
    return os.path.normcase(str(path.resolve()))


class SaveFile:
    """One save file: what changed, when it is due, and the atomic write itself."""

    def __init__(self, path: Path, take_snapshot: Callable[[], dict[str, Any]], service: "SaveService | None" = None, *, persistent: bool = True):
        self.path = path
        self._take_snapshot = take_snapshot
        self._service = service or SAVE_SERVICE
        self._guard = threading.Lock()              # the counters below; held for a few instructions only
        self._changed_version = 0
        self._written_version = 0
        self._due_at = 0.0                          # monotonic time of the next write; 0 when nothing is pending
        self._unsaved_since = 0.0                   # since when the file on disk is behind the state in memory; 0 when it is not
        self._failures_in_a_row = 0
        self.persistent = persistent                # False for a character that exists in memory only
        self._write_lock = self._service.write_lock_for(path)
        if persistent:
            self._service.remove_stale_temp_files(path.parent)
            self._service.ensure_started()

    # ---- what the game calls

    def mark_changed(self) -> None:
        """The state changed; it is written within the merge interval. Cheap enough for every hit and every pickup."""
        if not self.persistent:
            return
        with self._guard:
            self._changed_version += 1
            if self._due_at:
                return
            self._due_at = time.monotonic() + self._service.interval_seconds
            self._unsaved_since = time.monotonic()
        self._service.schedule(self)

    def abandon(self) -> None:
        """The file is being deleted: pending changes are dropped (after a write in progress ends) so nothing writes it back."""
        with self._write_lock:
            with self._guard:
                self._written_version = self._changed_version
                self._due_at = 0.0
                self._unsaved_since = 0.0

    def write_now(self) -> None:
        """Write the latest state before returning (raises OSError when it cannot)."""
        self.mark_changed()
        self.write_if_changed()

    # ---- what the writer thread and the flushes call

    @property
    def due_at(self) -> float:
        return self._due_at

    def unsaved_seconds(self, now: float) -> float:
        """How long the newest change has been missing from the disk: the data that a crash right now would lose."""
        return now - self._unsaved_since if self._unsaved_since else 0.0

    def write_if_changed(self) -> None:
        """One write of the newest state if anything changed since the last one; on failure the change stays pending and is retried."""
        if not self.persistent:
            return
        with self._write_lock:
            with self._guard:
                version = self._changed_version
                if version == self._written_version:
                    self._due_at = 0.0
                    return
            try:
                payload = self._take_snapshot()
                self._replace_file(json.dumps(payload, ensure_ascii=False, separators=(",", ":")))
            except Exception:                       # a full disk, but also a snapshot that met a state another thread was changing: the change stays pending
                self._schedule_retry()
                raise
            self._finish(version)

    def _finish(self, written_version: int) -> None:
        with self._guard:
            self._written_version = max(self._written_version, written_version)
            self._failures_in_a_row = 0
            more_changes = self._changed_version != self._written_version
            self._due_at = time.monotonic() + self._service.interval_seconds if more_changes else 0.0
            self._unsaved_since = self._unsaved_since if more_changes else 0.0

    def _schedule_retry(self) -> None:
        with self._guard:
            delay = RETRY_DELAYS_SECONDS[min(self._failures_in_a_row, len(RETRY_DELAYS_SECONDS) - 1)]
            self._failures_in_a_row += 1
            self._due_at = time.monotonic() + delay

    def _replace_file(self, text: str) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.path.with_name(f".{self.path.name}.{os.getpid()}.{threading.get_ident()}.{secrets.token_hex(4)}.tmp")
        try:
            with temporary.open("w", encoding="utf-8") as handle:
                handle.write(text)
                handle.flush()
                os.fsync(handle.fileno())
            replace_with_retries(temporary, self.path)
        finally:
            temporary.unlink(missing_ok=True)


class SaveService:
    """The one writer thread for every character file, and the flushes at exit."""

    def __init__(self, interval_seconds: float = SAVE_INTERVAL_SECONDS, flush_request_file: Path | None = None):
        self.interval_seconds = interval_seconds
        self.flush_request_file = flush_request_file
        self._wake = threading.Condition()
        self._pending: set[SaveFile] = set()
        self._thread: threading.Thread | None = None
        self._write_locks: dict[str, threading.Lock] = {}
        self._swept_folders: set[str] = set()
        self._guard = threading.Lock()
        self._stopped = False
        self.failed_writes = 0

    # ---- registry

    def write_lock_for(self, path: Path) -> threading.Lock:
        """One lock per file, shared by every SaveFile of it: two writers of one file never interleave."""
        with self._guard:
            return self._write_locks.setdefault(_path_key(path), threading.Lock())

    def remove_stale_temp_files(self, folder: Path) -> None:
        """Temp files a killed process left behind; looked for once per folder."""
        with self._guard:
            if _path_key(folder) in self._swept_folders:
                return
            self._swept_folders.add(_path_key(folder))
        limit = time.time() - STALE_TEMP_SECONDS
        for leftover in folder.glob(".*.json.*.tmp"):
            try:
                if leftover.stat().st_mtime < limit:
                    leftover.unlink()
            except OSError:
                pass

    def schedule(self, save_file: SaveFile) -> None:
        with self._wake:
            self._pending.add(save_file)
            self._wake.notify()

    def ensure_started(self) -> None:
        with self._guard:
            if self._thread is not None and self._thread.is_alive():
                return
            self._thread = threading.Thread(target=self._run, name="save-writer", daemon=True)
            self._thread.start()

    # ---- flushes

    def flush_path(self, path: Path) -> None:
        """Write what is pending for this file (a reader is about to load it from disk)."""
        key = _path_key(path)
        self._flush([file for file in self._snapshot_of_pending() if _path_key(file.path) == key])

    def discard_path(self, path: Path) -> None:
        """Forget what is pending for a file that is about to be deleted."""
        key = _path_key(path)
        for save_file in [file for file in self._snapshot_of_pending() if _path_key(file.path) == key]:
            save_file.abandon()
            self._forget_if_clean(save_file)

    def flush_all(self) -> None:
        self._flush(self._snapshot_of_pending())

    def oldest_unsaved_seconds(self) -> float:
        """The longest any character has been missing from the disk right now (0 when the disk is up to date)."""
        now = time.monotonic()
        return max((save_file.unsaved_seconds(now) for save_file in self._snapshot_of_pending()), default=0.0)

    def _snapshot_of_pending(self) -> list[SaveFile]:
        with self._wake:
            return list(self._pending)

    def _flush(self, files: list[SaveFile]) -> None:
        first_failure: Exception | None = None
        for save_file in files:                     # one file that cannot be written must not keep the others from being written
            try:
                save_file.write_if_changed()
            except Exception as error:
                first_failure = first_failure or error
            self._forget_if_clean(save_file)
        if first_failure is not None:
            raise first_failure

    # ---- the writer thread

    def stop(self) -> None:
        """End the writer thread (what is pending is not written; flush first when it matters)."""
        with self._wake:
            self._stopped = True
            self._wake.notify_all()

    def _run(self) -> None:
        while not self._stopped:
            save_file = self._wait_for_due_file()
            if save_file is not None:
                self._write_in_background(save_file)
            self._serve_flush_request()

    def _wait_for_due_file(self) -> SaveFile | None:
        with self._wake:
            now = time.monotonic()
            if not self._pending:
                self._wake.wait(POLL_SECONDS)
                return None
            earliest = min(self._pending, key=lambda file: file.due_at or now)
            if earliest.due_at and earliest.due_at > now:
                self._wake.wait(min(POLL_SECONDS, earliest.due_at - now))
                return None
            return earliest

    def _write_in_background(self, save_file: SaveFile) -> None:
        try:
            save_file.write_if_changed()
        except Exception as error:                  # whatever went wrong, this thread must stay alive: the change is pending and retried
            self.failed_writes += 1
            print(f"[save] writing {save_file.path.name} failed, will retry: {error!r}", flush=True)
        self._forget_if_clean(save_file)

    def _forget_if_clean(self, save_file: SaveFile) -> None:
        with self._wake:
            if not save_file.due_at:
                self._pending.discard(save_file)

    def _request_file(self) -> Path | None:
        """The stop script's request file; the environment is read here because the server sets it after this module is imported."""
        if self.flush_request_file is not None:
            return self.flush_request_file
        configured = os.environ.get(FLUSH_REQUEST_ENV)
        return Path(configured) if configured else None

    def _serve_flush_request(self) -> None:
        request = self._request_file()
        if request is None or not request.exists():
            return
        try:
            self.flush_all()
        except Exception as error:
            print(f"[save] flush on request failed: {error!r}", flush=True)
        request.unlink(missing_ok=True)


SAVE_SERVICE = SaveService()


def _flush_at_exit() -> None:
    try:
        SAVE_SERVICE.flush_all()
    except Exception as error:
        print(f"[save] final flush failed: {error}", flush=True)


atexit.register(_flush_at_exit)
