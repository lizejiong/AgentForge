import multiprocessing
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from agentforge.kernel import file_lock
from agentforge.kernel.lock import get_process_start_time, is_pid_matching
from agentforge.kernel.store import EventLog


def _hold(path, ready):
    with path.open("a+b") as handle:
        file_lock.acquire(handle.fileno())
        ready.set()
        time.sleep(30)


def _append(path):
    log = EventLog(path, "r")
    for _ in range(20):
        log.append("progress")


class PlatformLocks(unittest.TestCase):
    def test_contention_and_abrupt_exit(self):
        ctx = multiprocessing.get_context("spawn")
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "中文 lock"
            ready = ctx.Event()
            proc = ctx.Process(target=_hold, args=(path, ready))
            proc.start()
            try:
                self.assertTrue(ready.wait(15))
                with path.open("a+b") as handle:
                    with self.assertRaises(BlockingIOError):
                        file_lock.acquire(handle.fileno())
            finally:
                proc.terminate()
                proc.join(10)
            with path.open("a+b") as handle:
                file_lock.acquire(handle.fileno())
                file_lock.release(handle.fileno())

    def test_writer_sequence(self):
        ctx = multiprocessing.get_context("spawn")
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "事件 log.jsonl"
            writers = [ctx.Process(target=_append, args=(path,)) for _ in range(3)]
            for proc in writers:
                proc.start()
            try:
                for proc in writers:
                    proc.join(20)
                    self.assertEqual(proc.exitcode, 0)
            finally:
                for proc in writers:
                    if proc.is_alive():
                        proc.terminate()
                        proc.join()
            events = EventLog(path, "r").read_since()
            self.assertEqual([e.seq for e in events], list(range(1, 61)))

    @unittest.skipUnless(Path("/proc/self/stat").exists(), "Linux process identity")
    def test_container_restart(self):
        pid = os.getpid()
        with patch.dict(os.environ, AGENTFORGE_RUNTIME_ID="first"):
            token = get_process_start_time(pid)
            self.assertTrue(is_pid_matching(pid, token))
        with patch.dict(os.environ, AGENTFORGE_RUNTIME_ID="second"):
            self.assertFalse(is_pid_matching(pid, token))
