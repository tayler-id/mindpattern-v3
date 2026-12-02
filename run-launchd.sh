#!/bin/bash
# Wrapper for launchd — runs the pipeline with concurrency guard.
#
# Idempotent: checks if today's run already completed before starting.
# Safe to trigger on schedule AND on wake — won't double-run.

cd /Users/taylerramsay/Projects/mindpattern-v3

TODAY=$(date +%Y-%m-%d)
LOCK="/tmp/mindpattern-pipeline.lock"
MARKER_DIR="${MP_RAN_MARKER_DIR:-/tmp}"
MARKER="${MARKER_DIR}/mindpattern-ran-${TODAY}"
SYNC_MARKER="${MARKER_DIR}/mindpattern-synced-${TODAY}"
LOGFILE="reports/launchd-decisions.log"

log() {
    echo "$(date '+%Y-%m-%d %H:%M:%S') $1" >> "$LOGFILE"
    echo "$(date '+%H:%M:%S') $1"
}

log "=== Launchd triggered ==="
log "Date: $TODAY"
log "User: $(whoami)"
log "Mac awake since: $(sysctl -n kern.waketime 2>/dev/null || echo unknown)"
log "Lock file: $([ -f "$LOCK" ] && echo "EXISTS (pid=$(cat "$LOCK" 2>/dev/null))" || echo "none")"
log "Delivery marker: $([ -f "$MARKER" ] && echo "EXISTS" || echo "none")"
log "Sync marker: $([ -f "$SYNC_MARKER" ] && echo "EXISTS" || echo "none")"

# Skip only when delivery and Fly sync both completed today.
if [ -f "$MARKER" ] && [ -f "$SYNC_MARKER" ]; then
    log "SKIP: Pipeline already delivered and synced today ($TODAY)"
    exit 0
fi

# Delivered but not synced: retry ONLY the sync. A full rerun here redoes
# research + synthesis, doubling the day's findings and rewriting the
# published issue (2026-07-14: a sync upload flake caused exactly that).
SYNC_ONLY=0
if [ -f "$MARKER" ] && [ ! -f "$SYNC_MARKER" ]; then
    log "Delivery marker exists but sync marker is missing — retrying sync only"
    SYNC_ONLY=1
fi

# Only run between 5 AM and 10 AM (prevents midnight/late-night triggers).
# Exception: a run the pipeline held (Claude usage limit, Cloudflare block)
# leaves a retry-after marker holding the time to try again (epoch seconds).
# Until then every slot skips; after it, one slot resumes the run at any hour
# that day and removes the marker (2026-10-13: the limit hit at 1:43 PM and a
# fallback brief went out instead of waiting for the 3:20 PM reset).
HOUR=$(date +%H)
RETRY_MARKER="${MARKER_DIR}/mindpattern-retry-after-${TODAY}"
if [ -f "$RETRY_MARKER" ]; then
    RETRY_AT=$(tr -cd '0-9' < "$RETRY_MARKER")
    if [ "$(date +%s)" -lt "${RETRY_AT:-0}" ]; then
        log "SKIP: Run on hold until $(date -r "$RETRY_AT" +%H:%M)"
        exit 0
    fi
    log "Hold time has passed; resuming the held run"
    rm -f "$RETRY_MARKER"
elif [ "$HOUR" -lt 5 ] || [ "$HOUR" -ge 10 ]; then
    log "SKIP: Outside run window (hour=$HOUR, allowed=05-09)"
    exit 0
fi

# A slot that fires in a dark wake on battery gets about two seconds before the
# Mac sleeps again, and caffeinate -s only holds on AC power. Runs started that
# way on 2026-09-28 and 09-29 crawled for 14 hours through DNS failures and
# spent every retry. Skip them and let the next slot try.
if ! pmset -g ps | grep -q "'AC Power'" && ! pmset -g systemstate | grep -q Graphics; then
    log "SKIP: Dark wake on battery, the Mac is about to sleep again"
    exit 0
fi
if ! curl -sS -m 10 -o /dev/null https://api.anthropic.com 2>/dev/null; then
    log "SKIP: api.anthropic.com unreachable, next slot retries"
    exit 0
fi

# Atomic lock acquisition via mkdir (atomic on all POSIX systems)
LOCK_DIR="${LOCK}.d"
if ! mkdir "$LOCK_DIR" 2>/dev/null; then
    # Lock dir exists — check if the owning process is still alive
    LOCK_PID=$(cat "$LOCK" 2>/dev/null)
    if [ -n "$LOCK_PID" ] && kill -0 "$LOCK_PID" 2>/dev/null; then
        log "SKIP: Pipeline is running (pid=$LOCK_PID)"
        exit 0
    else
        log "WARN: Stale lock (pid=$LOCK_PID not running), reclaiming"
        rm -f "$LOCK"
        rmdir "$LOCK_DIR" 2>/dev/null
        if ! mkdir "$LOCK_DIR" 2>/dev/null; then
            log "SKIP: Lost lock race after stale cleanup"
            exit 0
        fi
    fi
fi

log "START: Beginning pipeline for $TODAY"

# Write lock with our PID
echo "$$" > "$LOCK"

# Pull latest code from main before running
BRANCH=$(git branch --show-current 2>/dev/null)
if [ "$BRANCH" = "main" ]; then
    log "Pulling latest main..."
    git pull origin main --ff-only >> "$LOGFILE" 2>&1 || log "WARN: git pull failed — running with local code"
else
    log "WARN: Not on main branch ($BRANCH) — skipping pull"
fi

# Keep Mac awake during run
caffeinate -i -s -w "$$" &
CAFF_PID=$!

RUN_ARGS=()
if [ "${MP_LAUNCHD_SKIP_SOCIAL:-1}" = "1" ]; then
    RUN_ARGS+=(--skip-social)
fi
if [ "$SYNC_ONLY" = "1" ]; then
    RUN_ARGS+=(--sync-only)
fi

# Rabbit Hole site stories are written by the live writer agent in the house
# voice (fails closed to deterministic copy). MP_SITE_STORY_WRITER=off to disable.
export MP_SITE_STORY_WRITER="${MP_SITE_STORY_WRITER:-claude}"

# Scheduled runs also post each new issue to the company site after the Fly
# sync (orchestrator/company_site.py). MP_COMPANY_SITE=off to disable.
export MP_COMPANY_SITE="${MP_COMPANY_SITE:-on}"

/Users/taylerramsay/Projects/mindpattern-v3/.venv/bin/python3 run.py "${RUN_ARGS[@]}" "$@"
EXIT_CODE=$?

# NOTE: the ran-marker is NOT touched here. The deliver phase writes
# "$MARKER" only when the newsletter is confirmed delivered, so a crash or a
# send failure leaves it absent and the next hourly window (08-11) retries.
# Before this (2026-06-13) the marker was set even on instant startup crash,
# turning a one-second bug into an all-day outage. Receipts make retries safe.
if [ -f "$MARKER" ] && [ -f "$SYNC_MARKER" ]; then
    log "Newsletter delivered and synced — $TODAY marked done"
elif [ -f "$MARKER" ]; then
    log "WARN: newsletter delivered but sync marker missing (exit=$EXIT_CODE) — backup window will retry"
else
    log "WARN: no delivery this run (exit=$EXIT_CODE) — backup window will retry"
fi

# Clean up
rm -f "$LOCK"
rmdir "$LOCK_DIR" 2>/dev/null
kill "$CAFF_PID" 2>/dev/null

log "DONE: Pipeline finished with exit code $EXIT_CODE"
exit $EXIT_CODE
