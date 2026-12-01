"""The Travel Desk WhatsApp flow wired to the REAL service (traveldesk/) in memory, with a scripted model and a
recording WhatsApp client: what a person sends, what the model is shown, which tools run, and exactly what every person receives
(plain text vs template, buttons, files).

    python tests/test_wa_flow.py
"""
import asyncio
import os
import sys
from datetime import date

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ["TD_SERVICE_URL"] = "http://svc"
os.environ["TD_TOKEN"] = "t"

from traveldesk.wa import model as llm
from traveldesk.wa import store as logs
from traveldesk.wa import media as media_in
from traveldesk.wa import wa as whatsapp
from traveldesk.wa import flow as T
from traveldesk import rules as R

P = F = 0


def check(name, cond, extra=""):
    global P, F
    if cond:
        P += 1
    else:
        F += 1
        print("  FAIL", name, "|", str(extra)[:400])


R.today = lambda: date(2026, 11, 18)
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import traveldesk_data as DATA  # noqa: E402

SVC = DATA.make()


# ── the service, called in memory instead of over HTTP ──
async def fake_api(path, body, timeout=25):
    s = SVC
    ph = str(body.get("phone") or "")
    if path == "/v1/inbound":
        return s.inbound(ph, body.get("wamid", ""), body.get("text", ""), body.get("files") or [], body.get("kind", "text"))
    if path == "/v1/ident":
        return s.ident(ph)
    if path == "/v1/button":
        return s.button(ph, body["payload"])
    if path == "/v1/reason":
        return s.maybe_reason(ph, body["text"]) or {"reply": None, "notify": []}
    if path == "/v1/context":
        c = s.context(ph)
        if c.get("known"):
            ctx = s.ctx_for(ph)
            c["tool_decls"] = s.tools_for(ctx.roles)
            c["history"] = s.history(ph, 14)
        return c
    if path == "/v1/call":
        return s.call(ph, body["name"], body.get("args") or {})
    if path == "/v1/outbound":
        s.add_msg(ph, "assistant", body["text"])
        return {"ok": True}
    if path == "/v1/digest":
        return {"notify": s.digest(body.get("hours", 24))}
    if path == "/v1/admin/prune":
        return {"ok": True}
    raise AssertionError(path)


T._api = fake_api


# ── a WhatsApp that records ──
class WA:
    def __init__(self):
        self.out = []                      # (kind, to, payload)
        self.fail_templates = False
        self._url, self._headers, self._phone_id = "u", {}, "p"

    async def send(self, to, text, media_url=None):
        self.out.append(("text", to[-10:], text))
        return {"messages": [{"id": f"wamid.{len(self.out)}"}]}

    async def send_media(self, to, kind, link, caption="", filename=""):
        self.out.append(("media", to[-10:], {"kind": kind, "link": link, "caption": caption, "filename": filename}))
        return {"messages": [{"id": "wamid.m"}]}

    async def send_template(self, to, name, params, lang=None, components=None, **k):
        if self.fail_templates:
            raise RuntimeError("template not approved")
        self.out.append(("template", to[-10:], {"name": name, "params": params, "components": components, "lang": lang}))
        return {"messages": [{"id": "wamid.t"}]}


WAI = WA()


async def fake_post(wa, payload):
    i = payload["interactive"]
    if i["type"] == "list":
        WAI.out.append(("list", payload["to"][-10:], {"text": i["body"]["text"], "rows": i["action"]["sections"][0]["rows"]}))
    else:
        WAI.out.append(("buttons", payload["to"][-10:], {"text": i["body"]["text"], "buttons": [b["reply"] for b in i["action"]["buttons"]]}))
    return {"messages": [{"id": "wamid.b"}]}


T._post = fake_post
whatsapp.get_client = lambda: WAI
whatsapp.wamid_of = lambda r: "w"


async def _noop(*a, **k):
    return None


logs.log_message = _noop
logs.upload_media = lambda content, mime, folder: asyncio.sleep(0, result=f"https://files/{folder}.csv")

# ── a scripted model ──
SCRIPT = []
SEEN = []


async def fake_turn(system, contents, tools, max_tokens=400, mode="AUTO", think=0, temperature=None, job=""):
    SEEN.append({"system": system, "contents": contents, "tools": [t["name"] for t in tools]})
    return SCRIPT.pop(0), 10


llm.gemini_turn = fake_turn


def say(text):
    return {"role": "model", "parts": [{"text": text}]}


def use(name, **args):
    return {"role": "model", "parts": [{"functionCall": {"name": name, "args": args, "id": f"c{len(SEEN)}"}}]}


COUNTER = [0]


def msg(who, text="", payload="", btn=False, mid=None):
    COUNTER[0] += 1
    m = {"phone": who, "type": "text", "text": text, "message_id": mid or f"m{COUNTER[0]}", "media": None, "button_text": "", "raw": {}}
    if payload:
        m.update(type="button", button_text="x", raw={"type": "button", "button": {"payload": payload, "text": "Approve"}})
    return m


def run(who, text="", **kw):
    WAI.out.clear()
    SEEN.clear()
    asyncio.run(T.handle_message(msg(who, text, **kw)))
    return list(WAI.out)


AMIT, ANIL, SANA, ROHIT, MEERA = DATA.AMIT, DATA.ANIL, DATA.SANA, DATA.ROHIT, DATA.MEERA

# 1. a stranger
out = run("919111111111", "hi")
check("an unknown number gets a polite refusal and no model call", len(out) == 1 and "can't find this number" in out[0][2] and SEEN == [], out)

# 2. raising a trip: the model's tool calls drive the service
SCRIPT[:] = [use("profile_save", name_as_id="Amit Sharma"), use("draft_start"),
             use("draft_set_visit", visit_type="Client visit - Site", client="Maxus Builder", location="Jaipur", from_date="2026-11-25", to_date="2026-11-27",
                 purpose="Site meeting", travel_desk=True),
             use("draft_add_leg", leg_type="onward", modes=[{"mode": "flight", "from": "DEL", "to": "JAI", "date": "2026-11-25"}]),
             use("draft_extras", chances_cancel=40), use("draft_review"),
             say("Here's the plan. Shall I submit it?\n[buttons: Yes, submit | Change something]")]
out = run(AMIT, "kal nahi, 25 Nov ko Jaipur jana hai Maxus ke site visit ke liye, flight chahiye")
check("one reply, with quick-reply buttons", out and out[-1][0] == "buttons" and [b["title"] for b in out[-1][2]["buttons"]] == ["Yes, submit", "Change something"], out)
check("the model saw the person, today and the tools for a traveller", "Amit Sharma" in SEEN[0]["system"] and "2026-11-18" in SEEN[0]["system"] and "desk_queue" not in SEEN[0]["tools"] and "draft_start" in SEEN[0]["tools"])
check("the model saw tool results fed back", "functionResponse" in str(SEEN[-1]["contents"]) and "Leg 1" in str(SEEN[-1]["contents"]), SEEN[-1]["contents"][-1])
SCRIPT[:] = [use("draft_extras", chances_cancel=40), use("draft_submit"), say("Done. Request V-1001. Anil Gupta will approve it.")]
out = run(AMIT, "Yes, submit")
kinds = [o[0] for o in out]
check("the manager is sent the approval TEMPLATE (their window is closed) with Approve/Reject buttons", ("template", "9000000003") in [(o[0], o[1]) for o in out], out)
tpl = next(o for o in out if o[0] == "template")[2]
check("template components: body variables and quick-reply payloads", tpl["name"] == "td_approval" and tpl["components"][0]["type"] == "body" and len(tpl["components"][0]["parameters"]) == 7
      and [c["parameters"][0]["payload"] for c in tpl["components"][1:]] == ["ap:1:y", "ap:1:n"] and tpl["lang"] == "en", tpl)
check("the traveller gets the model's reply", any(o[0] == "text" and o[1] == "9000000005" and "V-1001" in o[2] for o in out), out)

# 3. the manager taps Approve on the template: handled by the service, never the model
SCRIPT[:] = []
out = run(ANIL, "Approve", payload="ap:1:y")
check("the tap is answered without the model", SEEN == [] and out[0][0] == "text" and out[0][2].startswith("Approved"), out)
check("the desk is sent the template (window closed); the traveller, who just chatted, gets plain text",
      {(o[1], o[2]["name"]) for o in out if o[0] == "template"} == {("9000000007", "td_desk_alert")}
      and any(o[0] == "text" and o[1] == "9000000005" and "was approved by Anil Gupta" in o[2] for o in out), out)
check("the desk alert has an Open ticket button payload", any(o[2]["components"][-1]["parameters"][0]["payload"] == "dk:1" for o in out if o[0] == "template" and o[2]["name"] == "td_desk_alert"))
# the desk taps Open ticket
out = run(SANA, "Open ticket", payload="dk:1")
check("Open ticket shows the ticket with the HR details", out[0][0] == "text" and "TD-1001" in out[0][2] and "Amit Sharma" in out[0][2] and "Leg 1" in out[0][2], out)
out = run(AMIT, "Open ticket", payload="dk:1")
check("a traveller cannot open a desk ticket", "for the travel desk" in out[0][2], out)

# 4. a voice note
HINTS = []


async def fake_understand(wa, m, hint="", recent=None):
    HINTS.append(hint)
    return {"url": "https://files/v.ogg", "kind": "audio", "text": "🎤 ek aur leg add karo, return train JAI se DEL 27 Nov", "read": "ek aur leg add karo"}


media_in.understand = fake_understand
media_in.media_of = lambda m: m.get("media")
vm = msg(AMIT, "")
vm["media"] = {"id": "m1", "kind": "audio"}
SCRIPT[:] = [say("Got it, adding the return by train.")]
WAI.out.clear()
SEEN.clear()
asyncio.run(T.handle_message(vm))
check("a voice note reaches the model as its words", "ek aur leg add karo" in str(SEEN[0]["contents"][-1]), SEEN[0]["contents"][-1])
check("and is answered in text", WAI.out[-1][0] == "text" and "return" in WAI.out[-1][2])
check("the listener is told what to expect (names, cities, dates)", HINTS and "Adani" in HINTS[0] and "Indian cities" in HINTS[0], HINTS)


async def silent(wa, m, hint="", recent=None):
    return {"url": "https://files/v.ogg", "kind": "audio", "text": "[Voice note — no words in it]", "read": ""}


media_in.understand = silent
WAI.out.clear()
SEEN.clear()
asyncio.run(T.handle_message(dict(vm, message_id="m-silent")))
check("a silent voice note asks to send it again, without the model", SEEN == [] and "couldn't hear" in WAI.out[-1][2], WAI.out)

# 5. a message the service has already seen is ignored
WAI.out.clear()
SCRIPT[:] = [say("hello")]
asyncio.run(T.handle_message(msg(AMIT, "hi", mid="same-id")))
n = len(WAI.out)
asyncio.run(T.handle_message(msg(AMIT, "hi", mid="same-id")))
check("a repeated delivery of the same message is answered once", len(WAI.out) == n and n == 1, WAI.out)

# 6. window open: the approval goes as plain text with tap buttons (and a failed template is reported)
SVC.inbound(ANIL, "w-open", "hello")
SCRIPT[:] = [use("draft_start"), use("draft_set_visit", visit_type="Event", location="Mumbai", from_date="2026-12-01", to_date="2026-12-03", purpose="Expo", travel_desk=False),
             use("draft_extras", chances_cancel=40), use("draft_submit"), say("Submitted V-1002. Anil will approve.")]
out = run(AMIT, "raise a visit for the Mumbai expo 1 to 3 Dec, no travel needed")
b = [o for o in out if o[0] == "buttons" and o[1] == "9000000003"]
check("approval as free-form text with Approve/Reject buttons that carry the approval id", b and [x["title"] for x in b[0][2]["buttons"]] == ["Approve", "Reject"]
      and b[0][2]["buttons"][0]["id"] == "ap:2:y", out)
SCRIPT[:] = [use("draft_start", for_person_id="6"), use("draft_set_visit", visit_type="Event", location="Pune", from_date="2026-12-08", to_date="2026-12-09", purpose="Expo", travel_desk=False),
             use("draft_extras", chances_cancel=40), use("draft_submit"), say("Submitted for Rohit.")]
WAI.fail_templates = True
out = run(AMIT, "raise a Pune visit for Rohit, 8 to 9 Dec")
check("when a template cannot be sent the raiser is told who to inform", any(o[0] == "text" and "couldn't reach" in o[2] and "Rohit" in o[2] for o in out), out)
WAI.fail_templates = False

# 7. reject then a reason, handled before the model
out = run(ANIL, "Reject", payload="ap:2:n")
check("reject asks for a reason", "Add a reason?" in out[0][2], out)
SCRIPT[:] = []
out = run(ANIL, "Budget is frozen this month")
check("the next message is taken as the reason, no model", SEEN == [] and "passed on" in out[0][2], out)

# 8. the desk exports the register as a file
SCRIPT[:] = [use("desk_export"), say("Sent the register.")]
out = run(SANA, "send me the register")
media = [o for o in out if o[0] == "media"]
check("the register goes as a document", media and media[0][2]["filename"].endswith(".csv") and media[0][2]["link"].startswith("https://files/"), out)
check("the model is not shown the file's contents", "csv" not in str(SEEN[-1]["contents"]).lower().replace("filename", "") or "sent to the person" in str(SEEN[-1]["contents"]))

# 9. the model asks for too many rounds
SCRIPT[:] = [use("my_requests") for _ in range(T.MAX_ROUNDS + 2)]
out = run(AMIT, "status")
check("a model stuck in tool calls is stopped with a short apology", out and "taking too long" in out[-1][2], out)

# 9b. the bot remembers its own questions (it once did not, so it re-asked what had been answered)
SCRIPT[:] = [say("Which kind of visit is this?\n[buttons: Existing Client visit - HO | Prospect Client Visit - HO | Client visit - Site | Plant visit | Vendor visit | Event | HO-Jaipur | FO Visit | eLogix-Wallet | Other]")]
out = run(AMIT, "going to Mumbai for adani week 5 to 10 dec")
lst = [o for o in out if o[0] == "list"]
check("ten choices go as a list, with the full choice as each row's id", lst and len(lst[0][2]["rows"]) == 10 and lst[0][2]["rows"][0]["id"] == "Existing Client visit - HO"
      and lst[0][2]["rows"][0]["title"] == "Existing Client visit - " and len(lst[0][2]["rows"][0]["title"]) <= 24, out)
SCRIPT[:] = [say("Got it, a vendor visit. Which city do you fly from?")]
lm = msg(AMIT, "")
lm.update(type="interactive", text="Vendor visit", button_text="Vendor visit", raw={"type": "interactive", "interactive": {"type": "list_reply", "list_reply": {"id": "Vendor visit", "title": "Vendor visit"}}})
WAI.out.clear()
SEEN.clear()
asyncio.run(T.handle_message(lm))
seen = str(SEEN[0]["contents"])
check("the next turn shows the model its own question and the tapped answer", "Which kind of visit is this?" in seen and "Vendor visit" in seen, seen[-600:])
check("and what was offered is remembered", "Existing Client visit - HO | Prospect" in seen, seen[-600:])
SCRIPT[:] = [say("Shall I submit?\n[buttons: Yes, submit | Change something]")]
out = run(AMIT, "5 Dec from Jaipur")
check("two choices go as reply buttons", out[-1][0] == "buttons" and len(out[-1][2]["buttons"]) == 2, out)
SCRIPT[:] = [say("Heard: Jaipur to Mumbai on 5 Dec. Anything else?")]
out = run(AMIT, "no")
check("a plain reply is sent as plain text", out[-1][0] == "text" and out[-1][2].startswith("Heard:"), out)

# 10. the daily update
SCRIPT[:] = []
WAI.out.clear()
SVC.button(DATA.ANIL, "ap:2:y")
notes = SVC.digest()
check("the digest has people to tell", len(notes) >= 1)
check("the prompt asks for one batched question, inference first, plain Hinglish", all(k in T.SYSTEM for k in ("SEVERAL missing things", "infer, never ask", "Roman Hinglish", "NEW request", "to the point")))
check("the system prompt carries the PRD's hard rules", all(k in T.SYSTEM for k in ("EXACT landmark", "booked only once approved", "last four digits ONLY", "a clear yes", "Never ask anyone to approve")))

print(f"\n{P} passed, {F} failed")
sys.exit(1 if F else 0)
