"""Run on the target with Python's isolated mode for OpenSCAP 1.3 scans."""

import hashlib
import signal
import subprocess
import sys
import time
from pathlib import Path

_STALLED = 124
_IDLE_SECONDS = 60
_POLL_SECONDS = 5


def _blocked(pid: int) -> tuple[set[str], list[bytes], bytes] | None:
    """Return a progress marker only while all scanner threads wait on locks."""
    proc = Path("/proc") / str(pid)
    try:
        threads = list((proc / "task").iterdir())
        if not threads or not all(
            (t / "wchan").read_bytes().startswith(b"futex") for t in threads
        ):
            return None
        # Fields 14 and 15 count user and system time. The process name
        # (field 2) can include spaces and parentheses.
        usage = (proc / "stat").read_bytes().rsplit(b")", 1)[-1].split()[11:13]
        if len(usage) != 2:
            return None
        return {t.name for t in threads}, usage, (proc / "io").read_bytes()
    except OSError:
        # A thread raced us, or the kernel hides wait channels. Leave the
        # existing Ansible deadline in charge when we cannot establish a stall.
        return None


def _evaluate(command: list[str], digest: str) -> int:
    stream = Path(command[-1])
    if (
        set(stream.parent.iterdir()) != {stream}
        or hashlib.sha256(stream.read_bytes()).hexdigest() != digest
    ):
        raise ValueError(
            "Expected a clean assessment directory and the pinned datastream"
        )
    previous = None
    since = time.monotonic()
    with subprocess.Popen(command, stdin=subprocess.DEVNULL) as scanner:
        while True:
            try:
                code = scanner.wait(timeout=_POLL_SECONDS)
                break
            except subprocess.TimeoutExpired:
                current = _blocked(scanner.pid)
                if current is None or current != previous:
                    since = time.monotonic()
                    previous = current
                elif time.monotonic() - since >= _IDLE_SECONDS:
                    scanner.kill()
                    code = scanner.wait()
                    if code != -signal.SIGKILL:
                        # The evaluation may have finished before the signal.
                        break
                    print(
                        "OpenSCAP stopped responding during evaluation.",
                        file=sys.stderr,
                    )
                    return _STALLED
    # Reserve 124 for a stall observed here, never a scanner error.
    return code if code in (0, 2) else 1


if __name__ == "__main__":
    sys.exit(_evaluate(sys.argv[2:], sys.argv[1]))
