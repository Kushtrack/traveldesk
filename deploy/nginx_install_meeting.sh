#!/usr/bin/env bash
# Run ONCE by Kushal on aterp, with sudo:   sudo bash ~/traveldesk/deploy/nginx_install_meeting.sh
# Adds to the meeting.xswift.biz site, each only if missing:
#   /travel-desk/erp/          -> the Travel Desk service (127.0.0.1:17900), the ERP's door only (every call needs the ERP key)
#   /travel-desk/wa/webhook    -> the Travel Desk number's WhatsApp process (127.0.0.1:17901), Meta's webhook (signature checked)
#   /travel-desk/wa/files/     -> the same process: files sent on the chat, by unguessable name
# Nothing else of either process is reachable from there.
# Backs the site file up (in /etc/nginx, outside sites-enabled, like the /opsmedia/ change), tests the config, reloads only if it passes,
# and puts the old file back if it does not.
set -eu
SITE=/etc/nginx/sites-enabled/meeting
[ -f "$SITE" ] || { echo "no $SITE" >&2; exit 2; }
if grep -q "location ^~ /travel-desk/erp/" "$SITE" && grep -q "location = /travel-desk/wa/webhook" "$SITE"; then echo "already installed: nothing to do"; exit 0; fi
MARK='    location ^~ /opsmedia/ {'
[ "$(grep -cF "$MARK" "$SITE")" = 1 ] || { echo "could not find the one /opsmedia/ location to insert before" >&2; exit 3; }
BAK="/etc/nginx/meeting.bak.$(date +%Y%m%d%H%M%S)"
cp -p "$SITE" "$BAK"
TMP="$(mktemp)"
python3 - "$SITE" "$TMP" <<'EOF'
import sys
site, out = sys.argv[1:3]
s = open(site).read()
erp = '''    # Travel Desk (Axestrack ERP -> WhatsApp notices): only /erp/ of the service, with the ERP's own key. Added 30 Nov 2026.
    location ^~ /travel-desk/erp/ {
        proxy_pass http://127.0.0.1:17900/erp/;
        proxy_http_version 1.1;
        proxy_set_header Host              $host;
        proxy_set_header X-Real-IP         $remote_addr;
        proxy_set_header X-Forwarded-For   $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;
        proxy_read_timeout 60s;
        client_max_body_size 1m;
        limit_except GET POST { deny all; }
    }

'''
wa = '''    # Travel Desk number's WhatsApp process (webhook + chat files), moved off the old host 1 Dec 2026.
    location = /travel-desk/wa/webhook {
        proxy_pass http://127.0.0.1:17901/webhook;
        proxy_http_version 1.1;
        proxy_set_header Host              $host;
        proxy_set_header X-Real-IP         $remote_addr;
        proxy_set_header X-Forwarded-For   $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;
        proxy_read_timeout 30s;
        client_max_body_size 2m;
        limit_except GET POST { deny all; }
    }
    location ^~ /travel-desk/wa/files/ {
        proxy_pass http://127.0.0.1:17901/files/;
        proxy_http_version 1.1;
        proxy_set_header Host $host;
        proxy_read_timeout 30s;
        limit_except GET { deny all; }
    }

'''
block = ('' if '/travel-desk/erp/' in s else erp) + ('' if '/travel-desk/wa/webhook' in s else wa)
marker = "    location ^~ /opsmedia/ {"
assert s.count(marker) == 1
open(out, "w").write(s.replace(marker, block + marker))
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
