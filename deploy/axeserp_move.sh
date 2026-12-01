#!/usr/bin/env bash
# Move Travel Desk's tables from insights.travel to axeserp.travel (1 Dec 2026). Step 2 of 2, after axeserp_setup.sh.
# No sudo. Reads insights.travel (about 1 MB, 17 tables), writes only into axeserp.travel as travel_desk.
#   1. pause the watchdog, stop the service (Travel Desk is in test mode: only Kushal's number can reach it)
#   2. copy schema + rows (pg_dump of schema travel only, no owners, no grants), sequences included
#   3. compare row counts of every table, both sides; any difference = switch back, nothing changed in the service
#   4. TD_DB_URL now points at axeserp (the old value is kept as TD_DB_URL_INSIGHTS), start, check /health
# insights.travel is left as it was. Dropping it is a separate step after a week, with Kushal's yes.
# Back:  bash ~/traveldesk/deploy/axeserp_move.sh --back   (TD_DB_URL returns to insights, restart)
# Run:   bash ~/traveldesk/deploy/axeserp_move.sh
set -euo pipefail
ROOT=/home/kushal/traveldesk
ENV="$ROOT/.env"
get() { grep "^$1=" "$ENV" | tail -n 1 | cut -d= -f2-; }
setv() {  # replace or add KEY=VALUE in .env (value never printed)
  local k="$1" v="$2" tmp; tmp="$(mktemp "$ENV.XXXX")"
  grep -v "^$k=" "$ENV" > "$tmp" || true; printf '%s=%s\n' "$k" "$v" >> "$tmp"; chmod 600 "$tmp"; mv "$tmp" "$ENV"
}
restart() {
  "$ROOT/deploy/stop.sh"; "$ROOT/deploy/start.sh"
  for _ in $(seq 1 30); do
    [ "$(curl -s -o /dev/null -w '%{http_code}' -m 5 http://127.0.0.1:${TD_PORT:-17900}/health)" = "200" ] && return 0; sleep 1
  done
  return 1
}
cp -p "$ENV" "$ENV.bak.$(date +%Y%m%d%H%M%S)"
if [ "${1:-}" = "--back" ]; then
  OLD="$(get TD_DB_URL_INSIGHTS)"; [ -n "$OLD" ] || { echo "no TD_DB_URL_INSIGHTS: nothing to go back to"; exit 1; }
  setv TD_DB_URL "$OLD"; restart && echo "back on insights.travel, healthy" || echo "back on insights.travel, but /health did not answer 200"
  exit 0
fi
SRC="$(get TD_DB_URL)"; DST="$(get TD_AXESERP_URL)"
[ -n "$DST" ] || { echo "TD_AXESERP_URL missing: run axeserp_setup.sh (sudo) first"; exit 1; }
case "$SRC" in *"/axeserp"*) echo "TD_DB_URL already points at axeserp: nothing done"; exit 0;; esac
n=$(psql -X -At "$DST" -c "SELECT count(*) FROM pg_tables WHERE schemaname = 'travel'")
[ "$n" = "0" ] || { echo "axeserp.travel already has $n tables: nothing done"; exit 1; }
counts() { psql -X -At "$1" -c "SELECT string_agg(t || '=' || n, ' ' ORDER BY t) FROM (SELECT relname t, (xpath('/row/c/text()', query_to_xml(format('select count(*) c from travel.%I', relname), false, true, '')))[1]::text n FROM pg_class WHERE relnamespace = 'travel'::regnamespace AND relkind = 'r') x"; }

touch "$ROOT/run/paused"; trap 'rm -f "$ROOT/run/paused"' EXIT
"$ROOT/deploy/stop.sh"
DUMP="$(mktemp /tmp/td_travel.XXXX.sql)"; trap 'rm -f "$ROOT/run/paused" "$DUMP"' EXIT
timeout 120 pg_dump "$SRC" --schema=travel --no-owner --no-privileges > "$DUMP"
sed -i '/^CREATE SCHEMA travel;$/d' "$DUMP"
if ! timeout 120 psql -X -q -v ON_ERROR_STOP=1 --single-transaction "$DST" -f "$DUMP" >/dev/null; then
  echo "copy failed (one transaction: nothing kept in axeserp). Starting the service on insights again."
  "$ROOT/deploy/start.sh"; exit 1
fi
A="$(counts "$SRC")"; B="$(counts "$DST")"
echo "insights: $A"; echo "axeserp:  $B"
if [ "$A" != "$B" ]; then echo "row counts differ: not switching. Starting on insights again."; "$ROOT/deploy/start.sh"; exit 1; fi
setv TD_DB_URL_INSIGHTS "$SRC"
setv TD_DB_URL "$DST"
if restart; then echo "done: Travel Desk now runs on axeserp.travel, healthy. insights.travel untouched."; echo "NEXT: the aterp migration kit (~/migrate) must now also dump database axeserp (tell Kushal / the master session)."
else echo "started on axeserp but /health did not answer 200: run  bash $0 --back"; exit 1; fi
