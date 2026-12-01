#!/usr/bin/env bash
# Travel Desk's own place in the axeserp database on aterp (1 Dec 2026). Step 1 of 2; step 2 is axeserp_move.sh.
# Adds only: login "travel_desk" (at most 3 connections, session timeouts as role settings, may connect to axeserp and
# nothing else) and an empty schema "travel" inside axeserp, owned by that login. Touches nothing else: no server
# setting is changed, nothing is restarted, no other schema, table or role in axeserp (or anywhere) is read or altered.
# The password is made here and written straight into Travel Desk's own settings file as TD_AXESERP_URL; it is never
# shown. The service keeps using its current database until axeserp_move.sh switches it.
# Run once:   sudo bash ~/traveldesk/deploy/axeserp_setup.sh
set -euo pipefail
ENV=/home/kushal/traveldesk/.env
DB=axeserp
[ "$(id -u)" = "0" ] || { echo "run with sudo"; exit 1; }
[ -f "$ENV" ] || { echo "no $ENV"; exit 1; }
if grep -q '^TD_AXESERP_URL=' "$ENV"; then echo "TD_AXESERP_URL is already in $ENV: nothing done"; exit 0; fi
q() { sudo -u postgres psql -X -At -v ON_ERROR_STOP=1 -d "$1" -c "$2"; }
[ -n "$(q postgres "SELECT 1 FROM pg_database WHERE datname = '$DB'")" ] || { echo "no database $DB: nothing done"; exit 1; }
[ -z "$(q postgres "SELECT 1 FROM pg_roles WHERE rolname = 'travel_desk'")" ] || { echo "a role named travel_desk already exists: nothing done"; exit 1; }
[ -z "$(q "$DB" "SELECT 1 FROM pg_namespace WHERE nspname = 'travel'")" ] || { echo "$DB already has a schema named travel: nothing done"; exit 1; }
PW="$(openssl rand -hex 24)"
sudo -u postgres psql -X -q -v ON_ERROR_STOP=1 -d postgres >/dev/null <<SQL
CREATE ROLE travel_desk LOGIN PASSWORD '$PW' CONNECTION LIMIT 3 NOSUPERUSER NOCREATEDB NOCREATEROLE;
ALTER ROLE travel_desk SET statement_timeout = '30s';
ALTER ROLE travel_desk SET idle_in_transaction_session_timeout = '60s';
ALTER ROLE travel_desk SET lock_timeout = '10s';
ALTER ROLE travel_desk SET search_path = travel;
GRANT CONNECT ON DATABASE $DB TO travel_desk;
SQL
sudo -u postgres psql -X -q -v ON_ERROR_STOP=1 -d "$DB" >/dev/null <<SQL
CREATE SCHEMA travel AUTHORIZATION travel_desk;
SQL
cp -p "$ENV" "$ENV.bak.$(date +%Y%m%d%H%M%S)"
printf '\nTD_AXESERP_URL=postgresql://travel_desk:%s@127.0.0.1:5432/%s\n' "$PW" "$DB" >> "$ENV"
chown kushal:kushal "$ENV"; chmod 600 "$ENV"
if PGPASSWORD="$PW" psql -X -At -h 127.0.0.1 -U travel_desk -d "$DB" -c "SELECT 1" >/dev/null 2>&1; then
  echo "done: login travel_desk and schema $DB.travel made, the login works, written to $ENV as TD_AXESERP_URL (not shown)"
else
  echo "made, and written to $ENV, but the login did not work over 127.0.0.1: pg_hba.conf may not allow password logins for it"
fi
