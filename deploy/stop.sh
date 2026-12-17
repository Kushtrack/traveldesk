#!/usr/bin/env bash
# Stop the Travel Desk service (only the process in run/app.pid, which this folder started).
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd -P)"
if systemctl --user -q is-enabled td-service.service 2>/dev/null; then systemctl --user stop td-service.service; echo stopped; exit 0; fi   # systemd since 17 Dec 2026
PID="$(cat "$ROOT/run/app.pid" 2>/dev/null || true)"
[ -n "$PID" ] && kill -0 "$PID" 2>/dev/null || { echo "not running"; rm -f "$ROOT/run/app.pid"; exit 0; }
[ "$(readlink "/proc/$PID/cwd" 2>/dev/null || true)" = "$ROOT" ] || { echo "pid $PID is not ours (cwd differs): leaving it alone" >&2; exit 1; }
kill "$PID"
for _ in $(seq 1 20); do kill -0 "$PID" 2>/dev/null || break; sleep 0.5; done
kill -0 "$PID" 2>/dev/null && kill -9 "$PID"
rm -f "$ROOT/run/app.pid"
echo "stopped"
