"""The company site post (orchestrator/company_site.py) and its hook in the sync phase.

Git runs for real against a bare repository in the test's temp folder, so a
test can read what a run left on the remote. `node` and `gh` are scripted
doubles, and every command the step issues is recorded.
"""

import fcntl
import json
import os
import shutil
import subprocess
import threading
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from unittest.mock import patch

import pytest

from orchestrator import company_site
from orchestrator.company_site import OWNER_MARKER, Timing, post_issue

RUN_DATE = "2026-12-01"
SLUG = "site-owner/company-site"
PR_URL = f"https://github.com/{SLUG}/pull/45"
HOME_PAGE = "the home page, which the site serves with a 200 for a path that is not there"
TITLE = "Writing: MindPattern issue for December 1, 2026"
REAL_SPAWN = company_site._spawn
REAL_WHICH = shutil.which

SEED = {
    "site/pages/writing.html": "list through 2026-11-30\n",
    "public/writing.html": "list through 2026-11-30\n",
    "site/pages/writing/mindpattern-2026-11-30.html": "issue\n",
    "public/writing/mindpattern-2026-11-30.html": "issue\n",
    "site/pages/writing/stories/2026-11-24-a-story-that-left-the-week.html": "story\n",
    "public/writing/stories/2026-11-24-a-story-that-left-the-week.html": "story\n",
    "public/sitemap.xml": "<urlset/>\n",
    "public/llms.txt": "issues\n",
    "tools/newsletter/refresh.mjs": "// the tests never run this file\n",
}

# What the refresh double writes for a day with one new issue. None deletes the path.
NEW_ISSUE = {
    "site/pages/writing.html": "list through 2026-12-01\n",
    "public/writing.html": "list through 2026-12-01\n",
    "site/pages/writing/mindpattern-2026-12-01.html": "issue\n",
    "public/writing/mindpattern-2026-12-01.html": "issue\n",
    "public/sitemap.xml": "<urlset>2026-12-01</urlset>\n",
}

NO_CHECKS_YET = (1, "", "no required checks reported on the 'newsletter/2026-12-01-abc123' branch")
FORCE_FLAGS = {"--force", "-f", "--force-with-lease", "--force-if-includes", "--mirror", "--admin", "--auto"}


def checks(**buckets):
    return (0, json.dumps([{"name": name, "bucket": bucket} for name, bucket in buckets.items()]), "")


def git(cwd, *args):
    """Real git for the test's own setup and inspection, blind to the developer's git config."""
    env = {key: value for key, value in os.environ.items() if key not in company_site._GIT_LOCATION_VARS}
    env.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")
    identity = ["-c", "user.name=Site", "-c", "user.email=site@example.com"]
    done = subprocess.run(["git", *identity, *args], cwd=cwd, env=env, capture_output=True, text=True, check=True)
    return done.stdout.strip()


def verb(argv):
    tool = Path(argv[0]).name
    if tool == "node":
        return "node refresh"
    if tool == "gh":
        return f"gh pr {argv[2]}"
    words = argv[1:]
    while words[0] in ("--git-dir", "--work-tree"):
        words = words[2:]
    return f"git {words[0]}"


class Clock:
    def __init__(self):
        self.t = 0.0
        self.sleeps = []

    def now(self):
        return self.t

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.t += seconds


class World:
    """Stands in for the process boundary. Records each command, runs git, plays node and gh."""

    def __init__(self, clock, remote, reports, clone_dir, bin_dir):
        self.clock = clock
        self.remote = remote
        self.reports = reports
        self.clone_dir = clone_dir
        self.bin_dir = bin_dir
        self.calls = []
        self.envs = []
        self.timeouts = []
        self.fetched = []
        self.writes = dict(NEW_ISSUE)
        self.report = {
            "issues": ["2026-11-30", RUN_DATE], "newest": RUN_DATE, "skipped": [],
            "graph": {"stories": 140, "links": 230},
        }
        self.refresh_exit = 0
        self.refresh_seconds = 0
        self.open_pulls = []
        self.checks = [checks(Test="pass")]
        self.view = {"baseRefName": "develop", "state": "OPEN"}
        self.exits = {}
        self.statuses = [200]
        self.raises = {}
        self.before = {}
        self.head = None
        self.refs_at_start = self.remote_refs()

    def __call__(self, argv, *, cwd, timeout, env):
        argv = [str(word) for word in argv]
        self.calls.append(argv)
        self.envs.append(env)
        self.timeouts.append(timeout)
        if verb(argv) in self.raises:
            raise self.raises[verb(argv)](argv, timeout)
        if verb(argv) in self.before:
            self.before.pop(verb(argv))(Path(cwd))
        tool = Path(argv[0]).name
        if tool == "git":
            return REAL_SPAWN(argv, cwd=cwd, timeout=timeout, env=env)
        if tool == "node":
            return self._refresh(argv, Path(cwd))
        return self._gh(argv)

    def _refresh(self, argv, cwd):
        assert argv[1:4:2] == ["tools/newsletter/refresh.mjs", "--report"], argv
        assert argv[2] == str(self.reports)
        self.clock.t += self.refresh_seconds
        for relative, body in self.writes.items():
            target = cwd / relative
            if body is None:
                target.unlink()
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(body)
        if self.report is not None:
            Path(argv[4]).write_text(json.dumps(self.report))
        return subprocess.CompletedProcess(argv, self.refresh_exit, "", "the site check found a problem")

    def _gh(self, argv):
        action = argv[2]
        code, out, err = self.exits.get(action, 0), "", ""
        if action == "list":
            out = json.dumps(self.open_pulls)
        elif action == "create":
            self.head = argv[argv.index("--head") + 1]
            out = f"{PR_URL}\n"
        elif action == "checks":
            code, out, err = self.checks[0]
            if len(self.checks) > 1:
                self.checks.pop(0)
        elif action == "view":
            out = json.dumps({"headRefName": self.head, **self.view})
        return subprocess.CompletedProcess(argv, code, out, err if code else "")

    def page_text(self, url, timeout):
        self.fetched.append(url)
        status = self.statuses[0]
        if len(self.statuses) > 1:
            self.statuses.pop(0)
        if status == HOME_PAGE:
            return '<link rel="canonical" href="https://intrepidrhino.com/">'
        if status != 200:
            return None
        path = url.split("intrepidrhino.com", 1)[1]
        return f'<link rel="canonical" href="https://intrepidrhino.com{path}">'

    def story(self):
        return [verb(argv) for argv in self.calls]

    def said(self, what):
        return [argv for argv in self.calls if verb(argv) == what]

    def remote_refs(self):
        listing = git(self.remote, "for-each-ref", "--format=%(refname) %(objectname)")
        return dict(line.split(" ") for line in listing.splitlines())

    def pushed_branch(self):
        new = sorted(set(self.remote_refs()) - set(self.refs_at_start))
        assert len(new) == 1, new
        return new[0]

    def assert_order(self, *expected):
        """`expected` appears in the recorded commands, in this order."""
        story = iter(self.story())
        missing = [step for step in expected if step not in story]
        assert not missing, f"{missing} out of order or absent in {self.story()}"

    def assert_nothing_published(self):
        assert not {"git commit", "git push"} & set(self.story()), self.story()
        assert not self.said("gh pr create") and not self.said("gh pr merge"), self.story()
        assert self.remote_refs() == self.refs_at_start

    def assert_never_forced(self):
        for argv in self.calls:
            assert not FORCE_FLAGS & set(argv), argv
            if verb(argv) == "git push":
                assert not any(word.startswith("+") for word in argv), argv

    def assert_only_develop(self):
        """`develop` is the only base, a push only reaches a newsletter branch, and `main` is never a target."""
        refs = self.remote_refs()
        assert refs["refs/heads/main"] == self.refs_at_start["refs/heads/main"]
        assert refs["refs/heads/develop"] == self.refs_at_start["refs/heads/develop"]
        for argv in self.calls:
            if "--base" in argv:
                assert argv[argv.index("--base") + 1] == "develop", argv
            if verb(argv) == "git push":
                source, _, target = argv[-1].partition(":")
                assert source == target and target.startswith("refs/heads/newsletter/"), argv
            if verb(argv) == "git push" or Path(argv[0]).name == "gh":
                assert not any(word == "main" or word.endswith(("/main", ":main")) for word in argv), argv


@pytest.fixture(scope="session")
def site_template(tmp_path_factory):
    """A bare repository with `main` and `develop`, built once and copied for each test."""
    root = tmp_path_factory.mktemp("company-site-template")
    seed = root / "seed"
    for relative, body in SEED.items():
        (seed / relative).parent.mkdir(parents=True, exist_ok=True)
        (seed / relative).write_text(body)
    git(seed, "init", "--quiet", "--initial-branch", "main")
    git(seed, "add", "--all")
    git(seed, "commit", "--quiet", "-m", "The site")
    git(seed, "branch", "develop")
    git(root, "clone", "--quiet", "--bare", str(seed), str(root / "bare.git"))
    return root / "bare.git"


@pytest.fixture
def site(tmp_path, monkeypatch, site_template):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    gitconfig = tmp_path / "gitconfig"
    gitconfig.write_text("[user]\n\tname = Morning Run\n\temail = run@example.com\n")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(gitconfig))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    for name in company_site._GIT_LOCATION_VARS:
        monkeypatch.delenv(name, raising=False)

    remote = tmp_path / "remote" / "site-owner" / "company-site.git"
    shutil.copytree(site_template, remote)
    reports = tmp_path / "reports" / "ramsay"
    reports.mkdir(parents=True)
    (reports / f"{RUN_DATE}.md").write_text("# The issue\n")

    # Stand-ins that fail loudly if anything ever executes them instead of the double.
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for name in ("node", "gh"):
        script = bin_dir / name
        script.write_text(f"#!/bin/sh\necho 'tests must not run the real {name}' >&2\nexit 97\n")
        script.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")

    clone_dir = tmp_path / "clone" / "intrepidrhino.com"
    monkeypatch.setenv("MP_COMPANY_SITE", "on")
    monkeypatch.setenv("MP_COMPANY_SITE_REPO", str(remote))
    monkeypatch.setenv("MP_COMPANY_SITE_DIR", str(clone_dir))
    monkeypatch.delenv("MP_DISABLE_OUTBOUND", raising=False)
    monkeypatch.delenv("MP_SANDBOX", raising=False)

    clock = Clock()
    world = World(clock, remote, reports, clone_dir, bin_dir)
    monkeypatch.setattr(company_site, "_now", clock.now)
    monkeypatch.setattr(company_site, "_sleep", clock.sleep)
    monkeypatch.setattr(company_site, "_spawn", world)
    monkeypatch.setattr(company_site, "_page_text", world.page_text)
    yield world
    world.assert_never_forced()
    assert all(timeout > 0 for timeout in world.timeouts), "a subprocess ran without a timeout"


# ── The switches ─────────────────────────────────────────────────────────


@pytest.mark.parametrize("setting", [None, "off", "", "1"])
def test_the_step_is_off_unless_switched_on(site, monkeypatch, setting):
    if setting is None:
        monkeypatch.delenv("MP_COMPANY_SITE")
    else:
        monkeypatch.setenv("MP_COMPANY_SITE", setting)

    result = post_issue(RUN_DATE, site.reports)

    assert result["status"] == "off"
    assert result["success"] is True and result["posted"] is False
    assert site.calls == []
    assert result["alert"] is None


def test_the_test_suite_keeps_the_step_off_and_out_of_the_real_home(tmp_path):
    """tests/conftest.py guards every test, whatever the developer's shell exports."""
    assert "MP_COMPANY_SITE" not in os.environ
    assert Path(os.environ["MP_COMPANY_SITE_DIR"]).is_relative_to(tmp_path)
    assert Path(os.environ["MP_COMPANY_SITE_REPO"]).is_relative_to(tmp_path)


def test_the_kill_switch_stops_the_step(site, monkeypatch):
    monkeypatch.setenv("MP_DISABLE_OUTBOUND", "1")

    result = post_issue(RUN_DATE, site.reports)

    assert result["status"] == "outbound_disabled"
    assert result["posted"] is False
    assert site.calls == []


def test_the_sandbox_refuses_the_step(site, monkeypatch):
    monkeypatch.setenv("MP_SANDBOX", "1")

    result = post_issue(RUN_DATE, site.reports)

    assert result["success"] is False
    assert "MP_SANDBOX=1" in result["reason"]
    assert site.calls == []


@pytest.mark.parametrize("bad_date", ["2026-12-1", "2026-13-01", "main", "2026-12-01; rm -rf ~", ""])
def test_a_date_that_is_not_a_date_runs_nothing(site, bad_date):
    result = post_issue(bad_date, site.reports)

    assert result["success"] is False
    assert site.calls == []


# ── The clone and its ownership guard ────────────────────────────────────


def someone_elses_checkout(site, tmp_path, *, marker, origin_matches):
    """A checkout at the clone path that holds work a reset or a clean would destroy."""
    other = tmp_path / "remote" / "someone" / "other.git"
    shutil.copytree(site.remote, other)
    target = site.clone_dir
    target.parent.mkdir(parents=True)
    git(target.parent, "clone", "--quiet", str(site.remote if origin_matches else other), str(target))
    if marker:
        (target / ".git" / OWNER_MARKER).write_text("planted\n")
    (target / "public" / "writing.html").write_text("an uncommitted edit\n")
    (target / "notes.txt").write_text("an untracked file\n")
    return target


@pytest.mark.parametrize(
    "marker, origin_matches, commands",
    [(False, True, []), (True, False, ["git remote"])],
    ids=["no ownership marker", "origin is another repository"],
)
def test_a_directory_the_step_does_not_own_is_left_untouched(site, tmp_path, marker, origin_matches, commands):
    """Without the marker the step runs no command there at all. With it, only the read of the origin URL."""
    target = someone_elses_checkout(site, tmp_path, marker=marker, origin_matches=origin_matches)
    head = git(target, "rev-parse", "HEAD")

    result = post_issue(RUN_DATE, site.reports)

    assert result["success"] is False
    assert str(target) in result["reason"]
    assert site.story() == commands
    assert (target / "public" / "writing.html").read_text() == "an uncommitted edit\n"
    assert (target / "notes.txt").read_text() == "an untracked file\n"
    assert git(target, "rev-parse", "HEAD") == head
    assert git(target, "branch", "--show-current") == "main"
    site.assert_nothing_published()


def test_the_first_run_clones_and_marks_and_later_runs_reuse_the_clone(site):
    post_issue(RUN_DATE, site.reports, dry_run=True)
    post_issue(RUN_DATE, site.reports, dry_run=True)

    assert (site.clone_dir / ".git" / OWNER_MARKER).read_text() == f"{site.remote}\n"
    assert len(site.said("git clone")) == 1
    assert list(site.clone_dir.parent.iterdir()) == [site.clone_dir]


def test_a_failed_clone_leaves_nothing_at_the_clone_path(site):
    shutil.rmtree(site.remote)

    result = post_issue(RUN_DATE, site.reports)

    assert result["success"] is False
    assert "git clone failed" in result["reason"]
    assert list(site.clone_dir.parent.iterdir()) == []


def test_the_default_clone_lives_under_the_home_folder(site, monkeypatch):
    monkeypatch.delenv("MP_COMPANY_SITE_DIR")

    post_issue(RUN_DATE, site.reports, dry_run=True)

    default = Path(os.environ["HOME"]) / ".mindpattern" / "company-site" / "intrepidrhino.com"
    assert (default / ".git" / OWNER_MARKER).is_file()


def test_the_repository_address_comes_from_a_local_file(site, monkeypatch):
    """The site's repository is private and this one is public, so the address is not in the code."""
    monkeypatch.delenv("MP_COMPANY_SITE_REPO")
    url_file = Path(os.environ["HOME"]) / ".mindpattern" / "company-site" / "repo-url"
    url_file.parent.mkdir(parents=True)
    url_file.write_text("https://example.com/site-owner/company-site.git\n")
    site.raises["git clone"] = subprocess.TimeoutExpired

    post_issue(RUN_DATE, site.reports)

    assert "https://example.com/site-owner/company-site.git" in site.said("git clone")[0]


def test_no_configured_repository_stops_before_any_command(site, monkeypatch):
    monkeypatch.delenv("MP_COMPANY_SITE_REPO")

    result = post_issue(RUN_DATE, site.reports)

    assert result["success"] is False
    assert "No site repository is configured" in result["reason"]
    assert site.calls == []
    assert result["alert"]


def test_git_acts_on_the_clone_even_when_the_caller_points_git_elsewhere(site, tmp_path, monkeypatch):
    """A git hook exports GIT_DIR and GIT_INDEX_FILE. The step must not follow them."""
    elsewhere = tmp_path / "elsewhere"
    git(tmp_path, "clone", "--quiet", str(site.remote), str(elsewhere))
    index = (elsewhere / ".git" / "index").read_bytes()
    head = git(elsewhere, "rev-parse", "HEAD")
    monkeypatch.setenv("GIT_DIR", str(elsewhere / ".git"))
    monkeypatch.setenv("GIT_INDEX_FILE", str(elsewhere / ".git" / "index"))

    result = post_issue(RUN_DATE, site.reports)

    assert result["status"] == "posted"
    assert (elsewhere / ".git" / "index").read_bytes() == index
    assert git(elsewhere, "rev-parse", "HEAD") == head
    assert git(elsewhere, "branch", "--list", "newsletter/*") == ""


def test_a_second_run_cannot_use_the_clone_while_one_holds_it(site):
    post_issue(RUN_DATE, site.reports, dry_run=True)
    site.calls.clear()

    with open(site.clone_dir / ".git" / OWNER_MARKER) as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        result = post_issue(RUN_DATE, site.reports)

    assert result["success"] is False
    assert "Another company site post" in result["reason"]
    assert set(site.story()) <= {"git remote"}


def test_what_a_crashed_run_left_in_the_clone_is_dropped(site):
    """A dry run stops after the refresh, the way a crash would, and leaves its changes behind."""
    post_issue(RUN_DATE, site.reports, dry_run=True)
    (site.clone_dir / "left-behind.txt").write_text("from the run that died\n")
    (site.clone_dir / "public" / "llms.txt").write_text("a half-written page\n")

    result = post_issue(RUN_DATE, site.reports)

    assert result["status"] == "posted"
    assert result["changed"] == sorted(NEW_ISSUE)


# ── Refresh, diff check, commit ──────────────────────────────────────────


def test_a_new_issue_is_committed_pushed_merged_and_seen_live(site):
    result = post_issue(RUN_DATE, site.reports)

    assert result["status"] == "posted"
    assert result["success"] is True and result["posted"] is True
    assert result["pr_url"] == PR_URL
    assert result["newest"] == RUN_DATE
    assert result["live"] is True
    assert result["warnings"] == []
    site.assert_order(
        "git fetch", "git checkout", "node refresh", "git status", "git commit", "git push",
        "gh pr list", "gh pr create", "gh pr checks", "gh pr merge",
    )
    merge = site.said("gh pr merge")[0]
    assert PR_URL in merge and "--squash" in merge and "--delete-branch" in merge
    assert site.fetched == [f"https://preview.intrepidrhino.com/writing/mindpattern-{RUN_DATE}.html"]
    assert result["alert"] is None


def test_the_pushed_branch_holds_one_commit_on_develop_with_exactly_the_refreshed_pages(site):
    post_issue(RUN_DATE, site.reports)

    branch = site.pushed_branch()
    assert branch.startswith(f"refs/heads/newsletter/{RUN_DATE}-")
    assert git(site.remote, "log", "-1", "--format=%s", branch) == TITLE
    assert git(site.remote, "rev-parse", f"{branch}~1") == site.refs_at_start["refs/heads/develop"]
    changed = git(site.remote, "diff", "--name-only", "develop", branch).splitlines()
    assert sorted(changed) == sorted(NEW_ISSUE)
    create = site.said("gh pr create")[0]
    assert create[create.index("--head") + 1] == branch.removeprefix("refs/heads/")
    assert create[create.index("--title") + 1] == TITLE
    merge = site.said("gh pr merge")[0]
    assert merge[merge.index("--match-head-commit") + 1] == site.remote_refs()[branch]


def test_a_page_the_site_dropped_is_deleted_in_the_commit(site):
    site.writes = {
        **NEW_ISSUE,
        "site/pages/writing/mindpattern-2026-11-30.html": None,
        "public/writing/mindpattern-2026-11-30.html": None,
    }

    result = post_issue(RUN_DATE, site.reports)

    assert result["status"] == "posted"
    tree = git(site.remote, "ls-tree", "-r", "--name-only", site.pushed_branch()).splitlines()
    assert "public/writing/mindpattern-2026-11-30.html" not in tree
    assert "public/writing/mindpattern-2026-12-01.html" in tree


def test_story_posts_and_the_list_of_every_issue_are_within_the_contract(site):
    """A morning adds the day's stories, drops the stories of the day that left the week, and rewrites the list."""
    new_story = "writing/stories/2026-12-01-agents-doubled-the-pull-requests.html"
    old_story = "writing/stories/2026-11-24-a-story-that-left-the-week.html"
    site.writes = {
        **NEW_ISSUE,
        "site/pages/writing/issues.html": "every issue through 2026-12-01\n",
        "public/writing/issues.html": "every issue through 2026-12-01\n",
        f"site/pages/{new_story}": "story\n",
        f"public/{new_story}": "story\n",
        f"site/pages/{old_story}": None,
        f"public/{old_story}": None,
    }

    result = post_issue(RUN_DATE, site.reports)

    assert result["status"] == "posted", result["reason"]
    tree = git(site.remote, "ls-tree", "-r", "--name-only", site.pushed_branch()).splitlines()
    assert f"public/{new_story}" in tree and f"site/pages/{new_story}" in tree
    assert "public/writing/issues.html" in tree and "site/pages/writing/issues.html" in tree
    assert f"public/{old_story}" not in tree and f"site/pages/{old_story}" not in tree


def test_a_morning_that_changes_hundreds_of_pages_still_fits_in_a_pull_request_body(site):
    """GitHub refuses a body over 65,536 characters, and the body used to name every path."""
    stories = {
        f"{root}/writing/stories/2026-12-01-{'a-long-story-slug-' * 5}{number:03d}.html": "story\n"
        for root in ("site/pages", "public")
        for number in range(300)
    }
    site.writes = {**NEW_ISSUE, **stories}
    total = len(NEW_ISSUE) + len(stories)

    result = post_issue(RUN_DATE, site.reports)

    assert result["status"] == "posted", result["reason"]
    create = site.said("gh pr create")[0]
    body = create[create.index("--body") + 1]
    assert len(body) < 65536
    assert f"Changed paths ({total}):" in body
    assert f"- and {total - 40} more" in body
    committed = git(site.remote, "diff", "--name-only", "develop", site.pushed_branch()).splitlines()
    assert len(committed) == total


def test_a_day_that_is_already_posted_changes_nothing(site):
    """The idempotency boundary. After the merge lands on develop, a rerun finds no diff."""
    post_issue(RUN_DATE, site.reports)
    merged = site.remote_refs()[site.pushed_branch()]
    git(site.remote, "update-ref", "refs/heads/develop", merged)
    site.calls.clear()
    site.refs_at_start = site.remote_refs()

    result = post_issue(RUN_DATE, site.reports)

    assert result["status"] == "unchanged"
    assert result["success"] is True and result["posted"] is False
    assert result["newest"] == RUN_DATE
    assert result["alert"] is None
    assert not [step for step in site.story() if step.startswith("gh ")], site.story()
    site.assert_nothing_published()


@pytest.mark.parametrize("stray", [
    "public/index.html",
    "public/writing/notes.html",
    "site/pages/writing/mindpattern-2026-12-01.html.bak",
    "public/writing/mindpattern-2026-12-01/index.html",
    "tools/newsletter/refresh.mjs",
    "report.json",
    "public/writing/stories/Agents-Doubled.html",
    "public/writing/stories/ok.html",
    "public/writing/stories/2026-12-01/a-story.html",
    "site/pages/writing/stories/2026-12-01-a-story.html.bak",
    "public/writing/stories.html",
    "public/writing/issues/index.html",
    "site/pages/writing/issues.html.bak",
])
def test_a_path_outside_the_contract_stops_the_run_before_the_commit(site, stray):
    site.writes[stray] = "not part of the contract\n"

    result = post_issue(RUN_DATE, site.reports)

    assert result["success"] is False
    assert stray in result["reason"]
    site.assert_nothing_published()


def test_the_refresh_does_not_see_the_pipelines_keys(site, monkeypatch):
    """The refresh runs the site's code and its npm packages."""
    monkeypatch.setenv("RESEND_API_KEY", "a-secret")

    post_issue(RUN_DATE, site.reports)

    refresh_env = site.envs[site.story().index("node refresh")]
    assert "RESEND_API_KEY" not in refresh_env
    assert refresh_env["HOME"] == os.environ["HOME"]
    assert refresh_env["PATH"].split(os.pathsep)[0] == str(site.bin_dir)


def test_a_file_that_appears_after_the_check_is_not_committed(site):
    """A process the refresh left running can still write into the clone."""
    site.before["git add"] = lambda clone: (clone / "public" / "late.html").write_text("written late\n")

    result = post_issue(RUN_DATE, site.reports)

    assert result["status"] == "posted"
    changed = git(site.remote, "diff", "--name-only", "develop", site.pushed_branch()).splitlines()
    assert sorted(changed) == sorted(NEW_ISSUE)


def test_a_failed_refresh_stops_the_run_before_the_commit(site):
    site.refresh_exit = 3

    result = post_issue(RUN_DATE, site.reports)

    assert result["success"] is False
    assert "exit code 3" in result["reason"] and "the site check found a problem" in result["reason"]
    assert "git status" not in site.story()
    site.assert_nothing_published()


def test_a_refresh_that_writes_no_report_stops_the_run_before_the_commit(site):
    site.report = None

    result = post_issue(RUN_DATE, site.reports)

    assert result["success"] is False
    assert "report" in result["reason"]
    site.assert_nothing_published()


def test_a_dry_run_reports_what_it_would_commit_and_publishes_nothing(site):
    result = post_issue(RUN_DATE, site.reports, dry_run=True)

    assert result["status"] == "dry_run"
    assert result["success"] is True and result["posted"] is False
    assert result["changed"] == sorted(NEW_ISSUE)
    assert TITLE in result["reason"]
    assert not [step for step in site.story() if step.startswith("gh ")], site.story()
    site.assert_nothing_published()


# ── Pull request, checks, merge ──────────────────────────────────────────


def test_develop_is_the_only_base_and_main_is_never_a_target(site):
    post_issue(RUN_DATE, site.reports)

    assert [argv[argv.index("--base") + 1] for argv in site.calls if "--base" in argv] == ["develop", "develop"]
    site.assert_only_develop()


def test_a_base_other_than_develop_is_refused_before_the_pull_request_opens(site, monkeypatch):
    monkeypatch.setattr(company_site, "BASE_BRANCH", "main")

    result = post_issue(RUN_DATE, site.reports)

    assert result["success"] is False
    assert "develop" in result["reason"]
    assert not site.said("gh pr create") and not site.said("gh pr merge")
    assert site.remote_refs()["refs/heads/main"] == site.refs_at_start["refs/heads/main"]


def test_no_command_carries_a_force_flag(site):
    post_issue(RUN_DATE, site.reports)

    assert site.said("git push") and site.said("gh pr merge")
    site.assert_never_forced()


def test_older_newsletter_pull_requests_are_closed_before_the_new_one_opens(site):
    site.open_pulls = [
        {"number": 40, "headRefName": "newsletter/2026-11-30-0a1b2c", "isCrossRepository": False},
        {"number": 41, "headRefName": "feature/new-footer", "isCrossRepository": False},
        {"number": 42, "headRefName": "newsletter/from-a-fork", "isCrossRepository": True},
    ]

    result = post_issue(RUN_DATE, site.reports)

    assert result["status"] == "posted"
    closed = site.said("gh pr close")
    assert [argv[3] for argv in closed] == ["40"]
    assert "newer MindPattern run" in closed[0][closed[0].index("--comment") + 1]
    listing = site.said("gh pr list")[0]
    assert listing[listing.index("--base") + 1] == "develop"
    site.assert_order("git push", "gh pr list", "gh pr close", "gh pr create")


def test_checks_that_have_not_reported_yet_count_as_still_waiting(site):
    site.checks = [NO_CHECKS_YET, NO_CHECKS_YET, checks(Test="pending"), checks(Test="pass")]

    result = post_issue(RUN_DATE, site.reports)

    assert result["status"] == "posted"
    assert len(site.said("gh pr checks")) == 4
    assert site.clock.sleeps == [20, 20, 20]
    assert "--required" in site.said("gh pr checks")[0]


@pytest.mark.parametrize("answers", [
    [checks(Test="pending"), checks(Test="fail")],
    [checks(Test="cancel")],
    [checks(Test="skipping")],
    [checks(Test="pass", Links="fail")],
], ids=["Test fails", "Test is cancelled", "Test is skipped", "another required check fails"])
def test_a_check_that_does_not_pass_leaves_the_pull_request_open(site, answers):
    site.checks = answers

    result = post_issue(RUN_DATE, site.reports)

    assert result["success"] is False and result["posted"] is False
    assert result["pr_url"] == PR_URL
    assert not site.said("gh pr merge")
    assert not site.said("gh pr close")
    assert PR_URL in result["alert"]
    site.assert_only_develop()


@pytest.mark.parametrize("answers", [
    [NO_CHECKS_YET],
    [checks(Test="pending")],
    [checks(Links="pass")],
], ids=["nothing ever reports", "Test never finishes", "Test never appears"])
def test_the_checks_deadline_leaves_the_pull_request_open(site, answers):
    site.checks = answers

    result = post_issue(RUN_DATE, site.reports)

    assert result["success"] is False and result["posted"] is False
    assert result["pr_url"] == PR_URL
    assert "15 minutes" in result["reason"]
    assert not site.said("gh pr merge")
    assert 14 * 60 <= sum(site.clock.sleeps) <= 15 * 60


def test_a_caller_can_shorten_the_wait_for_checks(site):
    site.checks = [checks(Test="pending")]

    result = post_issue(RUN_DATE, site.reports, timing=Timing(checks=60))

    assert "1 minutes" in result["reason"]
    assert sum(site.clock.sleeps) == 60
    assert not site.said("gh pr merge")


def test_a_passing_set_with_a_skipped_optional_check_merges(site):
    site.checks = [checks(Test="pass", Docs="skipping")]

    assert post_issue(RUN_DATE, site.reports)["status"] == "posted"


@pytest.mark.parametrize("view", [
    {"baseRefName": "main", "state": "OPEN"},
    {"baseRefName": "develop", "state": "CLOSED"},
    {"baseRefName": "develop", "state": "OPEN", "headRefName": "newsletter/someone-elses"},
], ids=["retargeted to main", "closed meanwhile", "another branch"])
def test_the_merge_is_refused_unless_the_pull_request_is_ours_open_and_into_develop(site, view):
    site.view = view

    result = post_issue(RUN_DATE, site.reports)

    assert result["success"] is False
    assert result["pr_url"] == PR_URL
    assert not site.said("gh pr merge")


def test_a_failed_merge_is_a_failure_with_the_pull_request_url(site):
    site.exits["merge"] = 1

    result = post_issue(RUN_DATE, site.reports)

    assert result["success"] is False and result["posted"] is False
    assert result["pr_url"] == PR_URL
    assert site.fetched == []


def test_a_preview_that_never_answers_is_a_warning_not_a_failure(site):
    site.statuses = [404]

    result = post_issue(RUN_DATE, site.reports)

    assert result["status"] == "posted" and result["success"] is True
    assert result["live"] is False
    assert "did not show the new issue" in result["warnings"][0]
    assert 7 * 60 <= sum(site.clock.sleeps) <= 8 * 60
    assert result["alert"] is None


def test_the_preview_is_polled_until_it_shows_the_issue(site):
    site.statuses = [404, None, HOME_PAGE, 200]

    result = post_issue(RUN_DATE, site.reports)

    assert result["live"] is True
    assert len(site.fetched) == 4


def test_the_home_page_served_for_a_missing_path_is_not_the_issue(site):
    site.statuses = [HOME_PAGE]

    result = post_issue(RUN_DATE, site.reports)

    assert result["status"] == "posted" and result["success"] is True
    assert result["live"] is False
    assert "did not show the new issue" in result["warnings"][0]


# ── Limits ───────────────────────────────────────────────────────────────


def test_the_overall_deadline_stops_the_run(site):
    site.refresh_seconds = 31 * 60

    result = post_issue(RUN_DATE, site.reports)

    assert result["success"] is False
    assert "overall deadline" in result["reason"]
    site.assert_nothing_published()


def test_a_command_that_times_out_is_a_failure_not_an_exception(site):
    site.raises["git push"] = subprocess.TimeoutExpired

    result = post_issue(RUN_DATE, site.reports)

    assert result["success"] is False
    assert "git push timed out" in result["reason"]
    assert not site.said("gh pr create")


def test_an_unexpected_error_is_a_failure_not_an_exception(site):
    site.raises["git fetch"] = lambda argv, timeout: PermissionError("no access")

    result = post_issue(RUN_DATE, site.reports)

    assert result["success"] is False
    assert "PermissionError" in result["reason"]


def test_gh_is_found_outside_path_the_way_the_scheduled_job_needs(site, tmp_path, monkeypatch):
    """The scheduled job's PATH has no Homebrew directory, so gh comes from a fallback path."""
    post_issue(RUN_DATE, site.reports)
    assert {argv[0] for argv in site.calls if verb(argv).startswith("gh ")} == {str(site.bin_dir / "gh")}

    homebrew = tmp_path / "homebrew"
    homebrew.mkdir()
    shutil.copy(site.bin_dir / "gh", homebrew / "gh")
    monkeypatch.setattr(company_site, "_GH_FALLBACKS", (str(tmp_path / "absent" / "gh"), str(homebrew / "gh")))
    monkeypatch.setattr(company_site.shutil, "which", lambda name: None if name == "gh" else REAL_WHICH(name))
    site.calls.clear()

    post_issue(RUN_DATE, site.reports)

    assert {argv[0] for argv in site.calls if verb(argv).startswith("gh ")} == {str(homebrew / "gh")}


def test_a_missing_gh_is_found_out_before_anything_is_pushed(site, monkeypatch):
    monkeypatch.setattr(company_site, "_GH_FALLBACKS", ())
    monkeypatch.setattr(company_site.shutil, "which", lambda name: None if name == "gh" else REAL_WHICH(name))

    result = post_issue(RUN_DATE, site.reports)

    assert result["success"] is False
    assert "gh is not on PATH" in result["reason"]
    assert site.calls == []


# ── What the operator is told ────────────────────────────────────────────


def test_the_operator_is_told_when_the_site_refused_the_run_date(site):
    site.writes = {}
    site.report.update(newest="2026-11-30", skipped=[{"date": RUN_DATE, "reason": "The issue has no lead story."}])

    result = post_issue(RUN_DATE, site.reports)

    assert result["status"] == "unchanged" and result["success"] is True
    assert result["skipped"] == [{"date": RUN_DATE, "reason": "The issue has no lead story."}]
    alert = result["alert"]
    assert RUN_DATE in alert and "The issue has no lead story." in alert


def test_the_operator_is_told_when_the_newest_issue_is_older_than_the_run(site):
    site.writes = {}
    site.report.update(newest="2026-11-30")

    alert = post_issue(RUN_DATE, site.reports)["alert"]

    assert "2026-11-30" in alert and RUN_DATE in alert


def test_an_older_skipped_issue_is_not_news(site):
    site.report["skipped"] = [{"date": "2026-11-20", "reason": "An old format."}]

    result = post_issue(RUN_DATE, site.reports)

    assert result["status"] == "posted"
    assert result["alert"] is None


def test_skip_reasons_stay_out_of_the_pull_request(site):
    """A skip reason can quote a name the site does not publish."""
    site.report["skipped"] = [{"date": "2026-11-20", "reason": "It names Withheld Co."}]

    post_issue(RUN_DATE, site.reports)

    create = site.said("gh pr create")[0]
    assert "Withheld Co." not in " ".join(create)
    assert "2026-11-20" in create[create.index("--body") + 1]


# ── The hook in the sync phase ───────────────────────────────────────────


@pytest.fixture
def runner():
    from orchestrator.runner import ResearchPipeline

    pipeline = ResearchPipeline.__new__(ResearchPipeline)
    pipeline.user_id = "ramsay"
    pipeline.date_str = RUN_DATE
    pipeline.traces_conn = None
    pipeline.traces_run_id = "run-1"
    pipeline.alerts = []
    pipeline._send_alert = lambda message: pipeline.alerts.append(message) or True
    pipeline._warmup_backfill_snapshot = lambda: None
    return pipeline


@contextmanager
def fly(tmp_path, *, sync=True, restart=True):
    """The Fly half of the sync phase, answered without the network."""
    with (
        patch("orchestrator.runner.PROJECT_ROOT", tmp_path),
        patch("orchestrator.sync.sync_to_fly",
              return_value={"success": sync, "bytes_uploaded": 1, "error": None if sync else "upload failed"}),
        patch("orchestrator.sync.restart_app", return_value={"success": restart}),
        patch("orchestrator.sync.write_synced_marker"),
        patch("orchestrator.sync.warm_public_site", return_value={}),
    ):
        yield


def test_the_sync_phase_posts_after_the_sync_and_the_restart_succeed(site, runner, tmp_path):
    with fly(tmp_path):
        result = runner._phase_sync()

    assert result["success"] is True
    assert result["company_site"]["status"] == "posted"
    assert result["company_site"]["pr_url"] == PR_URL
    assert site.said("node refresh")[0][2] == str(tmp_path / "reports" / "ramsay")
    assert runner.alerts == []
    json.dumps(result)


@pytest.mark.parametrize("sync, restart", [(False, True), (True, False)], ids=["sync failed", "restart failed"])
def test_the_sync_phase_does_not_post_when_fly_is_not_ready(site, runner, tmp_path, sync, restart):
    with fly(tmp_path, sync=sync, restart=restart):
        result = runner._phase_sync()

    assert "company_site" not in result
    assert site.calls == []


def test_a_crash_in_the_step_cannot_fail_the_sync_phase(runner, tmp_path):
    with fly(tmp_path), patch("orchestrator.company_site.post_issue", side_effect=RuntimeError("it broke")):
        result = runner._phase_sync()

    assert result["success"] is True
    assert result["bytes_uploaded"] == 1
    assert result["company_site"]["success"] is False
    assert "it broke" in result["company_site"]["reason"]
    assert len(runner.alerts) == 1 and "it broke" in runner.alerts[0]


def test_a_failed_post_alerts_and_leaves_the_sync_phase_successful(site, runner, tmp_path):
    site.checks = [checks(Test="fail")]

    with fly(tmp_path):
        result = runner._phase_sync()

    assert result["success"] is True
    assert result["company_site"]["success"] is False
    assert len(runner.alerts) == 1 and PR_URL in runner.alerts[0]


def test_the_alert_fires_when_the_run_date_was_skipped(site, runner, tmp_path):
    site.writes = {}
    site.report.update(newest="2026-11-30", skipped=[{"date": RUN_DATE, "reason": "The issue has no lead story."}])

    with fly(tmp_path):
        result = runner._phase_sync()

    assert result["company_site"]["success"] is True
    assert len(runner.alerts) == 1
    assert RUN_DATE in runner.alerts[0] and "The issue has no lead story." in runner.alerts[0]


def test_the_sync_only_retry_runs_the_step_too(site, runner, tmp_path):
    with fly(tmp_path), patch("orchestrator.runner.complete_pipeline_run"):
        exit_code = runner.run_sync_only()

    assert exit_code == 0
    assert site.said("gh pr merge")


def test_the_sync_only_retry_succeeds_even_when_the_post_fails(site, runner, tmp_path):
    site.refresh_exit = 1

    with fly(tmp_path), patch("orchestrator.runner.complete_pipeline_run"):
        exit_code = runner.run_sync_only()

    assert exit_code == 0
    assert len(runner.alerts) == 1


# ── The manual retry command ─────────────────────────────────────────────


def test_the_cli_dry_run_prints_what_it_would_commit(site, capsys):
    exit_code = company_site.main(["--date", RUN_DATE, "--dry-run", "--reports-dir", str(site.reports)])

    printed = json.loads(capsys.readouterr().out)
    assert exit_code == 0
    assert printed["status"] == "dry_run"
    assert printed["changed"] == sorted(NEW_ISSUE)
    assert TITLE in printed["reason"]
    site.assert_nothing_published()


def test_the_cli_posts_and_exits_zero(site, capsys):
    exit_code = company_site.main(["--date", RUN_DATE, "--reports-dir", str(site.reports)])

    assert exit_code == 0
    assert json.loads(capsys.readouterr().out)["pr_url"] == PR_URL


def test_the_cli_says_so_when_the_step_is_off(site, monkeypatch, capsys):
    monkeypatch.delenv("MP_COMPANY_SITE")

    exit_code = company_site.main(["--date", RUN_DATE, "--reports-dir", str(site.reports)])

    assert exit_code == 2
    assert "MP_COMPANY_SITE=on" in capsys.readouterr().err
    assert site.calls == []


def test_the_cli_exits_one_on_failure(site, capsys):
    site.refresh_exit = 1

    assert company_site.main(["--date", RUN_DATE, "--reports-dir", str(site.reports)]) == 1


# ── The preview probe ────────────────────────────────────────────────────


def test_the_preview_probe_reads_the_body_of_a_real_response():
    class Pages(BaseHTTPRequestHandler):
        def do_GET(self):
            here = self.path == "/writing/here.html"
            self.send_response(200 if here else 404)
            self.end_headers()
            self.wfile.write(b"<p>here</p>" if here else b"<p>gone</p>")

        def log_message(self, *args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Pages)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{server.server_port}"
    try:
        assert company_site._page_text(f"{base}/writing/here.html", 5) == "<p>here</p>"
        assert company_site._page_text(f"{base}/writing/missing.html", 5) is None
    finally:
        server.shutdown()
        server.server_close()
    assert company_site._page_text(f"{base}/writing/here.html", 5) is None


def test_a_page_is_the_issue_only_when_its_canonical_link_names_the_path():
    url = "https://preview.example/writing/mindpattern-2026-12-02.html"
    issue = '<link rel="canonical" href="https://example.com/writing/mindpattern-2026-12-02.html">'

    assert company_site._is_the_page(issue, url)
    assert company_site._is_the_page(issue.replace('rel="canonical" ', "").replace(">", ' rel="canonical">'), url)
    assert not company_site._is_the_page('<link rel="canonical" href="https://example.com/">', url)
    assert not company_site._is_the_page(issue.replace("12-02", "12-01"), url)
    assert not company_site._is_the_page('<a href="/writing/mindpattern-2026-12-02.html">next</a>', url)
    assert not company_site._is_the_page(issue.replace("canonical", "next"), url)
    assert not company_site._is_the_page(None, url)
