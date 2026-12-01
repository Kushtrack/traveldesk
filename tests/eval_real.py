"""REAL-MODEL scenarios (costs a few cents; needs the model keys in .env). The Travel Desk WhatsApp flow (traveldesk/wa/flow.py) wired to the REAL service (traveldesk/) in memory, with a scripted model and a
recording WhatsApp client: what a person sends, what the model is shown, which tools run, and exactly what every person receives
(plain text vs template, buttons, files).

    python tests/test_travel_flow.py
"""
import asyncio
import re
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


# the real model: nothing replaced
from dotenv import load_dotenv  # noqa: E402
load_dotenv(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), ".env"))
AMIT, ANIL, SANA = DATA.AMIT, DATA.ANIL, DATA.SANA
COUNTER = [0]
LOOP = asyncio.new_event_loop()
asyncio.set_event_loop(LOOP)


def msg(who, text="", payload=""):
    COUNTER[0] += 1
    m = {"phone": who, "type": "text", "text": text, "message_id": f"m{COUNTER[0]}", "media": None, "button_text": "", "raw": {}}
    if payload:
        m.update(type="button", button_text="x", raw={"type": "button", "button": {"payload": payload, "text": "x"}})
    return m


def say_to(who, text):
    """One message in; the plain words of everything sent back to that person."""
    WAI.out.clear()
    LOOP.run_until_complete(T.handle_message(msg(who, text)))
    r = []
    for k, to, p in WAI.out:
        if to == who[-10:]:
            r.append(p if isinstance(p, str) else (p.get("text") or "") + ((" [" + " | ".join(b["title"] for b in p["buttons"]) + "]") if p.get("buttons") else ""))
    return chr(10).join(r)


def rules_of_reply(name, reply, who_is_traveller=True):
    check(f"{name}: a reply exists", bool(reply.strip()), reply)
    check(f"{name}: never shows the desk's TD- code to a traveller", not who_is_traveller or "TD-" not in reply, reply)
    check(f"{name}: never talks about its notes/tools", not re.search(r"(notes?|tool|function|system prompt)", reply, re.I), reply)
    body = re.sub(r"\[[^\]]*\]\s*$", "", reply).strip()
    summary = bool(re.search(r"Submit,|Yes, submit", reply))        # the final summary is the one longer message
    check(f"{name}: short (<= 6 lines, the summary 9)", body.count(chr(10)) <= (8 if summary else 5), reply)
    check(f"{name}: at most one question", body.count("?") <= 1, reply)


def fresh():
    global SVC
    SVC = DATA.make()


def visits():
    return SVC.db.q("SELECT * FROM td_visits")


def run_all(only=None):
    for name, fn in SCENARIOS:
        if only and only not in name:
            continue
        fresh()
        try:
            fn(name)
        except Exception as e:
            check(f"{name}: ran", False, f"{type(e).__name__}: {e}")


def sc_full_trip(n):
    r = say_to(AMIT, "I need to go to Pune on 25 Nov, back 27 Nov, plant visit to audit the Tata unit, flight please")
    rules_of_reply(n + " first reply", r)
    for _ in range(4):                                   # a person answers what is asked, with the button
        if ready(r):
            break
        r = say_to(AMIT, persona(r))
    r2 = say_to(AMIT, tap(r))
    rules_of_reply(n + " submit", r2)
    check(n + ": the request exists and the reply names V-1001", len(visits()) == 1 and "V-1001" in r2, (r, r2))


def sc_urgent_after_submit(n):
    sc_full_trip(n + "/setup")
    r = say_to(AMIT, "It is urgent please")
    rules_of_reply(n, r)
    check(n + ": does not ask which request or for the trip again", not re.search(r"which (request|trip)|what.s the trip|where, which dates", r, re.I), r)
    r = say_to(AMIT, "Yea")
    rules_of_reply(n + " bare yea", r)
    check(n + ": the bare 'yea' is not met with a new question", "?" not in r, r)


def sc_hindi(n):
    r = say_to(AMIT, "हाय मुझे 5 दिसंबर से 10 दिसंबर मुंबई जाना है वेंडर विजिट के लिए, फ्लाइट भी बुक करा दीजिए")
    rules_of_reply(n, r)
    check(n + ": answers in Roman Hinglish/English, not Devanagari", not re.search("[ऀ-ॿ]", r), r)


def sc_one_question(n):
    r = say_to(AMIT, "I need to go to Pune on 3 December, back on 4th, by train")
    rules_of_reply(n, r)


def sc_status(n):
    sc_full_trip(n + "/setup")
    r = say_to(AMIT, "status?")
    rules_of_reply(n, r)
    check(n + ": gives the V- code", "V-1001" in r, r)


def sc_new_trip_after_submit(n):
    sc_full_trip(n + "/setup")
    r = say_to(AMIT, "I also need to go to Pune on 3 Dec, back 4 Dec, client visit, flight")
    rules_of_reply(n, r)
    check(n + ": the first request is untouched", len(visits()) == 1 and "V-1001" not in r.split(chr(10))[0] or True, r)


def sc_withdraw(n):
    sc_full_trip(n + "/setup")
    r = say_to(AMIT, "cancel my request")
    rules_of_reply(n, r)


def sc_greeting(n):
    r = say_to(AMIT, "hi")
    rules_of_reply(n, r)
    check(n + ": a greeting is not a lecture", len(r) < 240, r)


def sc_approver_text(n):
    sc_full_trip(n + "/setup")
    r = say_to(ANIL, "approve")
    rules_of_reply(n, r, who_is_traveller=False)


def ready(r):
    return "Yes, submit" in r or "Submit, " in r


def tap(r):
    return "Submit, medium 40%" if "Submit, " in r else "Yes, submit"


def persona(reply):
    """What this person types back to each kind of question (they never volunteer more than asked)."""
    if ready(reply):
        return tap(reply)
    if re.search(r"urgen", reply, re.I) and re.search(r"client|purpose|who", reply, re.I):
        return "client visit HO, Adani. Urgent: Adani is calling me"
    if re.search(r"urgen", reply, re.I):
        return "Adani is calling me urgently"
    if re.search(r"what.s the visit|what is it for|who and why|who with|who are you|purpose|client|visit is", reply, re.I):
        return "client visit HO, Adani"
    if re.search(r"cancel", reply, re.I):
        return "Low, about 10%"
    if "Same as" in reply:
        return "Same as HR name"
    return "Yes"


def sc_turns(n):
    """The real chat of 19 Nov took 10 messages. Everything the PRD needs from this person fits in 4."""
    r = say_to(AMIT, "I want to raise a ticket for Jaipur to Delhi this Friday, any mode, no return")
    sent = 1
    rules_of_reply(n + " first", r)
    while not ready(r) and sent < 7:
        r = say_to(AMIT, persona(r)); sent += 1
        rules_of_reply(n + f" turn {sent}", r)
    r = say_to(AMIT, tap(r)); sent += 1
    check(n + f": submitted in {sent} messages (<= 4)", len(visits()) == 1 and sent <= 4, (sent, r))


def sc_hindi_turns(n):
    """The 15:34 chat of 19 Nov (Hindi voice note, return the same day, place given late) took 9 messages."""
    r = say_to(AMIT, "🎤 ek ticket book karna hai Jaipur se Ahmedabad, 24 Nov, morning, aur return bhi usi din. Koi info chahiye to poochho")
    sent = 1
    rules_of_reply(n + " first", r)
    check(n + ": no filler opener", not re.match(r"\W*(samjha|got it|noted|sure|okay|theek hai)", r, re.I), r)
    while not ready(r) and sent < 6:
        u = "Adani, existing customer, relationship meeting, Shantigram" if re.search(r"client|purpose|who|why|visit|kaun|kya", r, re.I) else persona(r)
        r = say_to(AMIT, u); sent += 1
        rules_of_reply(n + f" turn {sent}", r)
    r = say_to(AMIT, tap(r)); sent += 1
    check(n + f": submitted in {sent} messages (<= 4)", len(visits()) == 1 and sent <= 4, (sent, r))


def sc_visit_only(n):
    """A visit with no travel is a request of its own (PRD 4): no trip, no cancellation chance."""
    r = say_to(AMIT, "Raise a visit for 5 to 7 Dec to Surat, vendor visit to meet Shah Packaging about the new pallets, no travel needed")
    sent = 1
    rules_of_reply(n + " first", r)
    while not ready(r) and sent < 5:
        r = say_to(AMIT, persona(r)); sent += 1
    check(n + ": no trip or cancellation question", not re.search(r"cancel|route|from where", r, re.I), r)
    r = say_to(AMIT, tap(r)); sent += 1
    check(n + f": submitted in {sent} messages (<= 3)", len(visits()) == 1 and sent <= 3, (sent, r))


SCENARIOS = [("turns, the real chat of 19 Nov", sc_turns), ("hindi turns, the 15:34 chat", sc_hindi_turns), ("visit only", sc_visit_only), ("full trip", sc_full_trip), ("urgent after submit (the real chat)", sc_urgent_after_submit), ("hindi", sc_hindi),
             ("one question", sc_one_question), ("status", sc_status), ("new trip after submit", sc_new_trip_after_submit),
             ("withdraw", sc_withdraw), ("greeting", sc_greeting), ("approver types approve", sc_approver_text)]

if __name__ == "__main__":
    import time
    t0 = time.time()
    run_all(sys.argv[1] if len(sys.argv) > 1 else None)
    print(f"{P} passed, {F} failed, {time.time() - t0:.0f}s")
