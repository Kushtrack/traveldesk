"""The WhatsApp templates the ERP's door needs (PRD v1.1: notices only, a reply changes nothing, so no wording may invite one).

    python deploy/templates.py --show      # wording + what Meta says about each name (read only)
    python deploy/templates.py --submit    # create the ones Meta does not have yet (needs Kushal's yes on the wording: Meta review follows)

Reads TD_WA_TOKEN and TD_WA_WABA_ID from ~/traveldesk/.env. Never prints the token. The three names are what traveldesk/erp.py sends
(TD_TPL_NOTICE / TD_TPL_SHARE / TD_TPL_FILE); until Meta approves one, a send that needs it outside the 24-hour window fails with Meta's reason
(it never goes out in the old wording)."""
import argparse
import json
import os
import sys

import httpx

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
GRAPH = "https://graph.facebook.com/v21.0"

TEMPLATES = [
    {"name": "td_notice_fyi", "body": "Hi {{1}}, {{2}} has started travel arrangements in your name: {{3}}, {{4}}. This is for your information. "
                                      "If something is wrong, please withdraw it in the Travel Desk module.",
     "example": ["Rohit", "Amit Sharma", "Existing Client visit - HO, Maxus Builder, Jaipur", "2 Dec to 4 Dec. Travel: Flight Delhi to Jaipur, 2 Dec"]},
    {"name": "td_desk_share", "body": "Hi {{1}}, the Travel Desk shared an update on {{2}}: {{3}} Please use the Travel Desk module for anything further.",
     "example": ["Rohit", "V-1001", "Options: 6E-201 at 08:10, Rs 5,400. Details in My Work."]},
    {"name": "td_desk_file", "body": "Hi {{1}}, the Travel Desk shared a file for {{2}}: {{3}} Please use the Travel Desk module for anything further.",
     "example": ["Rohit", "V-1001", "Your ticket. Details in My Work."], "header": "DOCUMENT"},
]

# the smallest valid PDF: Meta wants a sample of the file a document template will carry
SAMPLE_PDF = (b"%PDF-1.1\n1 0 obj<</Type/Catalog/Pages 2 0 R>>endobj\n2 0 obj<</Type/Pages/Kids[3 0 R]/Count 1>>endobj\n"
              b"3 0 obj<</Type/Page/Parent 2 0 R/MediaBox[0 0 200 200]>>endobj\ntrailer<</Root 1 0 R>>\n%%EOF\n")


def env(path):
    out = {}
    if os.path.exists(path):
        for line in open(path, encoding="utf-8"):
            if "=" in line and not line.startswith("#"):
                k, v = line.strip().split("=", 1)
                out[k] = v
    return out


def components(t, handle=None):
    comps = []
    if t.get("header"):
        comps.append({"type": "HEADER", "format": "DOCUMENT", "example": {"header_handle": [handle]}})
    comps.append({"type": "BODY", "text": t["body"], "example": {"body_text": [t["example"]]}})
    return comps


def upload_sample(h):
    """Resumable upload of the sample PDF: returns the handle a document header needs."""
    app = httpx.get(f"{GRAPH}/app", headers=h, timeout=20).json().get("id")
    if not app:
        raise SystemExit("could not read the app id from the token")
    s = httpx.post(f"{GRAPH}/{app}/uploads", headers=h, params={"file_length": len(SAMPLE_PDF), "file_type": "application/pdf", "file_name": "sample.pdf"}, timeout=20).json()
    if "id" not in s:
        raise SystemExit(f"upload session failed: {s}")
    r = httpx.post(f"{GRAPH}/{s['id']}", headers={**h, "Authorization": h["Authorization"].replace("Bearer", "OAuth"), "file_offset": "0"}, content=SAMPLE_PDF, timeout=30).json()
    if "h" not in r:
        raise SystemExit(f"upload failed: {r}")
    return r["h"]


def main():
    a = argparse.ArgumentParser()
    g = a.add_mutually_exclusive_group(required=True)
    g.add_argument("--show", action="store_true")
    g.add_argument("--submit", action="store_true")
    o = a.parse_args()
    e = env(os.path.join(ROOT, ".env"))
    waba = e.get("TD_WA_WABA_ID", "")
    if not waba or not e.get("TD_WA_TOKEN"):
        sys.exit("TD_WA_TOKEN and TD_WA_WABA_ID are needed in .env")
    h = {"Authorization": f"Bearer {e['TD_WA_TOKEN']}"}
    have = {}
    r = httpx.get(f"{GRAPH}/{waba}/message_templates", headers=h, params={"fields": "name,status,category,language", "limit": 200}, timeout=30).json()
    if "data" not in r:
        sys.exit(f"Meta did not list templates: {json.dumps(r)[:300]}")
    for t in r["data"]:
        have.setdefault(t["name"], []).append(f"{t['status']}/{t['category']}/{t['language']}")
    for t in TEMPLATES:
        print(f"{t['name']}: {', '.join(have.get(t['name'], [])) or 'not at Meta'}\n    {t['body']}")
    if not o.submit:
        return
    handle = None
    for t in TEMPLATES:
        if t["name"] in have:
            print(f"skip {t['name']} (already there)")
            continue
        if t.get("header") and not handle:
            handle = upload_sample(h)
        body = {"name": t["name"], "language": "en", "category": "UTILITY", "allow_category_change": False, "components": components(t, handle)}
        res = httpx.post(f"{GRAPH}/{waba}/message_templates", headers=h, json=body, timeout=30).json()
        print(f"submit {t['name']}: {json.dumps(res)[:300]}")


if __name__ == "__main__":
    main()
