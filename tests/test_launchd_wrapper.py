"""Tests for run-launchd.sh scheduling guardrails."""

import subprocess
from pathlib import Path


PROJECT_ROOT = Path(__file__).resolve().parent.parent


def test_launchd_skip_requires_delivery_and_sync_markers():
    """The wrapper must retry delivered-but-not-synced days."""
    source = (PROJECT_ROOT / "run-launchd.sh").read_text()

    assert 'SYNC_MARKER="${MARKER_DIR}/mindpattern-synced-${TODAY}"' in source
    assert 'if [ -f "$MARKER" ] && [ -f "$SYNC_MARKER" ]; then' in source
    assert 'Delivery marker exists but sync marker is missing' in source


def test_launchd_defaults_to_skip_social():
    """Scheduled runs should not block on social approval gates by default."""
    source = (PROJECT_ROOT / "run-launchd.sh").read_text()

    assert 'MP_LAUNCHD_SKIP_SOCIAL:-1' in source
    assert 'RUN_ARGS+=(--skip-social)' in source
    assert 'run.py "${RUN_ARGS[@]}" "$@"' in source


def test_launchd_enables_site_story_writer_by_default():
    """Nightly site stories get the live writer unless explicitly disabled."""
    source = (PROJECT_ROOT / "run-launchd.sh").read_text()

    assert 'MP_SITE_STORY_WRITER="${MP_SITE_STORY_WRITER:-claude}"' in source


def test_launchd_turns_on_the_company_site_post_unless_told_otherwise():
    """Scheduled runs post to the company site. MP_COMPANY_SITE=off in the environment wins."""
    source = (PROJECT_ROOT / "run-launchd.sh").read_text()
    line = next(line for line in source.splitlines() if line.startswith("export MP_COMPANY_SITE="))

    def exported(env):
        script = f'{line}; printf %s "$MP_COMPANY_SITE"'
        return subprocess.run(
            ["/bin/bash", "-c", script], env=env, capture_output=True, text=True, check=True
        ).stdout

    assert exported({}) == "on"
    assert exported({"MP_COMPANY_SITE": "off"}) == "off"
    assert source.index(line) < source.index('run.py "${RUN_ARGS[@]}" "$@"')
