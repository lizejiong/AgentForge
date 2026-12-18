"""Exclusive locks on dedicated local files. Closing the descriptor also releases the lock."""

import errno
import os
import time

if os.name == "nt":
    import msvcrt
else:
    import fcntl


def acquire(fd: int, *, blocking: bool = False) -> None:
    if os.name != "nt":
        fcntl.flock(fd, fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB))
        return

    # Lock byte zero even on empty files. LK_LOCK has a fixed retry limit.
    os.lseek(fd, 0, os.SEEK_SET)
    while True:
        try:
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            return
        except OSError as exc:
            if exc.errno not in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
                raise
            if not blocking:
                raise BlockingIOError(errno.EAGAIN, "Lock already held") from exc
            time.sleep(0.05)


def release(fd: int) -> None:
    if os.name == "nt":
        os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
    else:
        fcntl.flock(fd, fcntl.LOCK_UN)
