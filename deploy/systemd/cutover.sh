#!/usr/bin/env bash
# Move the running Travel Desk service and its WhatsApp process from cron's start scripts to their systemd user units
# (17 Dec 2026). Once, on aterp:  bash ~/traveldesk/deploy/systemd/cutover.sh
# Refuses without linger. Each process: stopped and its unit started at once (a few seconds without answers; WhatsApp retries
# webhooks), health checked; a unit that does not answer in 60 s is disabled and the process started the old way again.
# The WhatsApp unit is switched only if run/wa.enabled exists (as the watchdog does).
set -euo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)"
ROOT="$HOME/traveldesk"
log() { echo "$(date -Is) $*"; }
up() { c=$(curl -s -m 5 -o /dev/null -w '%{http_code}' "http://127.0.0.1:$1/" 2>/dev/null || echo 000); [ "$c" != 000 ] && [ "$c" -lt 500 ]; }

[ "$(loginctl show-user "$USER" -p Linger --value 2>/dev/null)" = yes ] || { echo "linger is off"; exit 2; }
mkdir -p "$HOME/.config/systemd/user"
install -m 644 "$HERE/td-service.service" "$HERE/td-wa.service" "$HOME/.config/systemd/user/"
systemctl --user daemon-reload
touch "$ROOT/run/paused"
trap 'rm -f "$ROOT/run/paused"' EXIT
switch() {        # unit port stop-script start-script
  if systemctl --user -q is-active "$1"; then log "$1 already under systemd"; return 0; fi
  up "$2" || { log "$1: port $2 not answering now: not switching it"; return 1; }
  "$ROOT/deploy/$3"
  systemctl --user enable --now "$1"
  for i in $(seq 1 60); do up "$2" && break; sleep 1; done
  if up "$2"; then log "$1: systemd active, pid $(systemctl --user show -p MainPID --value "$1"), answering after ${i}s"
  else log "$1 did not answer in 60 s: back to the old way"; systemctl --user disable --now "$1" || true; "$ROOT/deploy/$4"; return 1; fi
}
# WhatsApp first (its stop/start scripts hand over once td-service is enabled), then the service
if [ -f "$ROOT/run/wa.enabled" ]; then switch td-wa.service 17901 wa_stop.sh wa_start.sh; fi
switch td-service.service 17900 stop.sh start.sh
