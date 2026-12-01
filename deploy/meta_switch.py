"""Where Meta sends the Travel Desk number's messages and receipts: a webhook override on that ONE number (the other numbers
on the WhatsApp Business account keep the app's webhook). Meta checks the new address by calling its GET /webhook with
the verify token before it accepts the change, so the target must be up.

    python deploy/meta_switch.py --show
    python deploy/meta_switch.py --to-aterp        # https://meeting.xswift.biz/travel-desk/wa/webhook
    python deploy/meta_switch.py --to-old             # back to the old host (SRC_WEBHOOK_URL + SRC_VERIFY_TOKEN read from run/old.env)
Reads TD_WA_TOKEN, TD_WA_PHONE_NUMBER_ID, TD_WA_VERIFY_TOKEN from .env."""
import argparse
import json
import os
import sys

import httpx

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
GRAPH = "https://graph.facebook.com/v21.0"
OURS = "https://meeting.xswift.biz/travel-desk/wa/webhook"


def env(path):
    out = {}
    if os.path.exists(path):
        for line in open(path, encoding="utf-8"):
            if "=" in line and not line.startswith("#"):
                k, v = line.strip().split("=", 1)
                out[k] = v
    return out


def main():
    a = argparse.ArgumentParser()
    g = a.add_mutually_exclusive_group(required=True)
    g.add_argument("--show", action="store_true")
    g.add_argument("--to-aterp", action="store_true")
    g.add_argument("--to-old", action="store_true")
    o = a.parse_args()
    e = {**env(os.path.join(ROOT, "run", "old.env")), **env(os.path.join(ROOT, ".env"))}
    h = {"Authorization": f"Bearer {e['TD_WA_TOKEN']}"}
    pn = e["TD_WA_PHONE_NUMBER_ID"]

    def show():
        r = httpx.get(f"{GRAPH}/{pn}", params={"fields": "webhook_configuration,display_phone_number"}, headers=h, timeout=20)
        print(json.dumps(r.json()))
        return r.json()

    if o.show:
        show()
        return
    if o.to_aterp:
        uri, token = OURS, e["TD_WA_VERIFY_TOKEN"]
    else:
        uri, token = e.get("SRC_WEBHOOK_URL"), e.get("SRC_VERIFY_TOKEN")
        if not (uri and token):
            sys.exit("SRC_WEBHOOK_URL / SRC_VERIFY_TOKEN missing (run/old.env)")
    r = httpx.post(f"{GRAPH}/{pn}", headers=h, timeout=30,
                   json={"webhook_configuration": {"override_callback_uri": uri, "verify_token": token}})
    print("meta answered:", r.status_code, r.text[:300])
    after = show()
    ok = r.is_success and (after.get("webhook_configuration") or {}).get("phone_number") == uri
    print("switched" if ok else "NOT switched: check the answer above")
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
