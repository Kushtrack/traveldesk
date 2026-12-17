#!/usr/bin/env bash
# Start the Travel Desk number's WhatsApp process (traveldesk/wa): ONE uvicorn, loopback only (127.0.0.1:17901), next to the service.
# Bounded like the service: nice 5, a 1.5 GB address-space ceiling, at most 24 requests at once.
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd -P)"
cd "$ROOT"
mkdir -p logs run media
# Since 17 Dec 2026 a systemd user unit runs it (deploy/systemd/td-wa.service): once enabled, start/stop are systemd's.
if systemctl --user -q is-enabled td-service.service 2>/dev/null; then
  systemctl --user enable --now td-wa.service; touch "$ROOT/run/wa.enabled"; echo "started by systemd (td-wa.service)"; exit 0
fi
PORT="${TD_WA_PORT:-17901}"
[ -f .env ] || { echo "refusing: .env missing" >&2; exit 2; }
for k in TD_TOKEN TD_WA_TOKEN TD_WA_PHONE_NUMBER_ID TD_WA_APP_SECRET TD_WA_VERIFY_TOKEN; do
  grep -q "^$k=.\+" .env || { echo "refusing: $k missing in .env" >&2; exit 2; }
done
if [ -f run/wa.pid ] && kill -0 "$(cat run/wa.pid)" 2>/dev/null; then echo "already running (pid $(cat run/wa.pid))"; exit 0; fi
exec 9> run/wa_start.lock
flock -w 30 9 || { echo "another start is running" >&2; exit 1; }
if ss -tlnH 2>/dev/null | awk '{print $4}' | grep -q "^127.0.0.1:$PORT$"; then echo "port $PORT is already taken: not starting" >&2; exit 3; fi
export MALLOC_ARENA_MAX=2 PYTHONUNBUFFERED=1
( ulimit -v 1500000; exec nice -n 5 nohup "$ROOT/.venv/bin/uvicorn" traveldesk.wa.app:app --host 127.0.0.1 --port "$PORT" --workers 1 \
  --limit-concurrency 24 --timeout-keep-alive 5 --no-access-log --env-file "$ROOT/.env" \
  >> "$ROOT/logs/wa_app.log" 2>&1 9>&- < /dev/null ) &
echo $! > "$ROOT/run/wa.pid"
touch "$ROOT/run/wa.enabled"
echo "started pid $(cat "$ROOT/run/wa.pid") on 127.0.0.1:$PORT"
