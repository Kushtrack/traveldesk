#!/usr/bin/env bash
# Run ONCE by Kushal on aterp, with sudo:   sudo bash ~/traveldesk/deploy/nginx_install.sh
# Adds `location /traveldesk/` (to 127.0.0.1:17900) to the copilot.xswift.biz site, right before `location /punch/`.
# Backs the site file up first, tests the new config, reloads nginx only if the test passes, and puts the old file back if it does not.
set -eu
SITE=/etc/nginx/sites-enabled/copilot
SNIP="$(dirname "$(readlink -f "$0")")/nginx-location.conf"
[ -f "$SITE" ] || { echo "no $SITE" >&2; exit 2; }
[ -f "$SNIP" ] || { echo "no $SNIP" >&2; exit 2; }
if grep -q "location /traveldesk/" "$SITE"; then echo "already installed: nothing to do"; exit 0; fi
grep -q "location /punch/ {" "$SITE" || { echo "could not find the punch location to insert before" >&2; exit 3; }
BAK="$SITE.bak.$(date +%Y%m%d%H%M%S)"
cp -p "$SITE" "$BAK"
TMP="$(mktemp)"
python3 - "$SITE" "$SNIP" "$TMP" <<'EOF'
import sys
site, snip, out = sys.argv[1:4]
s = open(site).read()
block = "".join(l for l in open(snip) if not l.lstrip().startswith("#"))
marker = "    location /punch/ {"
assert s.count(marker) == 1
open(out, "w").write(s.replace(marker, block + "\n" + marker))
EOF
cat "$TMP" > "$SITE"
if nginx -t; then
  systemctl reload nginx
  echo "installed. backup: $BAK"
else
  cat "$BAK" > "$SITE"
  echo "nginx -t failed: the old file is back, nothing reloaded" >&2
  exit 4
fi
rm -f "$TMP"
