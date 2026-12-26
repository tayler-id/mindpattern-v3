"""Post each new MindPattern issue to the company site, intrepidrhino.com.

The morning run calls post_issue() once the Fly sync and the restart have both
succeeded. The step works in a clone of the site's repository that nothing else
uses. It runs the site's own refresh command, commits the pages that command
rewrote, opens a pull request into `develop`, waits for the required checks,
squash-merges, and waits for the preview to serve the newest issue.

Retry by hand:
    MP_COMPANY_SITE=on .venv/bin/python3 -m orchestrator.company_site --date YYYY-MM-DD [--dry-run]

docs/runbooks/2026-12-01-company-site-post.md is the operator's guide.
"""

import argparse
import contextlib
import fcntl
import json
import logging
import os
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.parse
import urllib.request
from dataclasses import dataclass
from datetime import date
from pathlib import Path

from core.receipts import outbound_allowed

from .sync import _refuse_in_sandbox

log = logging.getLogger(__name__)

DEFAULT_CLONE_DIR = "~/.mindpattern/company-site/intrepidrhino.com"
# The site's repository is private and this one is public, so its address is
# not written in this code. It comes from MP_COMPANY_SITE_REPO, or from this
# file on the machine that runs the step.
REPO_URL_FILE = "~/.mindpattern/company-site/repo-url"
PREVIEW_URL = "https://preview.intrepidrhino.com"
RUNBOOK = "docs/runbooks/2026-12-01-company-site-post.md"

BASE_BRANCH = "develop"
BRANCH_PREFIX = "newsletter/"
# The check the site's rules name. It must report `pass` before the merge.
REQUIRED_CHECKS = ("Test",)
OWNER_MARKER = "mindpattern-company-site"
REFRESH_SCRIPT = "tools/newsletter/refresh.mjs"

_ISO_DATE = r"[0-9]{4}-[0-9]{2}-[0-9]{2}"
# A story's slug, as the site's import accepts it.
_STORY_SLUG = r"[a-z0-9][a-z0-9-]{2,220}"

# The site's contract, one pattern per line of it. A changed path that matches
# none of these stops the run before the commit.
_ALLOWED_PATHS = tuple(
    re.compile(pattern)
    for pattern in (
        r"site/pages/writing\.html",
        r"public/writing\.html",
        rf"site/pages/writing/mindpattern-{_ISO_DATE}\.html",
        rf"public/writing/mindpattern-{_ISO_DATE}\.html",
        # The page that lists every issue, and one page for each story.
        r"site/pages/writing/issues\.html",
        r"public/writing/issues\.html",
        rf"site/pages/writing/stories/{_STORY_SLUG}\.html",
        rf"public/writing/stories/{_STORY_SLUG}\.html",
        r"public/sitemap\.xml",
        r"public/llms\.txt",
    )
)

_NODE_FALLBACKS = ("~/.local/node/bin/node", "/usr/local/bin/node", "/opt/homebrew/bin/node")
_GH_FALLBACKS = ("/opt/homebrew/bin/gh", "/usr/local/bin/gh")
_GIT_FALLBACKS = ("/usr/bin/git",)

# A caller that exports one of these (a git hook does) would point git at its
# own repository instead of the clone.
_GIT_LOCATION_VARS = frozenset({
    "GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR",
    "GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES", "GIT_NAMESPACE", "GIT_PREFIX",
})

# The refresh runs the site's own code and its npm packages. It gets these
# variables and PATH, not the pipeline's keys.
_REFRESH_ENV = ("HOME", "LANG", "LC_ALL", "TMPDIR", "USER")

# Whether each way the step can end counts as success.
_STATUSES = {
    "off": True,
    "outbound_disabled": True,
    "unchanged": True,
    "dry_run": True,
    "posted": True,
    "failed": False,
}

# What a `gh pr checks` bucket means for the merge. Any other bucket is still running.
_BUCKET_VERDICT = {"pass": "passed", "skipping": "passed", "fail": "failed", "cancel": "failed"}

_HTTP_TIMEOUT = 15
_PROBE_BYTES = 64 * 1024

# Tests replace these two to run the waits without waiting.
_now = time.monotonic
_sleep = time.sleep


@dataclass(frozen=True)
class Timing:
    """The time limits of one run, in seconds."""

    overall: float = 30 * 60
    command: float = 2 * 60
    clone: float = 10 * 60
    refresh: float = 10 * 60
    checks: float = 15 * 60
    checks_poll: float = 20
    live: float = 8 * 60
    live_poll: float = 15


class _Stop(Exception):
    """Ends the run early with the status and the reason for the result."""

    def __init__(self, status: str, reason: str):
        super().__init__(reason)
        self.status = status
        self.reason = reason


class _Deadline:
    def __init__(self, seconds: float):
        self._end = _now() + seconds

    def remaining(self) -> float:
        return self._end - _now()

    def cap(self, seconds: float) -> float:
        """Return the timeout for one call. It is `seconds`, or the time left when that is less."""
        left = self.remaining()
        if left <= 0:
            raise _Stop("failed", "The step's overall deadline passed.")
        return min(seconds, left)


@dataclass(frozen=True)
class _Config:
    run_date: str
    reports_dir: Path
    repo_url: str
    repo_slug: str
    clone_dir: Path


def _is_date(text: object) -> bool:
    if not isinstance(text, str) or not re.fullmatch(_ISO_DATE, text):
        return False
    try:
        date.fromisoformat(text)
    except ValueError:
        return False
    return True


def _load_config(run_date: str, reports_dir: Path) -> _Config:
    if not _is_date(run_date):
        raise _Stop("failed", f"{run_date!r} is not a YYYY-MM-DD date.")
    if not reports_dir.is_dir():
        raise _Stop("failed", f"There is no reports folder at {reports_dir}.")
    repo_url = os.environ.get("MP_COMPANY_SITE_REPO", "").strip() or _repo_url_from_file()
    clone_dir = Path(os.path.expanduser(os.environ.get("MP_COMPANY_SITE_DIR", "").strip() or DEFAULT_CLONE_DIR))
    if not clone_dir.is_absolute():
        raise _Stop("failed", f"MP_COMPANY_SITE_DIR must be an absolute path, not {clone_dir}.")
    return _Config(run_date, reports_dir.resolve(), repo_url, _repo_slug(repo_url), clone_dir)


def _repo_url_from_file() -> str:
    try:
        lines = Path(os.path.expanduser(REPO_URL_FILE)).read_text().split()
    except OSError:
        lines = []
    if not lines:
        raise _Stop(
            "failed",
            f"No site repository is configured. Put its URL in {REPO_URL_FILE}, or set MP_COMPANY_SITE_REPO.",
        )
    return lines[0]


def _repo_slug(repo_url: str) -> str:
    """OWNER/REPO for `gh --repo`, from the last two path segments of the URL."""
    segments = [part for part in re.split(r"[/:]", repo_url.rstrip("/").removesuffix(".git")) if part]
    if len(segments) < 2:
        raise _Stop("failed", f"Cannot read an owner and a repository name from {_redact(repo_url)}.")
    return f"{segments[-2]}/{segments[-1]}"


def _resolve_bin(name: str, fallbacks: tuple[str, ...]) -> str:
    """Find a binary on PATH, then in its usual install places.

    The scheduled job's PATH has no Homebrew directory, so `gh` is not on it.
    """
    found = shutil.which(name)
    if found:
        return found
    for candidate in fallbacks:
        path = os.path.expanduser(candidate)
        if os.path.isfile(path) and os.access(path, os.X_OK):
            return path
    raise _Stop("failed", f"{name} is not on PATH or at {', '.join(fallbacks)}.")


def _child_env() -> dict[str, str]:
    env = {key: value for key, value in os.environ.items() if key not in _GIT_LOCATION_VARS}
    env.update(GIT_TERMINAL_PROMPT="0", GH_PROMPT_DISABLED="1")
    return env


def _redact(text: str) -> str:
    """Hide a credential embedded in a URL before the text reaches a log or an alert."""
    return re.sub(r"//[^/@\s]+@", "//***@", text)


def _tail(proc: subprocess.CompletedProcess) -> str:
    return _redact((proc.stderr or proc.stdout or "").strip()[-400:])


def _spawn(argv: list[str], *, cwd: Path, timeout: float, env: dict[str, str]) -> subprocess.CompletedProcess:
    return subprocess.run(
        argv, cwd=cwd, env=env, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=timeout,
    )


def _run(
    label: str,
    argv: list[str],
    *,
    cwd: Path,
    timeout: float,
    env: dict[str, str] | None = None,
    check: bool = True,
) -> subprocess.CompletedProcess:
    try:
        proc = _spawn(argv, cwd=cwd, timeout=timeout, env=env or _child_env())
    except subprocess.TimeoutExpired:
        raise _Stop("failed", f"{label} timed out after {timeout:.0f} seconds.") from None
    if check and proc.returncode != 0:
        raise _Stop("failed", f"{label} failed with exit code {proc.returncode}. {_tail(proc)}")
    return proc


@dataclass(frozen=True)
class _OwnedClone:
    """A directory that passed _verify_ownership.

    Every git command that changes a repository goes through git() here, so
    none of them can run in a directory that did not pass.
    """

    path: Path
    git_bin: str
    deadline: _Deadline
    timing: Timing

    def git(self, *args: str) -> subprocess.CompletedProcess:
        # --git-dir and --work-tree pin git to this clone. Without them, a
        # damaged .git here sends git up the parent directories to act on
        # whatever repository it finds first.
        argv = [self.git_bin, "--git-dir", str(self.path / ".git"), "--work-tree", str(self.path), *args]
        return _run(f"git {args[0]}", argv, cwd=self.path, timeout=self.deadline.cap(self.timing.command))


def _first_clone(config: _Config, git_bin: str, timeout: float) -> None:
    """Clone into a sibling directory, mark it, then rename it into place.

    A clone that dies halfway leaves only the sibling behind, never a
    half-made directory at the real path that a later run would refuse.
    """
    parent = config.clone_dir.parent
    parent.mkdir(parents=True, exist_ok=True)
    staging = Path(tempfile.mkdtemp(prefix=f"{config.clone_dir.name}.cloning-", dir=parent))
    try:
        _run("git clone", [git_bin, "clone", config.repo_url, str(staging)], cwd=parent, timeout=timeout)
        (staging / ".git" / OWNER_MARKER).write_text(f"{config.repo_url}\n")
        staging.rename(config.clone_dir)
    except BaseException:
        shutil.rmtree(staging, ignore_errors=True)
        raise
    log.info("Company site post cloned %s into %s", _redact(config.repo_url), config.clone_dir)


def _verify_ownership(config: _Config, git_bin: str, deadline: _Deadline, timing: Timing) -> _OwnedClone:
    """Refuse any directory this step did not clone from the configured repository.

    The run goes on to `git reset --hard` and `git clean -fd`, which destroy
    work in any other directory.
    """
    clone_dir = config.clone_dir
    git_dir = clone_dir / ".git"
    advice = "Move it away, or point MP_COMPANY_SITE_DIR at another path."
    if not (git_dir / OWNER_MARKER).is_file():
        raise _Stop(
            "failed",
            f"Refusing to touch {clone_dir}. It has no {OWNER_MARKER} marker in .git, "
            f"so this step did not create it. {advice}",
        )
    origin = _run(
        "git remote get-url",
        [git_bin, "--git-dir", str(git_dir), "remote", "get-url", "origin"],
        cwd=clone_dir, timeout=deadline.cap(timing.command), check=False,
    )
    if origin.returncode != 0 or origin.stdout.strip() != config.repo_url:
        raise _Stop(
            "failed",
            f"Refusing to touch {clone_dir}. Its origin is {_redact(origin.stdout.strip()) or 'unset'}, "
            f"not {_redact(config.repo_url)}. {advice}",
        )
    return _OwnedClone(clone_dir, git_bin, deadline, timing)


@contextlib.contextmanager
def _one_run_at_a_time(clone: _OwnedClone):
    """Hold a lock on the marker file, so a manual retry cannot reset the clone under a scheduled run."""
    with open(clone.path / ".git" / OWNER_MARKER) as marker:
        try:
            fcntl.flock(marker, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise _Stop("failed", "Another company site post is using the clone.") from None
        yield


def _refresh(
    clone: _OwnedClone, config: _Config, node: str, report_path: Path
) -> tuple[str | None, list[dict]]:
    """Run the site's refresh command and return (newest, skipped) from its report."""
    env = {name: os.environ[name] for name in _REFRESH_ENV if name in os.environ}
    # The refresh starts its own child processes, which must find the same node.
    env["PATH"] = f"{Path(node).parent}{os.pathsep}{os.environ.get('PATH', '')}"
    _run(
        "The site refresh",
        [node, REFRESH_SCRIPT, str(config.reports_dir), "--report", str(report_path)],
        cwd=clone.path, timeout=clone.deadline.cap(clone.timing.refresh), env=env,
    )
    try:
        report = json.loads(report_path.read_text())
    except (OSError, ValueError) as exc:
        raise _Stop("failed", f"The site refresh wrote no readable report. {exc}") from None
    if not isinstance(report, dict):
        raise _Stop("failed", "The site refresh report is not a JSON object.")
    newest = report.get("newest")
    skipped = [
        {"date": str(entry.get("date")), "reason": str(entry.get("reason") or "")[:300]}
        for entry in report.get("skipped") or []
        if isinstance(entry, dict)
    ]
    return (newest if _is_date(newest) else None), skipped


def _report_notices(run_date: str, newest: str | None, skipped: list[dict]) -> list[str]:
    """What the refresh report says that the operator must hear about."""
    for entry in skipped:
        if entry["date"] == run_date:
            return [f"The company site refused the {run_date} issue. {entry['reason']}".strip()]
    if newest is None:
        return ["The company site has no MindPattern issue."]
    if newest < run_date:
        return [f"The newest issue on the company site is {newest}, older than this run's date, {run_date}."]
    return []


def _changed_paths(clone: _OwnedClone) -> list[str]:
    status = clone.git("status", "--porcelain", "-z", "--untracked-files=all", "--no-renames")
    return sorted(entry[3:] for entry in status.stdout.split("\0") if entry)


def _commit(clone: _OwnedClone, paths: list[str], title: str) -> str:
    """Commit the checked `paths` and nothing else, and return the commit's hash."""
    clone.git("add", "--all", "--", *paths)
    clone.git("commit", "-m", title)
    return clone.git("rev-parse", "HEAD").stdout.strip()


def _require_develop(base: str) -> None:
    if base != "develop":
        raise _Stop("failed", f"Refusing to act on the base branch {base!r}. This step targets develop only.")


@dataclass(frozen=True)
class _PullRequests:
    """`gh pr` calls against the site's repository, named explicitly so gh never infers it."""

    gh_bin: str
    repo_slug: str
    clone: _OwnedClone

    def pr(self, *args: str, check: bool = True) -> subprocess.CompletedProcess:
        clone = self.clone
        return _run(
            f"gh pr {args[0]}",
            [self.gh_bin, "pr", *args, "--repo", self.repo_slug],
            cwd=clone.path, timeout=clone.deadline.cap(clone.timing.command), check=check,
        )


def _close_older(pulls: _PullRequests, branch: str) -> list[str]:
    """Close this step's earlier open pull requests. Returns a warning for each one it could not close."""
    listing = pulls.pr(
        "list", "--base", BASE_BRANCH, "--state", "open", "--limit", "100",
        "--json", "number,headRefName,isCrossRepository", check=False,
    )
    try:
        rows = json.loads(listing.stdout) if listing.returncode == 0 else None
    except ValueError:
        rows = None
    if not isinstance(rows, list):
        return [f"Could not list older pull requests. {_tail(listing)}".strip()]
    warnings = []
    for row in (row for row in rows if isinstance(row, dict)):
        head = str(row.get("headRefName") or "")
        if row.get("isCrossRepository") or not head.startswith(BRANCH_PREFIX) or head == branch:
            continue
        closed = pulls.pr(
            "close", str(row.get("number")),
            "--comment", f"A newer MindPattern run replaced this pull request with `{branch}`.",
            check=False,
        )
        if closed.returncode != 0:
            warnings.append(f"Could not close the older pull request #{row.get('number')}. {_tail(closed)}".strip())
    return warnings


# GitHub refuses a pull request body over 65,536 characters. A morning can change
# hundreds of story pages, so the body names the first few and counts the rest.
_LISTED_PATHS = 40


def _pull_request_body(config: _Config, newest: str | None, paths: list[str], skipped: list[dict]) -> str:
    lines = [
        f"The MindPattern morning run for {config.run_date} made this pull request.",
        f"The newest issue is {newest or 'unknown'}.",
        "",
        f"Changed paths ({len(paths)}):",
        *[f"- `{path}`" for path in paths[:_LISTED_PATHS]],
    ]
    if len(paths) > _LISTED_PATHS:
        lines.append(f"- and {len(paths) - _LISTED_PATHS} more")
    # Dates only. A skip reason can quote a name the site does not publish.
    if skipped:
        lines += ["", "The site skipped these issues:", *[f"- {entry['date']}" for entry in skipped]]
    return "\n".join(lines)


def _checks_verdict(proc: subprocess.CompletedProcess) -> tuple[str, str]:
    """("passed", "failed" or "pending", why) for one `gh pr checks --required --json name,bucket` answer.

    gh exits non-zero with "no checks reported" until GitHub has registered
    the first check, so a non-zero exit is still pending.
    """
    if proc.returncode != 0:
        return "pending", _tail(proc) or "gh pr checks gave no answer."
    try:
        rows = json.loads(proc.stdout or "[]")
    except ValueError:
        rows = None
    if not isinstance(rows, list):
        return "pending", "gh pr checks gave unreadable output."
    checks = [(str(row.get("name")), str(row.get("bucket"))) for row in rows if isinstance(row, dict)]
    failed = {name for name, bucket in checks if _BUCKET_VERDICT.get(bucket) == "failed"}
    failed |= {name for name, bucket in checks if name in REQUIRED_CHECKS and bucket == "skipping"}
    if failed:
        return "failed", f"Not passed: {', '.join(sorted(failed))}."
    missing = [name for name in REQUIRED_CHECKS if all(name != reported for reported, _ in checks)]
    if missing:
        return "pending", f"No result yet for {', '.join(missing)}."
    running = {name for name, bucket in checks if bucket not in _BUCKET_VERDICT}
    if running:
        return "pending", f"Still running: {', '.join(sorted(running))}."
    return "passed", ""


def _wait_for_checks(pulls: _PullRequests, pr_url: str) -> None:
    clone = pulls.clone
    budget = min(clone.timing.checks, clone.deadline.remaining())
    waited = _Deadline(budget)
    while True:
        answer = pulls.pr("checks", pr_url, "--required", "--json", "name,bucket", check=False)
        verdict, why = _checks_verdict(answer)
        if verdict == "passed":
            return
        if verdict == "failed":
            raise _Stop("failed", f"A required check did not pass. {why}")
        if waited.remaining() < clone.timing.checks_poll:
            raise _Stop("failed", f"The required checks did not finish in {budget / 60:.0f} minutes. {why}")
        _sleep(clone.timing.checks_poll)


def _merge(pulls: _PullRequests, pr_url: str, branch: str, commit: str) -> None:
    view = pulls.pr("view", pr_url, "--json", "baseRefName,headRefName,state")
    try:
        facts = json.loads(view.stdout)
    except ValueError:
        facts = None
    if not isinstance(facts, dict):
        raise _Stop("failed", "gh pr view gave unreadable output.")
    _require_develop(str(facts.get("baseRefName")))
    if facts.get("headRefName") != branch or facts.get("state") != "OPEN":
        raise _Stop(
            "failed",
            f"The pull request is no longer the open one for {branch}. "
            f"It is {facts.get('state')} with head {facts.get('headRefName')}.",
        )
    # --match-head-commit makes GitHub refuse if the branch moved after the checks ran.
    pulls.pr("merge", pr_url, "--squash", "--delete-branch", "--match-head-commit", commit)


def _page_text(url: str, timeout: float) -> str | None:
    """The start of the page, or None when the site gives no successful answer."""
    try:
        with urllib.request.urlopen(url, timeout=timeout) as response:
            return response.read(_PROBE_BYTES).decode("utf-8", "replace")
    except (OSError, ValueError):
        return None


def _is_the_page(text: str | None, url: str) -> bool:
    # The site answers a path that is not there with its home page and a 200, so
    # the status proves nothing. A page names its own path in its canonical link.
    if text is None:
        return False
    href = re.compile(rf'href="[^"]*{re.escape(urllib.parse.urlsplit(url).path)}"')
    return any('rel="canonical"' in tag and href.search(tag) for tag in re.findall(r"<link\b[^>]*>", text))


def _wait_until_live(url: str, budget: float, poll: float) -> bool:
    waited = _Deadline(budget)
    while True:
        if _is_the_page(_page_text(url, _HTTP_TIMEOUT), url):
            return True
        if waited.remaining() < poll:
            return False
        _sleep(poll)


def _title(issue_date: str) -> str:
    day = date.fromisoformat(issue_date)
    return f"Writing: MindPattern issue for {day:%B} {day.day}, {day.year}"


def _post(result: dict, run_date: str, reports_dir: Path, dry_run: bool, timing: Timing) -> None:
    if os.environ.get("MP_COMPANY_SITE", "").strip().lower() != "on":
        raise _Stop("off", "MP_COMPANY_SITE is not on.")
    if not outbound_allowed():
        raise _Stop("outbound_disabled", "MP_DISABLE_OUTBOUND=1.")
    try:
        _refuse_in_sandbox("company site post")
    except RuntimeError as exc:
        raise _Stop("failed", str(exc)) from None

    deadline = _Deadline(timing.overall)
    config = _load_config(run_date, reports_dir)
    # Find every binary first. A missing gh found after the push would leave a branch with no pull request.
    git_bin = _resolve_bin("git", _GIT_FALLBACKS)
    node = _resolve_bin("node", _NODE_FALLBACKS)
    gh_bin = None if dry_run else _resolve_bin("gh", _GH_FALLBACKS)
    if not os.path.lexists(config.clone_dir):
        _first_clone(config, git_bin, deadline.cap(timing.clone))
    clone = _verify_ownership(config, git_bin, deadline, timing)

    with _one_run_at_a_time(clone), tempfile.TemporaryDirectory(prefix="mp-company-site-") as scratch:
        clone.git("fetch", "origin", BASE_BRANCH)
        # A run that died after the refresh leaves its changes behind. Drop them.
        clone.git("reset", "--hard")
        clone.git("clean", "-fd")
        branch = f"{BRANCH_PREFIX}{run_date}-{secrets.token_hex(3)}"
        clone.git("checkout", "-B", branch, f"origin/{BASE_BRANCH}")

        # The report stays outside the clone, where it cannot count as a changed path.
        newest, skipped = _refresh(clone, config, node, Path(scratch) / "report.json")
        result.update(newest=newest, skipped=skipped, notices=_report_notices(run_date, newest, skipped))

        paths = _changed_paths(clone)
        result["changed"] = paths
        if not paths:
            raise _Stop("unchanged", "The site refresh changed nothing, so there is nothing to commit.")
        strays = [path for path in paths if not any(allowed.fullmatch(path) for allowed in _ALLOWED_PATHS)]
        if strays:
            raise _Stop("failed", f"The site refresh changed paths outside its contract: {', '.join(strays)}.")
        title = _title(newest or run_date)
        if dry_run:
            raise _Stop("dry_run", f'Dry run. It would commit {len(paths)} paths as "{title}".')

        commit = _commit(clone, paths, title)
        ref = f"refs/heads/{branch}"
        clone.git("push", "origin", f"{ref}:{ref}")

        pulls = _PullRequests(gh_bin, config.repo_slug, clone)
        result["warnings"] += _close_older(pulls, branch)
        _require_develop(BASE_BRANCH)
        created = pulls.pr(
            "create", "--base", BASE_BRANCH, "--head", branch, "--title", title,
            "--body", _pull_request_body(config, newest, paths, skipped),
        )
        found = re.search(rf"https://\S+/{re.escape(config.repo_slug)}/pull/\d+", created.stdout)
        if not found:
            raise _Stop("failed", "gh pr create printed no pull request URL.")
        result["pr_url"] = pr_url = found.group(0)
        log.info("Company site post opened %s", pr_url)

        _wait_for_checks(pulls, pr_url)
        _merge(pulls, pr_url, branch, commit)

    result.update(status="posted", reason=f"Merged {pr_url} into {BASE_BRANCH}.")
    if newest is None:
        result["warnings"].append("The report named no newest issue, so the preview was not checked.")
        return
    page = f"{PREVIEW_URL}/writing/mindpattern-{newest}.html"
    result["live"] = _wait_until_live(page, min(timing.live, deadline.remaining()), timing.live_poll)
    if not result["live"]:
        result["warnings"].append(f"{page} did not show the new issue in time. The merge itself succeeded.")


def post_issue(
    run_date: str,
    reports_dir: Path | str,
    *,
    dry_run: bool = False,
    timing: Timing = Timing(),
) -> dict:
    """Post the newest issues in `reports_dir` to the company site. Never raises.

    Returns a dict with `status` (a key of _STATUSES), `success`, `posted`,
    `reason`, `date`, `pr_url`, `newest`, `skipped`, `notices`, `changed`,
    `live`, `warnings` and `alert`. `alert` is the text to send the operator,
    or None when there is nothing to tell. A dry run stops after the diff
    check and pushes nothing.

    The step claims no receipt, because the site's repository is the record
    of what was posted. The refresh writes the same pages from the same
    reports folder every time. For a day that is already on `develop`, it
    leaves `git status` empty and the run stops there, before any commit,
    push or pull request. A receipt claimed before the work would block the
    retry after a crash. One claimed after the merge would be a second
    record that can disagree with the repository.
    """
    result = {
        "success": False, "posted": False, "status": "failed", "reason": "", "date": str(run_date),
        "pr_url": None, "newest": None, "skipped": [], "notices": [], "changed": [],
        "live": None, "warnings": [], "alert": None,
    }
    try:
        _post(result, str(run_date), Path(reports_dir), dry_run, timing)
    except _Stop as stop:
        result.update(status=stop.status, reason=stop.reason)
    except Exception as exc:
        log.exception("Company site post crashed")
        result.update(status="failed", reason=_redact(f"{type(exc).__name__}: {exc}"))
    result["success"] = _STATUSES[result["status"]]
    result["posted"] = result["status"] == "posted"
    result["alert"] = _alert_text(result)
    log.log(
        logging.INFO if result["success"] else logging.ERROR,
        "Company site post for %s ended as %s. %s", result["date"], result["status"], result["reason"],
    )
    return result


def _alert_text(result: dict) -> str | None:
    """The alert for a result the operator must see. That is a failure, or a notice from the refresh report."""
    lines = []
    if not result["success"]:
        lines.append(f"The company site post for {result['date']} failed. {result['reason']}")
        if result["pr_url"]:
            lines.append(f"The pull request stays open at {result['pr_url']}.")
    lines += result["notices"]
    if not lines:
        return None
    lines.append(f"The retry command and what to check are in {RUNBOOK}.")
    return ":warning: " + " ".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m orchestrator.company_site",
        description="Post the newest MindPattern issues to the company site. Needs MP_COMPANY_SITE=on.",
    )
    parser.add_argument("--date", required=True, help="the run's date, YYYY-MM-DD")
    parser.add_argument("--dry-run", action="store_true", help="refresh and check the diff, then push nothing")
    parser.add_argument("--user", default="ramsay")
    parser.add_argument("--reports-dir", type=Path, default=None, help="default: reports/<user> in this checkout")
    args = parser.parse_args(argv)

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    reports_dir = args.reports_dir or Path(__file__).resolve().parent.parent / "reports" / args.user
    result = post_issue(args.date, reports_dir, dry_run=args.dry_run)
    print(json.dumps(result, indent=2))
    if result["status"] in ("off", "outbound_disabled"):
        print(f"Nothing ran. {result['reason']} Set MP_COMPANY_SITE=on to post.", file=sys.stderr)
        return 2
    return 0 if result["success"] else 1


if __name__ == "__main__":
    sys.exit(main())
