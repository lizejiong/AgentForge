"""Wait for Job Object assignment before starting the real Windows command."""

import os
import subprocess
import sys


def main() -> int:
    # Read exactly one byte, leaving subsequent stdin (e.g. an Agent prompt) untouched.
    import msvcrt

    msvcrt.setmode(0, os.O_BINARY)
    if os.read(0, 1) != b"1":
        return 1
    return subprocess.call(sys.argv[1:], stdin=sys.stdin, stdout=sys.stdout, stderr=sys.stderr)


if __name__ == "__main__":
    raise SystemExit(main())
