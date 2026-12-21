#!/bin/bash
# Fly.io entrypoint: run the dashboard API and the Slack bot in the same
# machine. tini is PID 1 (Dockerfile ENTRYPOINT) and forwards SIGTERM here;
# the trap passes it to both children so the bot's graceful shutdown runs.
# The dashboard is the website's backend, so only its death exits nonzero and
# makes Fly restart the machine. A dead bot is restarted here, by itself.
set -m

# PII config lives on the volume, not in the image (M0 task 9).
ln -sf /data/social-config.json /app/social-config.json
ln -sf /data/users.json /app/users.json

# Slack allows about one new Socket Mode connection a minute.
BOT_RESTART_SECONDS="${MP_BOT_RESTART_SECONDS:-60}"

run_bot() {
    local child
    trap 'kill -TERM "$child" 2>/dev/null; wait "$child"; exit 0' TERM INT
    while true; do
        python3 -m slack_bot &
        child=$!
        wait "$child"
        echo "start.sh: slack bot exited with $?, restarting it in ${BOT_RESTART_SECONDS}s" >&2
        sleep "$BOT_RESTART_SECONDS" &
        child=$!
        wait "$child"
    done
}

python3 -m uvicorn dashboard.app:app --host 0.0.0.0 --port 8080 &
UVICORN_PID=$!
run_bot &
BOT_PID=$!

graceful() {
    kill -TERM "$UVICORN_PID" "$BOT_PID" 2>/dev/null
    wait
    exit 0
}
trap graceful TERM INT

wait "$UVICORN_PID"
echo "start.sh: dashboard exited with $?, stopping the machine" >&2
kill -TERM "$BOT_PID" 2>/dev/null
exit 1
