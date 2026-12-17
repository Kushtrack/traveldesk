#!/usr/bin/env bash
# Start the Travel Desk service on aterp: ONE uvicorn process, loopback only (127.0.0.1:17900), behind nginx at copilot.xswift.biz/traveldesk/.
# Bounded on the shared box (INFRA.md section 8): nice 5, a 3 GB address-space ceiling, at most 24 requests at once, stdin from /dev/null.
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd -P)"
cd "$ROOT"
mkdir -p logs run
# Since 17 Dec 2026 a systemd user unit runs it (deploy/systemd/td-service.service): once enabled, start/stop are systemd's.
if systemctl --user -q is-enabled td-service.service 2>/dev/null; then
  systemctl --user start td-service.service; echo "started by systemd (td-service.service)"; exit 0
fi
PORT="${TD_PORT:-17900}"
[ -f .env ] || { echo "refusing: .env missing (run deploy/make_env.sh)" >&2; exit 2; }
grep -q '^TD_TOKEN=.\+' .env || { echo "refusing: TD_TOKEN missing in .env" >&2; exit 2; }
if [ -f run/app.pid ] && kill -0 "$(cat run/app.pid)" 2>/dev/null; then
  echo "already running (pid $(cat run/app.pid))"; exit 0
fi
# the watchdog and a hand restart can both get here in the same second: one start at a time
exec 9> run/start.lock
flock -w 30 9 || { echo "another start is running" >&2; exit 1; }
if ss -tlnH 2>/dev/null | awk '{print $4}' | grep -q "^127.0.0.1:$PORT$"; then
  echo "port $PORT is already taken by something else: not starting" >&2; exit 3
fi
export MALLOC_ARENA_MAX=2 PYTHONUNBUFFERED=1
( ulimit -v 3000000; exec nice -n 5 nohup "$ROOT/.venv/bin/uvicorn" traveldesk.app:app --host 127.0.0.1 --port "$PORT" --workers 1 \
  --limit-concurrency 24 --timeout-keep-alive 5 --no-access-log --env-file "$ROOT/.env" \
  >> "$ROOT/logs/app.log" 2>&1 9>&- < /dev/null ) &
echo $! > "$ROOT/run/app.pid"
echo "started pid $(cat "$ROOT/run/app.pid") on 127.0.0.1:$PORT"
