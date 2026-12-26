# Operate the company site post

The morning run posts each new MindPattern issue to the company site, intrepidrhino.com. `orchestrator/company_site.py` does the work. The sync phase calls it only after the Fly sync and the restart have both succeeded, because the copies on the company site link back to mindpattern.ai.

The step was run by hand once, on 2026-12-01, with the scheduled job's `PATH`. A dry run cloned the site and stopped at the diff check. A real run then opened a pull request, waited for `Test`, squash-merged it and deleted its branch, in about 80 seconds. No run has happened under launchd itself yet, so `gh` reading its sign-in from there is still unproven. If it cannot, the push fails, the step alerts, and nothing else in the run is affected.

Merging this change into `main` turned the step on for scheduled runs, because `run-launchd.sh` pulls `main` before each run and sets `MP_COMPANY_SITE=on`.

## What the step does

1. It checks its switches. It does nothing unless `MP_COMPANY_SITE` is `on`. It does nothing when `MP_DISABLE_OUTBOUND=1`. It refuses to run when `MP_SANDBOX=1`.
2. It opens its own clone of the site's repository and proves that the clone is its own. "The clone" below has the rule.
3. It fetches `develop`, drops anything an earlier run left in the clone, and starts a branch named `newsletter/<date>-<suffix>` from `origin/develop`.
4. It runs the site's command, `node tools/newsletter/refresh.mjs <reports folder> --report <file>`. The command reads `reports/<user>` and never writes to it.
5. It reads `git status`. No change means there is nothing to post, and the run stops here.
6. It checks every changed path against the list the site allows: the Writing page, the issue pages, the page that lists every issue (`writing/issues.html`), and the story pages (`writing/stories/<slug>.html`), each under `site/pages/` and `public/`. A path outside that list stops the run before the commit.
7. It commits, pushes the branch, closes its own older open pull requests into `develop`, and opens a new pull request into `develop`.
8. It waits up to 15 minutes for the required checks. The check named `Test` must report a pass. Then it squash-merges and deletes the branch.
9. It reads `https://preview.intrepidrhino.com/writing/mindpattern-<newest>.html` for up to 8 minutes, until the page names that path in its canonical link. A 200 alone does not count, because the site answers a missing path with its home page.

The step never pushes to `develop` or `main`, never opens a pull request into `main`, and never forces a push. Every command has a timeout, and the whole step stops after 30 minutes.

The sync phase stores the step's result under `company_site` in its own result, and the pipeline log prints it. A failure in the step never fails the sync phase.

`run-launchd.sh` turns the step on for scheduled runs. Every other way to run the pipeline leaves it off.

## Turn the step off

Set `MP_COMPANY_SITE=off` in the environment of the scheduled job. `run-launchd.sh` keeps a value that is already set.

`MP_DISABLE_OUTBOUND=1` also stops the step, along with every other outbound action.

## Retry by hand

Start with a dry run from the repository root. It refreshes, checks the diff, prints the paths it would commit, and pushes nothing.

```sh
MP_COMPANY_SITE=on .venv/bin/python3 -m orchestrator.company_site --date 2026-12-01 --dry-run
```

Then run the same command without `--dry-run`.

The command prints the result as JSON. The exit code tells you what happened.

- `0` means the issue is posted, or the site already had it.
- `1` means the step failed. `reason` says why.
- `2` means nothing ran, because `MP_COMPANY_SITE` is not `on` or outbound is disabled.

A retry is safe to repeat. A day that is already on `develop` produces no diff, so the run stops before the commit. The step keeps no receipt, because the site's repository is the record of what was posted.

The scheduled job does not retry a failed post. It skips the day once the delivery marker and the sync marker exist, so a failed post waits for this command.

`--user` picks the reports folder `reports/<user>`, and the default is `ramsay`. `--reports-dir` names a folder directly.

## The clone

The step works in `~/.mindpattern/company-site/intrepidrhino.com`. `MP_COMPANY_SITE_DIR` moves the clone. The site's repository is private and this one is public, so the code does not hold its URL. The step reads the URL from `~/.mindpattern/company-site/repo-url`, a one-line file on the machine that runs it. `MP_COMPANY_SITE_REPO` overrides the file. With neither, the step fails and says so.

On first use, the step clones the repository and writes a marker file at `.git/mindpattern-company-site`. On every later use, it refuses the directory unless the marker is there and `git remote get-url origin` equals the configured URL. Only then does it run `git fetch`, `git reset --hard`, `git clean -fd`, and `git checkout -B` there. Do not keep work in the clone.

To start fresh, delete the clone directory. The next run clones again.

The step holds a lock on the marker file while it works. A second run that starts in that time fails with "Another company site post is using the clone."

The step finds `node` on `PATH`, then at `~/.local/node/bin/node`, `/usr/local/bin/node`, and `/opt/homebrew/bin/node`. It finds `gh` on `PATH`, then at `/opt/homebrew/bin/gh` and `/usr/local/bin/gh`. `gh` must be signed in to an account that can push to the site's repository and merge into `develop`.

## What the alerts mean

The step alerts the operator's Slack channel in the cases below. A clean post, and a day with nothing to post, send no alert.

**The company site post for a date failed.** The alert carries the reason. These are the common ones.

- "Refusing to touch" names a clone directory that the step does not own. Move the directory away, or point `MP_COMPANY_SITE_DIR` at another path.
- "The site refresh failed" means the site's command exited with an error, and the step committed nothing. Run the command in a checkout of the site to read its full output.
- "The site refresh changed paths outside its contract" lists the paths. The fix belongs in the site's repository.
- "A required check did not pass" and "The required checks did not finish in 15 minutes" leave the pull request open, and the alert gives its URL. Read the checks there. Merge the pull request yourself once they pass, or retry. A retry closes the open pull request and opens a new one.
- "gh pr merge failed" and "gh pr merge timed out" need a look at the pull request, because GitHub can finish a merge after `gh` gives up. A retry reports `unchanged` when the merge did land.

**The company site refused the issue for the run's date.** The site's command skipped the issue, and the alert quotes the site's reason. Nothing is wrong with the step. The issue goes up after the issue or the site's rule changes and someone retries.

**The newest issue on the company site is older than the run's date.** The site has no issue for the run's date, and it did not list the issue as skipped. Check that `reports/<user>/<date>.md` exists. "The company site has no MindPattern issue" is the same case with no issue at all.

**The company site post for a date crashed.** The hook in the sync phase caught an error that the step did not handle. The pipeline log has the traceback.

The result can also carry a warning without an alert. "did not show the new issue in time" means the merge succeeded and the preview did not serve the page within 8 minutes. Look at the preview deploy in the site's repository.

## Known limits

- A run that dies between the push and the pull request leaves a `newsletter/` branch on GitHub with no pull request. The next run uses a new branch name and does not delete the old one.
- The step closes an older pull request and leaves its branch on GitHub.
- Each run leaves one local branch in the clone. Deleting the clone removes them all.
- A refresh that times out is killed. A process that the refresh started can outlive it.
