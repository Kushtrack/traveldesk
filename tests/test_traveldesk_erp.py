"""Travel Desk, the ERP's door (traveldesk/erp.py + /erp/v1): traveller notice, urgent approval, desk share. No network, no WhatsApp:
the sender is a fake and the HTTP layer runs on FastAPI's test client.

    python tests/test_traveldesk_erp.py
"""
import os
import sys
from datetime import date

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
os.environ["TD_TOKEN"] = "t"
os.environ["TD_ERP_KEY"] = "erpkey"
os.environ.pop("TD_ALLOW", None)
os.environ.pop("TD_ERP_CALLBACK_URL", None)

from traveldesk import rules as R  # noqa: E402

R.today = lambda: date(2026, 11, 30)

from traveldesk_data import AMIT, ANIL, KARAN, ROHIT, SANA, make  # noqa: E402

P = F = 0


def check(name, cond, extra=""):
    global P, F
    if cond:
        P += 1
    else:
        F += 1
        print("  FAIL", name, "|", str(extra)[:300])


def fresh(fail=False):
    s = make()
    s.sent = []

    def push(notes):
        s.sent += notes
        return [{"to": n["to"], "error": "131026 not on WhatsApp" if fail else None} for n in notes]
    s.pusher = push
    return s


def err(fn, body):
    from traveldesk.core import Err
    try:
        fn(body)
    except Err as e:
        return str(e)
    return None


VISIT = {"type": "Existing Client visit - HO", "client": "Maxus Builder", "location": "Jaipur", "from": "2026-12-02", "to": "2026-12-04"}

# ───────── 1. traveller notice: information only ─────────
s = fresh()
r = s.erp_notice({"ref": "N-1", "traveller": "E006", "raised_by": "E005", "event": "raised", "visit": VISIT, "travel": "Flight Delhi to Jaipur, 2 Dec"})
check("notice is sent", r["ok"] and r["status"] == "sent" and r["delivered"], r)
n = s.sent[0]
check("to the traveller, by employee code", n["to"].endswith("9000000006") and n["kind"] == "raised_for_you", n)
check("no buttons: nothing to accept or reject", not n["buttons"] and not n["template"]["buttons"], n)
check("window closed: the approved template", n["via"] == "template" and n["template"]["name"] == "td_raised_for_you", n)
check("text says to withdraw in the module, not on WhatsApp", "Travel Desk module" in n["text"] and "reply here" not in n["text"].lower(), n["text"])
check("names who raised it", "Amit Sharma" in n["text"] and "Maxus Builder" in n["text"] and "2 Dec to 4 Dec" in n["text"], n["text"])
r2 = s.erp_notice({"ref": "N-1", "traveller": "E006", "event": "raised", "visit": VISIT})
check("the same ref is never sent twice", r2.get("duplicate") and len(s.sent) == 1, r2)
check("lookup by ref", s.erp_lookup("notice", "N-1")["status"] == "sent")
check("added to a ticket reads differently", "added you to" in (s.erp_notice({"ref": "N-2", "traveller": "E006", "raised_by": "E005", "event": "added", "visit": VISIT}) and s.sent[-1]["text"]))
check("mobile and email find the person too", s.erp_notice({"ref": "N-3", "traveller": "9000000006", "visit": VISIT})["ok"]
      and s.erp_notice({"ref": "N-4", "traveller": "rohit@axestrack.com", "visit": VISIT})["ok"])
check("unknown traveller is refused", "exactly one active employee" in (err(s.erp_notice, {"ref": "N-5", "traveller": "E999", "visit": VISIT}) or ""))
check("a person who left is refused", err(s.erp_notice, {"ref": "N-6", "traveller": "E008", "visit": VISIT}) is not None)
check("ref is required", "ref is required" in (err(s.erp_notice, {"traveller": "E006", "visit": VISIT}) or ""))
check("bad event is refused", err(s.erp_notice, {"ref": "N-7", "traveller": "E006", "event": "x", "visit": VISIT}) is not None)
check("no reply is ever read as an action: nothing else was created", s.db.one("SELECT COUNT(*) AS c FROM td_visits")["c"] == 0)

# ───────── 2. a failed send is reported, and can be retried with the same ref ─────────
s = fresh(fail=True)
r = s.erp_notice({"ref": "F-1", "traveller": "E006", "visit": VISIT})
check("a failed send says so and why", r["status"] == "failed" and not r["delivered"] and "131026" in r["detail"], r)
s.pusher = lambda notes: [{"to": n["to"], "error": None} for n in notes]
check("a retry of the same ref goes out", s.erp_notice({"ref": "F-1", "traveller": "E006", "visit": VISIT})["status"] == "sent")
s = fresh()
s.pusher = lambda notes: (_ for _ in ()).throw(RuntimeError("sender down"))
check("the sender being down is a clean failure", s.erp_notice({"ref": "F-2", "traveller": "E006", "visit": VISIT})["status"] == "failed")

# ───────── 3. urgent approval ─────────
s = fresh()
b = {"ref": "A-1", "traveller": "E005", "raised_by": "E005", "visit": VISIT, "flight": "Flight Delhi to Jaipur, 1 Dec", "flight_date": "2026-12-01",
     "urgency_reason": "Client escalation, must be on site"}
r = s.erp_approval(b)
check("approval goes out and waits", r["status"] == "pending" and r["delivered"], r)
n = s.sent[0]
check("to the approver by the PRD rule (first GM or above up the chain)", n["to"].endswith("9000000003") and n["name"] == "Anil Gupta", n["to"])
check("urgency reason is in it", "Client escalation" in n["template"]["params"][6] and "Urgent flight" in n["template"]["params"][1], n["template"]["params"])
check("buttons are the ERP's own (ea:), not the chat's (ap:)", n["template"]["buttons"] == ["ea:1:y", "ea:1:n"] and [x["id"] for x in n["buttons"]] == ["ea:1:y", "ea:1:n"], n["buttons"])
check("a second send of the same ref is not sent again", s.erp_approval(b).get("duplicate") and len(s.sent) == 1)
check("reason is mandatory", "urgency_reason is required" in (err(s.erp_approval, {**b, "ref": "A-2", "urgency_reason": " "}) or ""))
check("a flight not within 2 days is not urgent", "not within 2 days" in (err(s.erp_approval, {**b, "ref": "A-3", "flight_date": "2026-12-10"}) or ""))
check("flight date is required", "flight_date is required" in (err(s.erp_approval, {**{k: v for k, v in b.items() if k != "flight_date"}, "ref": "A-4"}) or ""))
r = s.erp_approval({**b, "ref": "A-5", "approver": "E010"})
check("the ERP may name the approver (CoS can approve any time)", s.sent[-1]["to"].endswith("9000000010"), s.sent[-1]["to"])
# the tap
ctx = s.ctx_for(ANIL)
res = s.button(ANIL, "ea:1:y")
check("approve tap is recorded", res["reply"].startswith("Approved") and s.erp_lookup("approval", "A-1")["status"] == "approved", res)
check("the ERP can read who and when", s.erp_lookup("approval", "A-1")["decided_by"] == "E003" and s.erp_lookup("approval", "A-1")["decided_at"])
check("nobody else is messaged by a tap: the ERP is the record", res["notify"] == [])
check("a second tap is refused", s.button(ANIL, "ea:1:n")["reply"] == "That was already approved")
check("someone else cannot decide it", s.button(AMIT, "ea:2:y")["reply"] == "That approval isn't yours to decide")
check("a CoS can decide it", s.button(ph10 := "919000000010", "ea:2:n")["reply"].startswith("Rejected") and s.erp_lookup("approval", "A-5")["status"] == "rejected")
check("a bad button id is refused kindly", s.button(ANIL, "ea:99:y")["reply"] == "That button isn't valid any more.")
check("an ERP approval never touches the chat's approvals", s.db.one("SELECT COUNT(*) AS c FROM td_approvals")["c"] == 0)

# the decision reaches the ERP when a callback is set
calls = []
import urllib.request  # noqa: E402
os.environ["TD_ERP_CALLBACK_URL"] = "https://erp.example/hook"
os.environ["TD_ERP_CALLBACK_KEY"] = "k"
orig = urllib.request.urlopen


class _R:
    def read(self):
        return b"{}"


def fake_open(req, timeout=0):
    calls.append((req.full_url, req.headers.get("Authorization"), req.data))
    return _R()


urllib.request.urlopen = fake_open
s = fresh()
s.erp_approval({**b, "ref": "A-9"})
s.button(ANIL, "ea:1:y")
check("callback carries the decision, with the key", calls and calls[0][0] == "https://erp.example/hook" and calls[0][1] == "Bearer k" and b'"approved"' in calls[0][2], calls)
urllib.request.urlopen = lambda *a, **k: (_ for _ in ()).throw(OSError("down"))
s = fresh()
s.erp_approval({**b, "ref": "A-10"})
check("an ERP that is down does not lose the decision", s.button(ANIL, "ea:1:y")["reply"].startswith("Approved") and s.erp_lookup("approval", "A-10")["status"] == "approved")
urllib.request.urlopen = orig
os.environ.pop("TD_ERP_CALLBACK_URL")

# ───────── 4. desk share ─────────
s = fresh()
r = s.erp_share({"ref": "S-1", "to": "E005", "by": "E007", "ticket": "V-1001", "message": "Options: 6E-201 at 08:10, Rs 5,400"})
check("a share is sent", r["status"] == "sent", r)
n = s.sent[0]
check("as the approved update template", n["template"]["name"] == "td_update" and n["template"]["params"][1] == "V-1001" and "6E-201" in n["template"]["params"][2], n["template"])
r = s.erp_share({"ref": "S-2", "to": "E005", "ticket": "V-1001", "message": "Your ticket", "file_url": "https://erp.example/f/t.pdf", "file_name": "Ticket.pdf"})
n = s.sent[-1]
check("a file goes as a document", r["status"] == "sent" and n["doc_url"] == "https://erp.example/f/t.pdf" and n["template"]["name"] == "td_ticket", n)
check("only https files", "https" in (err(s.erp_share, {"ref": "S-3", "to": "E005", "file_url": "http://x/y.pdf"}) or ""))
check("a share needs something to say", "message or file_url" in (err(s.erp_share, {"ref": "S-4", "to": "E005"}) or ""))
check("every send is logged", s.db.one("SELECT COUNT(*) AS c FROM td_erp")["c"] == 2)

# ───────── 5. test mode still holds everything not on the list ─────────
os.environ["TD_ALLOW"] = "9000000005"
s = fresh()
r = s.erp_notice({"ref": "T-1", "traveller": "E006", "visit": VISIT})
check("not on the test list: held, never sent", r["status"] == "held" and not r["delivered"] and s.sent == [], r)
r = s.erp_notice({"ref": "T-2", "traveller": "E005", "visit": VISIT})
check("on the list: sent", r["status"] == "sent" and len(s.sent) == 1, r)
os.environ.pop("TD_ALLOW")

# ───────── 5b. safety: nothing is logged outside aterp, floods stop, files are limited ─────────
s = fresh()
s.erp_notice({"ref": "L-1", "traveller": "E006", "visit": VISIT})
check("every ERP message is marked no_log (its text is kept only in td_erp)", all(n.get("no_log") is True for n in s.sent), s.sent)
import traveldesk.erp as E  # noqa: E402

old = E.MAX_PER_MIN
E.MAX_PER_MIN = 3
E._STAMPS.clear()
s = fresh()
res = [s.erp_notice({"ref": f"R-{i}", "traveller": "E006" if i % 2 else "E005", "visit": VISIT})["status"] for i in range(5)]
check("a runaway sender is stopped at the per-minute cap, and can retry the same ref", res[:3] == ["sent"] * 3 and res[3:] == ["failed", "failed"] and "Rate limit" in s.erp_lookup("notice", "R-4")["detail"], res)
E.MAX_PER_MIN = old
E._STAMPS.clear()
old = E.MAX_PER_PERSON_HOUR
E.MAX_PER_PERSON_HOUR = 2
s = fresh()
r = [err(s.erp_notice, {"ref": f"P-{i}", "traveller": "E006", "visit": VISIT}) for i in range(3)]
check("one person cannot be messaged more than the hourly cap", r[0] is None and r[1] is None and "Too many messages" in (r[2] or ""), r)
E.MAX_PER_PERSON_HOUR = old
os.environ["TD_ERP_FILE_HOSTS"] = "erp.axestrack.com"
s = fresh()
check("file links are limited to the allowed hosts", err(s.erp_share, {"ref": "H-9", "to": "E005", "file_url": "https://evil.example/x.pdf"}) is not None
      and err(s.erp_share, {"ref": "H-10", "to": "E005", "file_url": "https://files.erp.axestrack.com/x.pdf"}) is None)
os.environ.pop("TD_ERP_FILE_HOSTS")
s = fresh()
s.erp_notice({"ref": "O-1", "traveller": "E006", "visit": VISIT})
s.db.x("UPDATE td_erp SET created_at='2020-01-01T00:00:00+00:00'")
s.prune()
check("old send-log rows are pruned", s.db.one("SELECT COUNT(*) AS c FROM td_erp")["c"] == 0)

# ───────── 6. the HTTP door ─────────
from fastapi.testclient import TestClient  # noqa: E402
from traveldesk.app import create_app  # noqa: E402

s = fresh()
c = TestClient(create_app(lambda: s))
H = {"Authorization": "Bearer erpkey"}
check("no key: refused", c.post("/erp/v1/shares", json={}).status_code == 401)
check("the chat's token does not open the ERP door", c.post("/erp/v1/shares", json={}, headers={"Authorization": "Bearer t"}).status_code == 401)
check("the ERP key does not open the chat's endpoints", c.post("/v1/ident", json={"phone": AMIT}, headers=H).status_code == 401)
check("notice over HTTP", c.post("/erp/v1/notices/traveller", json={"ref": "H-1", "traveller": "E006", "visit": VISIT}, headers=H).json()["status"] == "sent")
rr = c.post("/erp/v1/notices/traveller", json={"ref": "H-2", "traveller": "E999", "visit": VISIT}, headers=H)
check("a refusal is a 422 with the reason", rr.status_code == 422 and rr.json()["ok"] is False and "exactly one" in rr.json()["error"], rr.text)
check("GET status", c.get("/erp/v1/notices/H-1", headers=H).json()["status"] == "sent")
check("GET unknown ref", c.get("/erp/v1/notices/nope", headers=H).status_code == 422)
check("GET unknown kind", c.get("/erp/v1/bogus/x", headers=H).status_code == 404)
os.environ.pop("TD_ERP_KEY")
check("no key configured: closed", c.post("/erp/v1/shares", json={}, headers=H).status_code == 503)
os.environ["TD_ERP_KEY"] = "erpkey"

print(f"\n{P} passed, {F} failed")
sys.exit(1 if F else 0)
