"""deploy.sh crawls only after the machine it just shipped has warmed up.

The script runs from a scratch copy, so its repo root holds no .venv, and
flyctl, curl, sleep and both Pythons are fakes. Nothing is deployed or fetched.
"""

import os
import shutil
import subprocess
import sys
from pathlib import Path

DEPLOY_SH = Path(__file__).resolve().parents[1] / "deploy" / "deploy.sh"

# Status answers after `flyctl deploy` returns, one per call. The old machine
# keeps answering until Fly finishes the swap.
AFTER_DEPLOY = """\
{"phase": "done", "started_at": 100.5}
{"phase": "done", "started_at": 100.5}
{"phase": "running", "started_at": 200.5}
{"phase": "done", "started_at": 200.5}
"""

FAKES = {
    "flyctl": 'touch "$STATE/deployed"; echo flyctl >> "$STATE/calls"',
    "sleep": "exit 0",
    "python3.11": "exit 0",
    "curl": """
case "$*" in
  *warmup/status*)
    if [ ! -e "$STATE/deployed" ]; then
      echo '{"phase": "done", "started_at": 100.5}'
      exit 0
    fi
    n=$(cat "$STATE/n" 2>/dev/null || echo 1)
    total=$(wc -l < "$STATE/answers")
    [ "$n" -gt "$total" ] && n=$total
    line="$(sed -n "${n}p" "$STATE/answers")"
    echo $((n + 1)) > "$STATE/n"
    echo "status $line" >> "$STATE/calls"
    echo "$line" ;;
esac
""",
    "python3": f"""
if [ "$1 $2" = "-m orchestrator.sync" ]; then echo crawl >> "$STATE/calls"; exit 0; fi
exec {sys.executable} "$@"
""",
}


def _run(tmp_path, *args):
    repo = tmp_path / "repo"
    (repo / "deploy").mkdir(parents=True)
    shutil.copy(DEPLOY_SH, repo / "deploy" / "deploy.sh")
    for package in ("dashboard", "orchestrator", "slack_bot", "social",
                    "core", "memory", "policies", "agents"):
        (repo / package).mkdir()
        (repo / package / "x.py").touch()
    bindir, state = tmp_path / "bin", tmp_path / "state"
    bindir.mkdir()
    state.mkdir()
    (state / "answers").write_text(AFTER_DEPLOY)
    for name, body in FAKES.items():
        fake = bindir / name
        fake.write_text(f"#!/bin/bash\n{body}\n")
        fake.chmod(0o755)
    env = {k: v for k, v in os.environ.items() if k != "MP_SANDBOX"}
    result = subprocess.run(
        ["bash", str(repo / "deploy" / "deploy.sh"), *args],
        env={**env, "PATH": f"{bindir}:/usr/bin:/bin", "STATE": str(state)},
        capture_output=True, text=True, timeout=30,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    return (state / "calls").read_text().splitlines()


def test_the_crawl_waits_for_the_new_machine(tmp_path):
    """2026-12-21: the old machine's "done" started the crawl during the swap,
    and the cold server stopped answering for about a minute."""
    calls = _run(tmp_path, "--skip-tests")
    assert calls[0] == "flyctl"
    before_crawl = calls[: calls.index("crawl")]
    assert 'status {"phase": "done", "started_at": 200.5}' in before_crawl


def test_warm_only_accepts_the_machine_already_running(tmp_path):
    calls = _run(tmp_path, "--warm-only")
    assert "flyctl" not in calls
    assert calls == ["crawl"]
