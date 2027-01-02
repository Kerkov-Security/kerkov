"""Only an observed, stationary OpenSCAP lock wait permits a retry."""

import hashlib
import signal
import subprocess
import sys
from unittest.mock import MagicMock, patch

import pytest

from kerkov.config.ansible.playbooks import openscap_watch as watch

if sys.platform != "linux":
    pytest.skip("Linux target required", allow_module_level=True)


def _create_mock_evaluation(tmp_path):
    stream = tmp_path / "datastream.xml"
    stream.write_bytes(b"pinned")
    return ["oscap", "xccdf", "eval", str(stream)], hashlib.sha256(
        b"pinned"
    ).hexdigest()


def test_all_threads_and_progress_counters_must_be_observable(tmp_path):
    proc = tmp_path / "123"
    task = proc / "task"
    for tid in ("123", "124"):
        (task / tid).mkdir(parents=True)
        (task / tid / "wchan").write_text("futex_wait_queue")
    (proc / "stat").write_text("123 (name with ) bracket) S " + "0 " * 10 + "12 34 56")
    (proc / "io").write_bytes(b"wchar: 20")
    with patch.object(watch, "Path", return_value=tmp_path):
        assert watch._blocked(123) == ({"123", "124"}, [b"12", b"34"], b"wchar: 20")
        (task / "124/wchan").write_text("0")
        assert watch._blocked(123) is None
        (task / "124/wchan").unlink()
        assert watch._blocked(123) is None


@pytest.mark.parametrize(
    "progress,exit_code,expected",
    [
        ([1, 1, 1], -signal.SIGKILL, 124),
        ([1, 1, 1], 0, 0),
        ([1, 1, 1], 2, 2),
        ([1, 1, 1], 124, 1),
        ([1, 2, 2], 2, 2),
        ([1, None, 1], 0, 0),
        ([None, None, None], 124, 1),
    ],
)
def test_only_reaped_stalls_return_the_retry_status(
    tmp_path, progress, exit_code, expected
):
    argv, digest = _create_mock_evaluation(tmp_path)
    scanner = MagicMock()
    scanner.wait.side_effect = [subprocess.TimeoutExpired(argv, 5)] * 3 + [exit_code]
    with (
        patch.object(watch.subprocess, "Popen") as start,
        patch.object(watch, "_blocked", side_effect=progress),
        patch.object(watch, "time") as clock,
    ):
        start.return_value.__enter__.return_value = scanner
        clock.monotonic.side_effect = [0, 10, 45, 70]
        assert watch._evaluate(argv, digest) == expected
    assert scanner.kill.call_count == int(progress == [1, 1, 1])
    start.assert_called_once_with(argv, stdin=subprocess.DEVNULL)


@pytest.mark.parametrize("stale", [False, True])
def test_modified_input_or_partial_reports_never_reach_the_scanner(tmp_path, stale):
    argv, digest = _create_mock_evaluation(tmp_path)
    if stale:
        (tmp_path / "results.xml").touch()
    else:
        (tmp_path / "datastream.xml").write_bytes(b"changed")
    with patch.object(watch.subprocess, "Popen") as start, pytest.raises(ValueError):
        watch._evaluate(argv, digest)
    start.assert_not_called()
