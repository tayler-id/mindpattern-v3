"""start.sh keeps the dashboard up when the Slack bot dies.

The script runs for real, with a fake `python3` on PATH that records each
launch. Nothing here touches the network or Slack.
"""

import os
import signal
import subprocess
import time
from pathlib import Path

import pytest

START_SH = Path(__file__).resolve().parents[1] / "start.sh"

FAKE_PYTHON = """#!/bin/bash
echo "$2 $$" >> "$FAKE_LOG"
case "$2" in
  uvicorn)   exec sleep "${FAKE_UVICORN_SECONDS:-60}" ;;
  slack_bot) exec sleep "${FAKE_BOT_SECONDS:-60}" ;;
esac
"""


@pytest.fixture
def start(tmp_path):
    bindir = tmp_path / "bin"
    bindir.mkdir()
    fake = bindir / "python3"
    fake.write_text(FAKE_PYTHON)
    fake.chmod(0o755)
    log = tmp_path / "launches"
    log.touch()
    procs = []

    def _start(**env):
        proc = subprocess.Popen(
            ["bash", str(START_SH)],
            env={
                **os.environ,
                "PATH": f"{bindir}:{os.environ['PATH']}",
                "FAKE_LOG": str(log),
                "MP_BOT_RESTART_SECONDS": "0.2",
                **env,
            },
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        procs.append(proc)
        return proc

    def _pids(name):
        return [int(line.split()[1]) for line in log.read_text().splitlines()
                if line.startswith(f"{name} ")]

    yield _start, _pids
    for proc in procs:
        if proc.poll() is None:
            proc.kill()
            proc.wait()
    for name in ("uvicorn", "slack_bot"):
        for pid in _pids(name):
            if _alive(pid):
                os.kill(pid, signal.SIGKILL)


def _alive(pid):
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False


def _until(check, seconds=8):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if check():
            return True
        time.sleep(0.05)
    return False


def test_a_dead_bot_restarts_alone(start):
    run, pids = start
    proc = run(FAKE_BOT_SECONDS="0.1")
    assert _until(lambda: len(pids("slack_bot")) >= 3), "the bot was not restarted"
    assert proc.poll() is None, "the bot's death took the whole machine down"
    assert len(pids("uvicorn")) == 1
    assert _alive(pids("uvicorn")[0])


def test_a_dead_dashboard_exits_nonzero(start):
    """Fly restarts the machine only when the container itself fails."""
    run, pids = start
    proc = run(FAKE_UVICORN_SECONDS="0.3")
    assert proc.wait(timeout=8) == 1


def test_sigterm_stops_both(start):
    run, pids = start
    proc = run()
    assert _until(lambda: pids("uvicorn") and pids("slack_bot"))
    proc.send_signal(signal.SIGTERM)
    assert proc.wait(timeout=8) == 0
    assert _until(lambda: not _alive(pids("uvicorn")[0]) and not _alive(pids("slack_bot")[0]))
