"""The Travel Desk number's WhatsApp process (traveldesk/wa/app.py): Meta's verify and signature, only this number's messages, one
handling per message id, the service's sending door (token, td_* only, at most 20), files by unguessable name, the webhook's shapes.

    python tests/test_wa_app.py
"""
import asyncio
import hashlib
import hmac
import json
import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
TMP = tempfile.mkdtemp()
os.environ.update(TD_TOKEN="tok", TD_WA_TOKEN="w", TD_WA_PHONE_NUMBER_ID="PN1", TD_WA_APP_SECRET="sec", TD_WA_VERIFY_TOKEN="vt",
                  TD_MEDIA_DIR=TMP, TD_MEDIA_BASE="https://x/travel-desk/wa/files")

from fastapi.testclient import TestClient  # noqa: E402

from traveldesk.wa import app as A, flow, model, store  # noqa: E402
from traveldesk.wa import wa as W  # noqa: E402

P = F = 0


def check(name, cond, extra=""):
    global P, F
    if cond:
        P += 1
    else:
        F += 1
        print("  FAIL", name, "|", str(extra)[:300])


HANDLED, DELIVERED = [], []


async def fake_handle(msg):
    HANDLED.append(msg)


async def fake_deliver(wa, n):
    DELIVERED.append(n)
    return None


flow.handle_message = fake_handle
flow.deliver = fake_deliver
c = TestClient(A.app)


def signed(body: dict, secret="sec"):
    raw = json.dumps(body).encode()
    return raw, {"x-hub-signature-256": "sha256=" + hmac.new(secret.encode(), raw, hashlib.sha256).hexdigest(), "content-type": "application/json"}


def hook(pnid, mid, **msg):
    return {"entry": [{"changes": [{"value": {"metadata": {"phone_number_id": pnid},
                                              "messages": [{"from": "919624476373", "id": mid, **msg}]}}]}]}


# verify
r = c.get("/webhook", params={"hub.mode": "subscribe", "hub.verify_token": "vt", "hub.challenge": "123"})
check("Meta's verify answered with the challenge", r.status_code == 200 and r.text == "123", r.text)
r = c.get("/webhook", params={"hub.mode": "subscribe", "hub.verify_token": "no", "hub.challenge": "123"})
check("a wrong verify token is refused", r.status_code == 403)

# signature
raw, h = signed(hook("PN1", "m1", type="text", text={"body": "hi"}), secret="other")
check("a bad signature is refused", c.post("/webhook", content=raw, headers=h).status_code == 403)
check("no signature is refused", c.post("/webhook", content=raw, headers={"content-type": "application/json"}).status_code == 403)
raw, h = signed(hook("PN1", "m1", type="text", text={"body": "hi"}))
r = c.post("/webhook", content=raw, headers=h)
check("a signed message on this number is handled", r.status_code == 200 and len(HANDLED) == 1 and HANDLED[0]["text"] == "hi"
      and HANDLED[0]["phone"] == "+919624476373", HANDLED)
c.post("/webhook", content=raw, headers=h)
check("Meta's repeat of the same message id is handled once", len(HANDLED) == 1)
raw, h = signed(hook("OTHER", "m2", type="text", text={"body": "hi"}))
c.post("/webhook", content=raw, headers=h)
check("a message for another number is ignored", len(HANDLED) == 1)
raw, h = signed({"entry": [{"changes": [{"value": {"metadata": {"phone_number_id": "PN1"}, "statuses": [{"id": "w", "status": "read"}]}}]}]})
check("a receipt is accepted and handles nothing", c.post("/webhook", content=raw, headers=h).status_code == 200 and len(HANDLED) == 1)

# shapes the flow reads
m = W.parse_incoming(hook("PN1", "b1", type="button", button={"payload": "ea:7:y", "text": "Approve"}))[0]
check("template button: payload in raw, label in button_text", m["raw"]["button"]["payload"] == "ea:7:y" and m["button_text"] == "Approve" and flow.payload_of(m) == "ea:7:y", m)
m = W.parse_incoming(hook("PN1", "i1", type="interactive", interactive={"type": "button_reply", "button_reply": {"id": "ap:1:y", "title": "Approve"}}))[0]
check("interactive tap: id is the payload", flow.payload_of(m) == "ap:1:y" and m["text"] == "Approve", m)
m = W.parse_incoming(hook("PN1", "a1", type="audio", audio={"id": "MED", "mime_type": "audio/ogg; codecs=opus"}))[0]
check("a voice note carries its media", m["media"] == {"id": "MED", "kind": "audio", "mime": "audio/ogg; codecs=opus", "caption": "", "filename": ""}, m)
m = W.parse_incoming(hook("PN1", "d1", type="document", document={"id": "D", "filename": "Ticket.pdf", "caption": "see"}))[0]
check("a document keeps its name and caption", m["media"]["filename"] == "Ticket.pdf" and m["text"] == "see", m)

# the sending door
note = {"to": "9624476373", "text": "x", "template": {"name": "td_update", "params": ["a"]}}
check("no token: refused", c.post("/td/deliver", json={"notes": [note]}).status_code == 401)
check("wrong token: refused", c.post("/td/deliver", json={"notes": [note]}, headers={"authorization": "Bearer no"}).status_code == 401)
r = c.post("/td/deliver", json={"notes": [note, {**note, "template": {"name": "marketing_x", "params": []}}, {"to": ""}]},
           headers={"authorization": "Bearer tok"})
res = r.json()["results"]
check("td_* sent, other templates and bad notes refused", r.status_code == 200 and res[0]["error"] is None and res[1]["error"] == "template not allowed"
      and res[2]["error"] == "bad note" and len(DELIVERED) == 1, res)
check("more than 20 at once is refused", c.post("/td/deliver", json={"notes": [note] * 21}, headers={"authorization": "Bearer tok"}).status_code == 400)

# files
url = asyncio.run(store.upload_media(b"%PDF-1", "application/pdf", "travel-desk-register"))
name = url.rsplit("/", 1)[1]
check("a kept file gets an unguessable public link", url.startswith("https://x/travel-desk/wa/files/travel-desk-register-") and name.endswith(".pdf"), url)
r = c.get("/files/" + name)
check("and is served back", r.status_code == 200 and r.content == b"%PDF-1")
check("a made-up or path-like name is not served", c.get("/files/..%2F.env").status_code == 404 and c.get("/files/x.pdf").status_code == 404)

# the model: Gemini-shaped turns become Claude's messages and back
msgs = model.claude_messages([{"role": "user", "parts": [{"text": "hi"}]},
                              {"role": "model", "parts": [{"functionCall": {"name": "my_requests", "args": {}, "id": "c1"}}]},
                              {"role": "user", "parts": [{"functionResponse": {"name": "my_requests", "response": {"ok": True}}}]}])
check("tool call and its result pair up for Claude", msgs[1]["content"][0]["type"] == "tool_use" and msgs[2]["content"][0]["tool_use_id"] == "c1", msgs)
tools = model.claude_tools([{"name": "t", "description": "d", "parameters": {"type": "OBJECT", "properties": {"a": {"type": "STRING"}}}}])
check("tool schemas lower-cased for Claude", tools[0]["input_schema"] == {"type": "object", "properties": {"a": {"type": "string"}}}, tools)
check("the reply job is Claude Haiku with a Gemini fallback", model.JOBS["reply"].model.startswith("claude-") and model.JOBS["reply"].fallback.startswith("gemini-"))

print(f"\n{P} passed, {F} failed")
sys.exit(1 if F else 0)
