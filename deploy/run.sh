#!/usr/bin/env bash
# One Travel Desk process in the foreground, for its systemd user unit (17 Dec 2026):
#   deploy/run.sh service   td-service.service: traveldesk.app on 127.0.0.1:17900
#   deploy/run.sh wa        td-wa.service: the number's WhatsApp process, traveldesk.wa.app on 127.0.0.1:17901
# The same checks and command lines as start.sh / wa_start.sh; systemd applies nice 5 and the address-space ceilings.
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd -P)"
cd "$ROOT"
mkdir -p logs run media
[ -f .env ] || { echo "refusing: .env missing" >&2; exit 2; }
export MALLOC_ARENA_MAX=2 PYTHONUNBUFFERED=1
case "${1:-}" in
  service)
    grep -q '^TD_TOKEN=.\+' .env || { echo "refusing: TD_TOKEN missing in .env" >&2; exit 2; }
    echo $$ > run/app.pid
    exec "$ROOT/.venv/bin/uvicorn" traveldesk.app:app --host 127.0.0.1 --port "${TD_PORT:-17900}" --workers 1 \
      --limit-concurrency 24 --timeout-keep-alive 5 --no-access-log --env-file "$ROOT/.env" ;;
  wa)
    for k in TD_TOKEN TD_WA_TOKEN TD_WA_PHONE_NUMBER_ID TD_WA_APP_SECRET TD_WA_VERIFY_TOKEN; do
      grep -q "^$k=.\+" .env || { echo "refusing: $k missing in .env" >&2; exit 2; }
    done
    echo $$ > run/wa.pid
    exec "$ROOT/.venv/bin/uvicorn" traveldesk.wa.app:app --host 127.0.0.1 --port "${TD_WA_PORT:-17901}" --workers 1 \
      --limit-concurrency 24 --timeout-keep-alive 5 --no-access-log --env-file "$ROOT/.env" ;;
  *) echo "usage: $0 service|wa" >&2; exit 2 ;;
esac
