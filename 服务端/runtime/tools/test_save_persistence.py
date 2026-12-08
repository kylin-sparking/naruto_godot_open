"""The save writer: changes are merged and written in the background, the file on disk is never torn or older than an earlier write,
a failed write is retried and never forgets the change, and nothing a game thread waits for is held while the disk is written."""
import json
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import save_persistence
from save_persistence import SaveFile, SaveService

INTERVAL = 0.05


class Character:
    """A stand-in for a store: a value that changes under a lock, and the snapshot of it."""

    def __init__(self, folder: Path, service: SaveService, name: str = "character.json"):
        self.lock = threading.RLock()
        self.value = 0
        self.snapshots = 0
        self.file = SaveFile(folder / name, self.snapshot, service)

    def snapshot(self) -> dict:
        with self.lock:
            self.snapshots += 1
            return {"value": self.value}

    def change_to(self, value: int) -> None:
        with self.lock:
            self.value = value
        self.file.mark_changed()

    def on_disk(self) -> int | None:
        """The saved value; None while the file does not exist yet."""
        try:
            return json.loads(self.file.path.read_text(encoding="utf-8"))["value"]
        except FileNotFoundError:
            return None


class SaveWriterCase(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.folder = Path(self.temp.name)
        self.service = self.new_service(interval_seconds=INTERVAL)
        self.character = Character(self.folder, self.service)

    def new_service(self, **options) -> SaveService:
        """A writer of its own; it is stopped when the test ends, so no earlier test's thread answers a later test's flush request."""
        service = SaveService(**options)
        self.addCleanup(service.stop)
        return service

    def tearDown(self):
        self.service.flush_all()
        self.temp.cleanup()

    def wait_until(self, condition, seconds: float = 3.0) -> bool:
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            try:
                if condition():
                    return True
            except PermissionError:
                pass                        # Windows: the file is being replaced at this instant
            time.sleep(0.01)
        return False


class MergingTests(SaveWriterCase):
    def test_many_changes_inside_one_interval_become_one_write(self):
        for value in range(1, 200):
            self.character.change_to(value)
        self.assertTrue(self.wait_until(lambda: self.character.file.path.exists() and self.character.on_disk() == 199))
        time.sleep(INTERVAL * 4)
        self.assertEqual(self.character.snapshots, 1)

    def test_a_save_that_nothing_changed_for_is_neither_serialized_nor_written(self):
        self.character.change_to(1)
        self.assertTrue(self.wait_until(lambda: self.character.file.path.exists()))
        written = self.character.file.path.stat().st_mtime_ns
        snapshots = self.character.snapshots
        time.sleep(INTERVAL * 6)
        self.assertEqual((self.character.snapshots, self.character.file.path.stat().st_mtime_ns), (snapshots, written))

    def test_a_change_made_during_a_write_is_written_by_the_next_one(self):
        started, release = threading.Event(), threading.Event()
        real_replace = self.character.file._replace_file

        def slow_replace(text):
            started.set()
            release.wait(5)
            real_replace(text)

        with patch.object(self.character.file, "_replace_file", slow_replace):
            self.character.change_to(1)
            self.assertTrue(started.wait(3))
            self.character.change_to(2)
            release.set()
            self.assertTrue(self.wait_until(lambda: self.character.on_disk() == 2))


class FailureTests(SaveWriterCase):
    def test_a_failed_write_keeps_the_change_pending_and_is_retried(self):
        failures = [OSError("disk full"), OSError("disk full")]
        real_replace = self.character.file._replace_file

        def flaky_replace(text):
            if failures:
                raise failures.pop()
            real_replace(text)

        with patch.object(self.character.file, "_replace_file", flaky_replace), patch.object(save_persistence, "RETRY_DELAYS_SECONDS", (0.05,)):
            self.character.change_to(7)
            self.assertTrue(self.wait_until(lambda: self.character.file.path.exists() and self.character.on_disk() == 7))
        self.assertEqual((failures, self.service.failed_writes), ([], 2))

    def test_a_failed_write_leaves_the_last_good_file_and_no_temp_file(self):
        self.character.change_to(1)
        self.character.file.write_if_changed()
        with patch.object(Path, "replace", side_effect=PermissionError("locked")), patch("save_persistence.time.sleep"), patch.object(save_persistence, "RETRY_DELAYS_SECONDS", (30.0,)):
            self.character.change_to(2)
            with self.assertRaises(PermissionError):
                self.character.file.write_if_changed()
        self.assertEqual((self.character.on_disk(), [p.name for p in self.folder.iterdir()]), (1, ["character.json"]))

    def test_write_now_reports_the_failure_to_the_caller(self):
        with patch.object(self.character.file, "_replace_file", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                self.character.file.write_now()


class DurabilityTests(SaveWriterCase):
    def test_write_now_has_the_file_current_when_it_returns(self):
        self.character.value = 5
        self.character.file.write_now()
        self.assertEqual(self.character.on_disk(), 5)

    def test_flush_all_writes_everything_pending_at_once(self):
        other = Character(self.folder, self.service, "other.json")
        with patch.object(self.service, "interval_seconds", 60):
            self.character.change_to(3)
            other.change_to(4)
            self.service.flush_all()
        self.assertEqual((self.character.on_disk(), other.on_disk()), (3, 4))

    def test_the_stop_script_s_flush_request_writes_what_is_pending(self):
        request = self.folder / "flush.request"
        service = self.new_service(interval_seconds=60, flush_request_file=request)
        character = Character(self.folder, service, "waiting.json")
        character.change_to(9)
        request.write_text("flush")
        self.assertTrue(self.wait_until(lambda: not request.exists() and character.file.path.exists()))
        self.assertEqual(character.on_disk(), 9)

    def test_the_flush_request_file_can_be_set_in_the_environment_after_the_service_exists(self):
        self.service.stop()                            # the case's own writer reads the same environment variable and would take the request
        time.sleep(0.2)
        request = self.folder / "env-flush.request"
        service = self.new_service(interval_seconds=60)
        character = Character(self.folder, service, "env.json")
        character.change_to(11)
        with patch.dict("os.environ", {save_persistence.FLUSH_REQUEST_ENV: str(request)}), patch.object(save_persistence.SAVE_SERVICE, "_request_file", return_value=None):
            request.write_text("flush")                # the process-wide writer reads the same variable and must not take the request
            self.assertTrue(self.wait_until(lambda: not request.exists() and character.file.path.exists()))
        self.assertEqual(character.on_disk(), 11)

    def test_flush_path_writes_just_that_file(self):
        other = Character(self.folder, self.service, "other.json")
        with patch.object(self.service, "interval_seconds", 60):
            self.character.change_to(3)
            other.change_to(4)
            self.service.flush_path(self.character.file.path)
        self.assertEqual((self.character.file.path.exists(), other.file.path.exists()), (True, False))

    def test_a_deleted_character_is_not_written_back(self):
        with patch.object(self.service, "interval_seconds", 60):
            self.character.change_to(3)
            self.service.discard_path(self.character.file.path)
            self.service.flush_all()
        self.assertFalse(self.character.file.path.exists())


class ResilienceTests(SaveWriterCase):
    def test_a_snapshot_that_fails_does_not_kill_the_writer_and_is_retried(self):
        failures = [RuntimeError("dictionary changed size during iteration")]
        real_snapshot = self.character.file._take_snapshot

        def flaky_snapshot():
            if failures:
                raise failures.pop()
            return real_snapshot()

        self.character.file._take_snapshot = flaky_snapshot
        with patch.object(save_persistence, "RETRY_DELAYS_SECONDS", (0.05,)):
            self.character.change_to(4)
            self.assertTrue(self.wait_until(lambda: self.character.on_disk() == 4))
            self.character.change_to(5)                     # the same thread goes on serving the file
            self.assertTrue(self.wait_until(lambda: self.character.on_disk() == 5))

    def test_the_time_a_change_has_been_missing_from_the_disk_is_reported_until_it_is_written(self):
        with patch.object(self.character.file, "_replace_file", side_effect=OSError("disk full")), patch.object(save_persistence, "RETRY_DELAYS_SECONDS", (0.05,)):
            self.character.change_to(1)
            time.sleep(0.3)
            lost_while_failing = self.service.oldest_unsaved_seconds()
        self.assertTrue(self.wait_until(lambda: self.character.on_disk() == 1))
        self.assertTrue(self.wait_until(lambda: self.service.oldest_unsaved_seconds() == 0.0))
        self.assertGreater(lost_while_failing, 0.25)

    def test_flushing_everything_goes_on_after_a_file_that_cannot_be_written(self):
        other = Character(self.folder, self.service, "other.json")
        with patch.object(self.service, "interval_seconds", 60):
            self.character.change_to(3)
            other.change_to(4)
            with patch.object(self.character.file, "_replace_file", side_effect=OSError("locked")):
                with self.assertRaises(OSError):
                    self.service.flush_all()
        self.assertEqual(other.on_disk(), 4)


class OrderingTests(SaveWriterCase):
    def test_what_is_on_disk_never_goes_back_to_an_older_value(self):
        seen, stop = [], threading.Event()

        def reader():
            while not stop.is_set():
                try:
                    value = self.character.on_disk()
                except (OSError, ValueError):
                    continue
                if value is not None:
                    seen.append(value)
                stop.wait(0.001)                # a reader that never lets go of the file stops a Windows replace; real readers do not

        def writer(start: int):
            for value in range(start, start + 200):
                with self.character.lock:
                    self.character.value = max(self.character.value, value)
                self.character.file.write_now()

        readers = threading.Thread(target=reader, daemon=True)
        readers.start()
        writers = [threading.Thread(target=writer, args=(base,)) for base in (0, 100, 200)]
        try:
            for thread in writers:
                thread.start()
            for thread in writers:
                thread.join(30)
        finally:
            stop.set()
            readers.join(5)
        self.assertEqual((seen == sorted(seen), self.character.on_disk()), (True, 399))

    def test_a_file_is_never_read_half_written(self):
        self.character.file.write_now()
        torn, stop = [], threading.Event()

        def reader():
            while not stop.is_set():
                try:
                    self.character.on_disk()
                except PermissionError:
                    pass                    # Windows: the file is being replaced at this instant
                except ValueError as error:
                    torn.append(error)
                stop.wait(0.001)

        thread = threading.Thread(target=reader, daemon=True)
        thread.start()
        try:
            for value in range(100):
                self.character.value = value
                self.character.file.write_now()
        finally:
            stop.set()
            thread.join(5)
        self.assertEqual(torn, [])


class LockTests(SaveWriterCase):
    def test_the_game_can_use_its_lock_while_the_disk_is_being_written(self):
        in_write, release = threading.Event(), threading.Event()
        real_replace = self.character.file._replace_file

        def blocked_replace(text):
            in_write.set()
            release.wait(5)
            real_replace(text)

        with patch.object(self.character.file, "_replace_file", blocked_replace):
            self.character.change_to(1)
            self.assertTrue(in_write.wait(3))
            acquired = self.character.lock.acquire(timeout=0.5)
            if acquired:
                self.character.lock.release()
            release.set()
        self.assertTrue(acquired)

    def test_marking_a_change_costs_microseconds_and_never_touches_the_disk(self):
        started = time.perf_counter()
        for value in range(20_000):
            self.character.file.mark_changed()
        per_call_us = (time.perf_counter() - started) / 20_000 * 1e6
        self.assertLess(per_call_us, 50)


class ProcessExitTests(unittest.TestCase):
    """A real second process: leaving normally writes what is pending; being killed leaves the last complete file."""

    CHILD = """
import os, sys
sys.path.insert(0, os.getcwd())
from pathlib import Path
import save_persistence

path, how = Path(sys.argv[1]), sys.argv[2]
state = {"value": 1}
save = save_persistence.SaveFile(path, lambda: dict(state))
save.write_now()
state["value"] = 2
save.mark_changed()
if how == "kill":
    os._exit(1)
"""

    def run_child(self, how: str) -> int:
        import subprocess
        import sys
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "character.json"
            tools = str(Path(__file__).resolve().parent)
            subprocess.run([sys.executable, "-c", self.CHILD, str(path), how], cwd=tools, env={**__import__("os").environ, "PICTO_SAVE_INTERVAL_SECONDS": "60"}, check=False, timeout=60)
            return json.loads(path.read_text(encoding="utf-8"))["value"]

    def test_leaving_normally_writes_the_change_that_was_still_waiting(self):
        self.assertEqual(self.run_child("exit"), 2)

    def test_a_killed_process_leaves_the_last_complete_file_not_a_broken_one(self):
        self.assertEqual(self.run_child("kill"), 1)


class HousekeepingTests(SaveWriterCase):
    def test_temp_files_a_killed_process_left_are_removed_once_they_are_old(self):
        with tempfile.TemporaryDirectory() as folder:
            old = Path(folder) / ".1001.json.1.2.abcd.tmp"
            fresh = Path(folder) / ".1002.json.1.2.abcd.tmp"
            for leftover in (old, fresh):
                leftover.write_text("{}")
            long_ago = time.time() - 3_600
            import os
            os.utime(old, (long_ago, long_ago))
            Character(Path(folder), self.new_service(interval_seconds=INTERVAL))
            self.assertEqual((old.exists(), fresh.exists()), (False, True))


if __name__ == "__main__":
    unittest.main()
