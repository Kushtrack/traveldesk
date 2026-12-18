#!/usr/bin/env bash
# Every minute from cron. (1) A log past 100 MB is rotated (3 kept). (2) Restart if the process is gone or stops answering /health, unless
# run/paused exists, with a backoff: after 5 restarts in 30 minutes the next waits 15 minutes (a crash loop must not eat the shared box).
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd -P)"
mkdir -p "$ROOT/run" "$ROOT/logs"
for f in "$ROOT"/logs/*.log; do
  [ -f "$f" ] || continue
  if [ "$(stat -c %s "$f")" -gt 104857600 ]; then
    rm -f "$f.3"; [ -f "$f.2" ] && mv "$f.2" "$f.3"; [ -f "$f.1" ] && mv "$f.1" "$f.2"; mv "$f" "$f.1"; : > "$f"
    echo "$(date -Is) rotated $f"
  fi
done
[ -f "$ROOT/run/paused" ] && exit 0
restart_allowed() {
  local log="$ROOT/run/restarts" now recent last
  now=$(date +%s); touch "$log"
  recent=$(awk -v t=$((now - 1800)) '$1 > t' "$log" | wc -l)
  last=$(tail -n 1 "$log" | cut -d' ' -f1); last=${last:-0}
  if [ "$recent" -ge 5 ] && [ $((now - last)) -lt 900 ]; then
    echo "$(date -Is) $recent restarts in 30 min: waiting before the next"; return 1
  fi
  echo "$now" >> "$log"; tail -n 50 "$log" > "$log.tmp" && mv "$log.tmp" "$log"
}
# The WhatsApp process (traveldesk/wa), once it has been started (run/wa.enabled): same rules, port 17901.
if [ -f "$ROOT/run/wa.enabled" ]; then
  WPID="$ROOT/run/wa.pid"
  WCODE="$(curl -s -o /dev/null -w '%{http_code}' -m 10 "http://127.0.0.1:${TD_WA_PORT:-17901}/health")"
  if [ ! -f "$WPID" ] || ! kill -0 "$(cat "$WPID")" 2>/dev/null || [ "$WCODE" != "200" ]; then
    if restart_allowed; then
      echo "$(date -Is) whatsapp process down ($WCODE), restarting"
      "$ROOT/deploy/wa_stop.sh"; "$ROOT/deploy/wa_start.sh"
    fi
  fi
fi
PIDFILE="$ROOT/run/app.pid"
if [ ! -f "$PIDFILE" ] || ! kill -0 "$(cat "$PIDFILE")" 2>/dev/null; then
  restart_allowed || exit 0
  echo "$(date -Is) travel desk is down, starting"
  "$ROOT/deploy/start.sh"; exit 0
fi
CODE="$(curl -s -o /dev/null -w '%{http_code}' -m 10 "http://127.0.0.1:${TD_PORT:-17900}/health")"
if [ "$CODE" != "200" ]; then
  restart_allowed || exit 0
  echo "$(date -Is) travel desk not answering ($CODE), restarting"
  "$ROOT/deploy/stop.sh"; "$ROOT/deploy/start.sh"
fi
# A decision a person made on WhatsApp that the ERP has not accepted for 15+ minutes: say so in the log, once an hour (nothing restarts for this).
if [ "$(date +%M)" = "07" ]; then
  CB="$(curl -s -m 10 "http://127.0.0.1:${TD_PORT:-17900}/health/callbacks")"
  case "$CB" in *'"ok"'*) ;; *) echo "$(date -Is) DECISIONS NOT DELIVERED TO THE ERP: $CB";; esac
fi
