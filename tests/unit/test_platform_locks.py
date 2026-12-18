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

    @unittest.skipUnless(Path("/proc/self/stat").exists(), "Linux process identity")
    def test_container_domain_file_is_used_by_new_console(self):
        pid = os.getpid()
        with tempfile.TemporaryDirectory() as tmp:
            runtime = Path(tmp) / "runtime-id"
            runtime.write_text("container-1\n", encoding="ascii")
            with patch.dict(os.environ, AGENTFORGE_RUNTIME_ID_FILE=str(runtime)):
                token = get_process_start_time(pid)
                self.assertIsNotNone(token)
                self.assertTrue(is_pid_matching(pid, token))
                runtime.write_text("container-2\n", encoding="ascii")
                self.assertFalse(is_pid_matching(pid, token))


class WindowsProcessTree(unittest.TestCase):
    @unittest.skipUnless(os.name == "nt", "Windows Job Object")
    def test_tree_termination_and_argv(self):
        import asyncio
        import json
        import sys

        import win32api
        import win32event

        from agentforge.kernel import process

        async def exercise(path):
            argv = ["中文 和空格", '"引号"', "a&b", "%PATH%", "^caret"]
            launched = await process.spawn(
                sys.executable,
                "-c",
                (
                    "import json, subprocess, sys, time; "
                    "p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(120)']); "
                    "print(json.dumps([p.pid, sys.argv[1:]]), flush=True); time.sleep(120)"
                ),
                *argv,
                cwd=path,
                stdout=asyncio.subprocess.PIPE,
            )
            try:
                pid, actual = json.loads(await asyncio.wait_for(launched.stdout.readline(), 20))
                self.assertEqual(actual, argv)
                self.assertIsNotNone(get_process_start_time(pid))
                handle = win32api.OpenProcess(0x00100000, False, pid)  # SYNCHRONIZE
                try:
                    process.release(launched.pid)
                    await asyncio.wait_for(launched.wait(), 20)
                    exited = await asyncio.to_thread(win32event.WaitForSingleObject, handle, 20000)
                    self.assertEqual(exited, win32event.WAIT_OBJECT_0)
                finally:
                    handle.Close()
            finally:
                process.release(launched.pid)
                await launched.wait()

        with tempfile.TemporaryDirectory(prefix="af 中文 ") as tmp:
            asyncio.run(exercise(Path(tmp)))


class WindowsFilesystem(unittest.TestCase):
    @unittest.skipUnless(os.name == "nt", "NTFS Junction")
    def test_managed_tree_deletion_preserves_junction_target(self):
        import subprocess

        from agentforge.kernel.filesystem import remove_tree

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            target = root / "target"
            target.mkdir()
            preserved = target / "preserve.txt"
            preserved.write_text("keep", encoding="utf-8")
            managed = root / "managed"
            managed.mkdir()
            link = managed / "link"
            subprocess.run(
                ["cmd.exe", "/d", "/c", "mklink", "/J", str(link), str(target)],
                capture_output=True, check=True,
            )
            self.assertTrue(link.is_junction())
            remove_tree(managed)
            self.assertEqual(preserved.read_text(encoding="utf-8"), "keep")
            self.assertFalse(managed.exists())
