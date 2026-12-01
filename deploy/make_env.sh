#!/usr/bin/env bash
# Make ~/traveldesk/.env (mode 600) without printing any value. Refuses to overwrite.
#   TD_TOKEN                the shared secret the WhatsApp process sends (random, made here)
#   TD_DB_URL               the existing `insights` database (our login), schema `travel`: copied from Insights' .env by name
#   PRIME_DIRECTORY_TOKEN   Prime's people-list key: copied from Meeting Notes' .env by name (the same list it refreshes daily)
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd -P)"
cd "$ROOT"
[ -e .env ] && { echo ".env already exists: not touching it" >&2; exit 1; }
pick() { grep -E "^($2)=" "$1" 2>/dev/null | head -1 | cut -d= -f2- | sed -e 's/^"//' -e 's/"$//' -e "s/^'//" -e "s/'$//"; }
DB="$(pick "$HOME/observ/.env" INSIGHTS_PG_URL)"
PRIME="$(pick "$HOME/meeting_notes/backend/.env" 'PRIME_DIRECTORY_TOKEN|PRIME_TASK_TOKEN')"
[ -n "$DB" ] || { echo "INSIGHTS_PG_URL not found" >&2; exit 2; }
[ -n "$PRIME" ] || { echo "Prime directory key not found" >&2; exit 2; }
TOKEN="$(python3 -c 'import secrets; print(secrets.token_urlsafe(36))')"
umask 177
{
  echo "TD_TOKEN=$TOKEN"
  echo "TD_DB_URL=$DB"
  echo "PRIME_DIRECTORY_TOKEN=$PRIME"
  echo "TD_MIN_APPROVER_GRADE=S-3"
} > .env
chmod 600 .env
echo ".env written (4 keys, mode $(stat -c %a .env)); token kept only in .env"
