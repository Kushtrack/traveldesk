#!/usr/bin/env bash
# Stop the WhatsApp process (only the one in run/wa.pid). --off also tells the watchdog to leave it stopped.
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd -P)"
[ "${1:-}" = "--off" ] && rm -f "$ROOT/run/wa.enabled"
if systemctl --user -q is-enabled td-service.service 2>/dev/null; then   # systemd since 17 Dec 2026; --off also disables the unit
  if [ "${1:-}" = "--off" ]; then systemctl --user disable --now td-wa.service; else systemctl --user stop td-wa.service; fi
  echo stopped; exit 0
fi
PID="$(cat "$ROOT/run/wa.pid" 2>/dev/null || true)"
[ -n "$PID" ] && kill -0 "$PID" 2>/dev/null || { echo "not running"; rm -f "$ROOT/run/wa.pid"; exit 0; }
[ "$(readlink "/proc/$PID/cwd" 2>/dev/null || true)" = "$ROOT" ] || { echo "pid $PID is not ours: leaving it alone" >&2; exit 1; }
kill "$PID"
for _ in $(seq 1 20); do kill -0 "$PID" 2>/dev/null || break; sleep 0.5; done
kill -0 "$PID" 2>/dev/null && kill -9 "$PID"
rm -f "$ROOT/run/wa.pid"
echo "stopped"
