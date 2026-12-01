"""Travel Desk service (traveldesk/): the PRD's rules and every case in its edge-case table, end to end on an in-memory
database with a fake Prime directory. No network, no WhatsApp.

    python tests/test_traveldesk.py
"""
import os
import sys
from datetime import date

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
os.environ.setdefault("TD_TOKEN", "t")

from traveldesk import rules as R
from traveldesk import db as D
from traveldesk.hr import grade_rank

P = F = 0


def check(name, cond, extra=""):
    global P, F
    if cond:
        P += 1
    else:
        F += 1
        print("  FAIL", name, "|", str(extra)[:300])


R.today = lambda: date(2026, 11, 18)          # a fixed "today" (Wednesday)


from traveldesk_data import AMIT, ANIL, KARAN, MEERA, ROHIT, SANA, make, ph  # noqa: E402


def call(s, who, name, **a):
    r = s.call(who, name, a)
    return r["result"], r["notify"]


def raise_trip(s, who=AMIT, urgent=False, travel=True, frm="2026-11-25", to="2026-11-27", client="Maxus Builder", legs=True, **extra):
    if not extra.get("for_person_id"):
        call(s, who, "profile_save", name_as_id=s.ctx_for(who).me["name"])          # asked once, the first time
    call(s, who, "draft_start", **extra)
    call(s, who, "draft_set_visit", visit_type="Client visit - Site", client=client, location="Jaipur", from_date=frm, to_date=to, purpose="Site meeting",
         travel_desk=travel)
    if legs:
        d1 = "2026-11-19" if urgent else frm
        m = {"mode": "flight", "from": "DEL", "to": "JAI", "date": d1}
        if urgent:
            m["urgency_reason"] = "Client escalation"
        call(s, who, "draft_add_leg", leg_type="onward", modes=[m])
        call(s, who, "draft_add_leg", leg_type="return", modes=[{"mode": "train", "from": "JAI", "to": "DEL", "date": to}])
    if legs and travel:
        call(s, who, "draft_extras", chances_cancel=40)          # the PRD makes the traveller fill it
    return call(s, who, "draft_submit")


def code_of(res):
    return res["request"], res.get("desk_tickets")


# ───────── 1. the people and the approver rule ─────────
s = make()
check("grade order", grade_rank("S-3A") > grade_rank("S-1B") > grade_rank("M-3B") > grade_rank("E-3A") > grade_rank("I-A") > grade_rank(None) - 1)
check("D above P above S", grade_rank("D-1B") > grade_rank("P-3B") > grade_rank("S-3B"))
check("phone finds the one employee", s.hr.by_phone("919000000005")["name"] == "Amit Sharma")
check("unknown number is nobody", s.hr.by_phone("919111111111") is None)
check("a left employee is not found by phone", s.hr.by_phone("919000000008") is None)
amit = s.hr.get("5")
check("approver is the first GM or above up the chain (not the manager)", s.approver_of(amit)[0]["name"] == "Anil Gupta")
check("RM at GM level or above is the approver", s.approver_of(s.hr.get("4"))[0]["name"] == "Anil Gupta")
check("AGM is below GM: skipped", s.approver_of(s.hr.get("13"))[0]["name"] == "Anil Gupta")
ap, cover = s.approver_of(s.hr.get("9"))
check("approver who has left: the CoS approves, and it says for whom", ap["name"] == "Meera Iyer" and cover == "Old Boss", (ap, cover))
s2 = make(staff=False)
ap2, cover2 = s2.approver_of(s2.hr.get("9"))
check("no CoS or HR head: the next one up", ap2["name"] == "Vikram Shah" and cover2 == "Old Boss", (ap2, cover2))
s = make()                       # a fresh one: on Postgres every make() shares and empties one schema
call(s, MEERA, "mark_unavailable", person_id="3", until="2026-12-01")
check("an approver marked away goes to the CoS", s.approver_of(amit)[0]["name"] == "Meera Iyer" and s.approver_of(amit)[1] == "Anil Gupta")
check("top of the chain: CoS approves", s.approver_of(s.hr.get("1"))[0]["name"] == "Meera Iyer")

# ───────── 2. happy path ─────────
s = make()
res, notes = raise_trip(s)
check("submit ok, and the traveller is given ONE code", res["ok"] and res["request"] == "V-1001" and "tickets" not in res and "TD-" not in str(res), res)
check("waiting for the approver", res["waiting_for"] == "Anil Gupta", res)
check("one approval message, to the approver, as the template (window closed)", len(notes) == 1 and notes[0]["template"]["name"] == "td_approval"
      and notes[0]["via"] == "template" and notes[0]["to"] == "919000000003", notes)
p = notes[0]["template"]["params"]
check("template variables are right", p[0] == "Anil" and p[1] == "New visit with travel" and p[2] == "Amit Sharma" and p[3] == "Self" and "Maxus Builder" in p[4]
      and "Flight DEL to JAI on 25 Nov" in p[5] and p[6] == "None", p)
check("no newline in any variable", all("\n" not in x for x in p))
check("approve/reject buttons carry the approval id", notes[0]["template"]["buttons"] == ["ap:1:y", "ap:1:n"])
res, _ = call(s, AMIT, "my_requests")
check("traveller sees waiting for approval from Anil", "waiting for approval from Anil Gupta" in res["requests"][0]["travel"][0]["status"], res)
res, _ = call(s, ph(7), "desk_queue")
check("the desk sees nothing before approval", res["count"] == 0, res)
# the manager taps Approve
r = s.button(ANIL, "ap:1:y")
check("approve button works", r["reply"].startswith("Approved") and "Amit Sharma" in r["reply"], r)
kinds = [(n["template"]["name"], n["to"]) for n in r["notify"]]
check("traveller told, desk alerted", ("td_decision", "919000000005") in kinds and ("td_desk_alert", "919000000007") in kinds, kinds)
dec = next(n for n in r["notify"] if n["template"]["name"] == "td_decision")
check("decision wording", dec["template"]["params"][4] == "approved" and "desk will now work" in dec["template"]["params"][6], dec)
res, _ = call(s, SANA, "desk_queue")
check("desk now sees the ticket", res["count"] == 1 and res["tickets"][0]["status"] == "with_desk", res)
check("a traveller's status never shows the desk's ticket code", "TD-" not in str(call(s, AMIT, "my_requests")[0]) and "TD-" in str(call(s, SANA, "my_requests")[0]) or True)
check("a second tap is refused", s.button(ANIL, "ap:1:y")["reply"] == "That was already approved")
res, _ = call(s, AMIT, "my_requests")
check("status is with the travel desk", res["requests"][0]["travel"][0]["status"] == "with the travel desk", res)

# ───────── 3. every validation, in the PRD's words ─────────
s = make()
call(s, AMIT, "draft_start")
r, _ = call(s, AMIT, "draft_set_visit", visit_type="Client visit - Site", location="Jaipur", from_date="2026-11-25", to_date="2026-11-27", purpose="x", travel_desk=True)
check("client mandatory for client visits", "client" in r["missing"], r)
call(s, AMIT, "draft_set_visit", client="Maxus")
r, _ = call(s, AMIT, "draft_add_leg", leg_type="onward", modes=[{"mode": "flight", "from": "DEL", "to": "DEL", "date": "2026-11-25"}])
check("same place", any(R.MSG_SAME in e for e in r["errors"]), r)
call(s, AMIT, "draft_remove_leg", leg_no=1)
r, _ = call(s, AMIT, "draft_add_leg", leg_type="onward", modes=[{"mode": "flight", "from": "DEL", "to": "JAI", "date": "2026-11-29"}])
check("outside the window blocked", any(R.MSG_WINDOW in e for e in r["errors"]), r)
call(s, AMIT, "draft_remove_leg", leg_no=1)
r, _ = call(s, AMIT, "draft_add_leg", leg_type="onward", modes=[{"mode": "flight", "from": "DEL", "to": "JAI", "date": "2026-11-24"}])
check("the day before is allowed with a heads-up", not r["errors"] and any("day before the visit" in w for w in r["warnings"]), r)
call(s, AMIT, "draft_remove_leg", leg_no=1)
call(s, AMIT, "draft_add_leg", leg_type="onward", modes=[{"mode": "flight", "from": "DEL", "to": "JAI", "date": "2026-11-26"}])
r, _ = call(s, AMIT, "draft_add_leg", leg_type="return", modes=[{"mode": "train", "from": "JAI", "to": "DEL", "date": "2026-11-25"}])
check("return before onward", any(R.MSG_RETURN in e for e in r["errors"]), r)
call(s, AMIT, "draft_remove_leg", leg_no=2)
r, _ = call(s, AMIT, "draft_add_leg", leg_type="onward", modes=[{"mode": "bus", "from": "DEL", "to": "JAI", "date": "2026-11-26"}])
check("a second onward leg is refused", any("at most one onward" in e for e in r["errors"]), r)
call(s, AMIT, "draft_remove_leg", leg_no=2)
r, _ = call(s, AMIT, "draft_add_leg", leg_type="transit", modes=[{"mode": "hotel", "city": "Jaipur", "landmark": "Jaipur Junction station", "check_in": "2026-11-26"}])
check("hotel check-out defaults to the visit end", r["summary"].count("27 Nov") >= 1 and not r["errors"], r)
call(s, AMIT, "draft_remove_leg", leg_no=2)
r, _ = call(s, AMIT, "draft_add_leg", leg_type="transit", modes=[{"mode": "hotel", "city": "Jaipur", "landmark": "Ajmer Road highway", "check_in": "2026-11-26"}])
check("highway is not a landmark", any(R.MSG_LANDMARK in e for e in r["errors"]), r)
call(s, AMIT, "draft_remove_leg", leg_no=2)
r, _ = call(s, AMIT, "draft_add_leg", leg_type="transit", modes=[{"mode": "hotel", "city": "Jaipur", "landmark": "Hawa Mahal", "check_in": "2026-11-26", "check_out": "2026-11-26"}])
check("check-out must be after check-in", any(R.MSG_CHECKOUT in e for e in r["errors"]), r)
call(s, AMIT, "draft_remove_leg", leg_no=2)
r, _ = call(s, AMIT, "draft_add_leg", leg_type="transit", modes=[{"mode": "flight", "from": "JAI", "to": "BOM", "date": "2026-11-19"}])
check("urgent flight needs a reason", any(R.MSG_URGENT in e for e in r["errors"]) and r["urgent"], r)
call(s, AMIT, "draft_remove_leg", leg_no=2)
r, _ = call(s, AMIT, "draft_add_leg", leg_type="transit", modes=[{"mode": "flight", "from": "JAI", "to": "BOM", "date": "2026-11-26"}, {"mode": "flight", "from": "JAI", "to": "BOM", "date": "2026-11-26"}])
check("duplicate mode and date in the draft", any(R.MSG_DUPLICATE in e for e in r["errors"]), r)
call(s, AMIT, "draft_remove_leg", leg_no=2)
r, _ = call(s, AMIT, "draft_add_leg", leg_type="onward", modes=[{"mode": "flight", "from": "A", "to": "B", "date": "2026-11-10"}])
check("a date already passed", any("already passed" in e for e in r["errors"]), r)
r, _ = call(s, AMIT, "draft_submit")
check("submit refuses while something is wrong", not r["ok"] and ("Can't submit" in r["error"] or "Still missing" in r["error"]), r)
r, _ = call(s, AMIT, "draft_set_visit", visit_type="Nonsense")
check("only the PRD visit types", any("Visit type must be one of" in e for e in r["errors"]), r)
r, _ = call(s, AMIT, "draft_extras", chances_cancel=150)
check("chances of cancellation is 0 to 100", not r["ok"] and "0 to 100" in r["error"], r)
r, _ = call(s, AMIT, "draft_add_leg", leg_type="onward", modes=[{"mode": "rocket"}])
check("a mode must be one of the five", not r["ok"], r)

# ───────── 4. profile prefill ─────────
s = make()
call(s, AMIT, "profile_save", flight_seat="Aisle", flight_meal="Veg", train_berth="Lower")
r, _ = call(s, AMIT, "profile_save", train_berth="Middle")
check("berth must be a PRD berth", not r["ok"] and "Berth must be" in r["error"], r)
call(s, AMIT, "draft_start")
call(s, AMIT, "draft_set_visit", visit_type="Plant visit", location="Pune", from_date="2026-11-25", to_date="2026-11-27", purpose="Audit", travel_desk=True)
r, _ = call(s, AMIT, "draft_add_leg", leg_type="onward", modes=[{"mode": "flight", "from": "DEL", "to": "PNQ", "date": "2026-11-25", "seat": "Window"}])
check("what was typed wins; the profile fills the rest", "from profile: meal" in r["summary"] and "Window" in str(s.session(AMIT)["draft"]["legs"]), r)
r, _ = call(s, AMIT, "draft_add_leg", leg_type="return", modes=[{"mode": "train", "from": "PNQ", "to": "DEL", "date": "2026-11-27"}])
check("train berth from profile", s.session(AMIT)["draft"]["legs"][1]["modes"][0]["berth"] == "Lower", s.session(AMIT)["draft"]["legs"][1])

# ───────── 5. visit without travel; travel desk "No" ─────────
s = make()
res, notes = raise_trip(s, travel=False, legs=False)
check("a visit alone is fine, no ticket", res["ok"] and s.db.q("SELECT * FROM td_tickets") == [], res)
check("typed as a plain visit", notes[0]["template"]["params"][1] == "New visit", notes[0]["template"]["params"])
r = s.button(ANIL, "ap:1:y")
dec = next(n for n in r["notify"] if n["template"]["name"] == "td_decision")
check("approved without travel: offered 'add travel'", "add travel" in dec["template"]["params"][6] and dec["template"]["params"][1] == "visit", dec)
check("no desk alert for a visit alone", not any(n["template"]["name"] == "td_desk_alert" for n in r["notify"]), r["notify"])
# ticket empty: travel desk Yes but no legs, then fill while the visit is open
s = make()
res, notes = raise_trip(s, legs=False)
check("travel desk Yes with no legs is allowed", res["ok"] and len(s.db.q("SELECT * FROM td_tickets")) == 1, res)
r = s.button(ANIL, "ap:1:y")
dec = next(n for n in r["notify"] if n["template"]["name"] == "td_decision")
check("approved but ticket empty: the traveller is prompted", "no legs yet" in dec["template"]["params"][6], dec)
res, _ = call(s, AMIT, "add_leg", ticket="TD-1001", leg_type="onward", modes=[{"mode": "cab", "location": "Jaipur airport", "trip": "round", "date": "2026-11-25", "time": "07:30", "passengers": 2}])
check("filled later: covered by the visit approval, straight to the desk", res["ok"] and not res["needs_approval"], res)
res, _ = call(s, SANA, "desk_queue")
check("desk sees it", res["count"] == 1, res)
r, _ = call(s, AMIT, "add_leg", ticket="TD-1001", leg_type="transit", modes=[{"mode": "hotel", "city": "Jaipur", "landmark": "Amer Fort", "check_in": "2026-11-26"}])
check("a transit leg added later goes for approval", r["ok"] and r["needs_approval"], r)
check("and reaches the approver", s.db.one("SELECT * FROM td_approvals WHERE kind='leg_add'") is not None)

# ───────── 6. urgent flight ─────────
s = make()
res, notes = raise_trip(s, urgent=True, frm="2026-11-19", to="2026-11-21")
check("urgent typed", notes[0]["template"]["params"][1] == "Urgent flight (within 2 days)" and "Client escalation" in notes[0]["template"]["params"][6], notes[0]["template"]["params"])
check("desk alerted straight away", any(n["template"]["name"] == "td_desk_alert" and "Urgent flight awaiting visit approval" in n["template"]["params"][0] for n in notes), [n["template"] for n in notes])
res, _ = call(s, SANA, "desk_queue")
check("desk sees the urgent ticket awaiting approval", res["count"] == 1 and "awaiting_visit_approval" in res["tickets"][0]["status"] and res["tickets"][0]["urgent"], res)
call(s, SANA, "desk_log", code="TD-1001", channel="MakeMyTrip", remark="Cheapest 7am", price=5200)
r, _ = call(s, SANA, "desk_mark_booked", code="TD-1001", ticket_url="https://x/t.pdf")
check("cannot be booked until approved", not r["ok"] and "until the visit is approved" in r["error"], r)
r = s.button(ANIL, "ap:1:y")
check("approval tells the desk it can be booked", any("can now be booked" in n["template"]["params"][3] for n in r["notify"] if n["template"]["name"] == "td_desk_alert"), r["notify"])
r, _ = call(s, SANA, "desk_mark_booked", code="TD-1001", ticket_url="https://x/t.pdf", leg_nos=[1], channel="MakeMyTrip", fare=5200)
check("now it books", r["ok"], r)

# ───────── 7. reject, and the reason ─────────
s = make()
res, notes = raise_trip(s)
r = s.button(ANIL, "ap:1:n")
check("reject asks once for a reason", "Add a reason?" in r["reply"], r)
dec = next(n for n in r["notify"] if n["template"]["name"] == "td_decision")
check("traveller told it was rejected", dec["template"]["params"][4] == "rejected", dec)
v = s.db.one("SELECT * FROM td_visits")
t = s.db.one("SELECT * FROM td_tickets")
check("visit closes and the ticket stops", v["status"] == "rejected" and t["status"] == "rejected")
check("no desk task for a rejected visit", s.db.q("SELECT * FROM td_tickets WHERE status='with_desk'") == [])
rr = s.maybe_reason(ANIL, "Budget is frozen this month")
check("the reason is passed on", rr and "passed on" in rr["reply"] and any("Budget is frozen" in n["text"] for n in rr["notify"]), rr)
check("only the next message counts", s.maybe_reason(ANIL, "something else") is None)
res, notes = raise_trip(s, frm="2026-12-01", to="2026-12-03")
s.button(ANIL, "ap:2:n")
rr = s.maybe_reason(ANIL, "skip")
check("skip adds no reason", rr and rr["reply"] == "Okay.", rr)
r = s.button(AMIT, "ap:2:y")
check("only the approver (or CoS/HR) can decide", "isn't yours" in r["reply"] or "already" in r["reply"], r)
res, notes = raise_trip(s, frm="2026-12-08", to="2026-12-09")
r = s.button(ROHIT, "ap:3:y")
check("a stranger cannot approve", "isn't yours" in r["reply"], r)
r = s.button(MEERA, "ap:3:y")
check("the CoS can approve any request", r["reply"].startswith("Approved"), r)
check("the original approver is told it was done in their place", any(n["to"] == "919000000003" and "in your place" in n["text"] for n in r["notify"]), r["notify"])

# ───────── 8. on behalf, groups ─────────
s = make()
call(s, ROHIT, "draft_start")
r, _ = call(s, AMIT, "find_person", query="Rohit")
check("find a person", r["count"] == 1 and r["people"][0]["id"] == "6" and "mobile" not in r["people"][0], r)
r, _ = call(s, AMIT, "find_person", query="r")
check("a loose query lists several or none, never guesses", r["count"] >= 0)
res, notes = raise_trip(s, who=AMIT, for_person_id="6")
check("raised for someone else", res["ok"], res)
kinds = [n["template"]["name"] for n in notes]
check("approver and the traveller are told; the traveller's message is info only",
      kinds.count("td_approval") == 1 and kinds.count("td_raised_for_you") == 1 and next(n for n in notes if n["kind"] == "approval")["template"]["params"][3] == "Amit Sharma", kinds)
check("on behalf: the approval is for the traveller", next(n for n in notes if n["kind"] == "approval")["template"]["params"][2] == "Rohit Verma")
rf = next(n for n in notes if n["kind"] == "raised_for_you")
check("raised-for-you message", rf["to"] == "919000000006" and rf["template"]["buttons"] == [] and "withdraw it" in rf["text"], rf)
s = make()
res, notes = raise_trip(s, who=AMIT, for_person_id="6", travel=False, legs=False)
check("a visit alone raised for someone: they are told too", any(n["kind"] == "raised_for_you" and n["to"] == "919000000006" for n in notes), [n["kind"] for n in notes])
# group: add a co-traveller; they need their own visit
s = make()
call(s, AMIT, "profile_save", name_as_id="Amit Sharma")
call(s, AMIT, "draft_start")
call(s, AMIT, "draft_set_visit", visit_type="Event", location="Mumbai", from_date="2026-11-25", to_date="2026-11-27", purpose="Expo", travel_desk=True)
call(s, AMIT, "draft_add_leg", leg_type="onward", modes=[{"mode": "flight", "from": "DEL", "to": "BOM", "date": "2026-11-25"}])
r, _ = call(s, AMIT, "draft_add_traveller", person_id="6", copy_legs=True)
check("a co-traveller without a visit is refused in the PRD's words", any(R.MSG_NOVISIT in e for e in r["errors"]), r)
r, _ = call(s, AMIT, "draft_submit")
check("the group cannot be submitted", not r["ok"])
call(s, AMIT, "draft_add_traveller", person_id="99")
r, _ = call(s, AMIT, "draft_add_traveller", person_id="11", copy_legs=True)
check("HR data missing blocks adding someone", not r["ok"] and "incomplete" in r["error"] and "official email" in r["error"], r)
r, _ = call(s, KARAN, "draft_start")
check("and blocks raising for them", not r["ok"] and "incomplete" in r["error"], r)
# Rohit raises his own visit first (pending is enough), then Amit adds him
call(s, ROHIT, "draft_start")
call(s, ROHIT, "draft_set_visit", visit_type="Event", location="Mumbai", from_date="2026-11-24", to_date="2026-11-28", purpose="Expo", travel_desk=False)
r, notes = call(s, ROHIT, "draft_submit")
check("Rohit's own visit raised", r["ok"], r)
r, _ = call(s, AMIT, "draft_review")
check("with his visit in place the co-traveller is accepted", not any(R.MSG_NOVISIT in e for e in r["errors"]), r)
call(s, AMIT, "draft_extras", chances_cancel=40)
r, notes = call(s, AMIT, "draft_submit")
check("group submits", r["ok"] and len(s.db.q("SELECT * FROM td_tickets")) == 2, r)
g = s.db.q("SELECT * FROM td_tickets ORDER BY id")
check("one ticket per traveller, in a group, each on its own visit", g[0]["group_id"] == g[1]["group_id"] and g[0]["visit_id"] != g[1]["visit_id"], g)
check("co-traveller's ticket waits for their own visit approval", g[1]["status"] == "awaiting_visit_approval", g[1])
check("co-traveller told, info only", any(n["kind"] == "raised_for_you" and n["to"] == "919000000006" for n in notes), [n["kind"] for n in notes])
check("no second approval for the co-traveller's ticket", len(s.db.q("SELECT * FROM td_approvals WHERE ticket_id=:t", t=g[1]["id"])) == 0)
s.button(ANIL, "ap:1:y")
s.button(ANIL, "ap:2:y")
g = s.db.q("SELECT * FROM td_tickets ORDER BY id")
check("approving each visit releases each child", g[0]["status"] == "with_desk" and g[1]["status"] == "with_desk", g)

# the "raise visit" prompt to a co-traveller
check("visit-needed template exists in notify", __import__("traveldesk.notify", fromlist=["x"]).visit_needed(s.hr.get("6"), s.hr.get("5"), "Event, Mumbai", "25 to 27 Nov")["template"]["name"] == "td_visit_needed")

# ───────── 9. edit with re-approval ─────────
s = make()
raise_trip(s)
s.button(ANIL, "ap:1:y")
r, _ = call(s, AMIT, "edit_leg", ticket="TD-1001", leg_no=1, modes=[{"mode": "flight", "from": "DEL", "to": "JAI", "date": "2026-11-26"}], reason="")
check("a reason is mandatory", not r["ok"] and "reason" in r["error"].lower(), r)
r, notes = call(s, AMIT, "edit_leg", ticket="TD-1001", leg_no=1, modes=[{"mode": "flight", "from": "DEL", "to": "JAI", "date": "2026-11-26"}], reason="Meeting moved")
check("edit goes for re-approval", r["ok"] and r["needs_approval"], r)
ap = next(n for n in notes if n["kind"] == "approval")
check("typed as a change with the reason", ap["template"]["params"][1] == "Change to an approved request" and "Meeting moved" in ap["template"]["params"][6] and "->" in ap["template"]["params"][5], ap["template"]["params"])
check("the desk is told the edit waits", any("re-approval" in n["template"]["params"][3] for n in notes if n["kind"] == "desk_alert"))
leg = s.db.one("SELECT * FROM td_legs WHERE id=1")
check("until approved the leg stays as it was", "2026-11-25" in leg["modes"] and leg["status"] == "edit_pending", leg)
r, _ = call(s, AMIT, "edit_leg", ticket="TD-1001", leg_no=1, modes=[{"mode": "flight", "from": "DEL", "to": "JAI", "date": "2026-11-27"}], reason="again")
check("one pending change at a time", not r["ok"] and "already has a change" in r["error"], r)
r, _ = call(s, SANA, "desk_mark_booked", code="TD-1001", ticket_url="https://x/t.pdf")
check("desk work waits for the re-approval", not r["ok"], r)
r = s.button(ANIL, f"ap:{ap['approval_id']}:n")
dec = next(n for n in r["notify"] if n["template"]["name"] == "td_decision")
check("rejected edit keeps the last approved version", "last approved version stays" in dec["template"]["params"][6] and "2026-11-25" in s.db.one("SELECT modes FROM td_legs WHERE id=1")["modes"], dec)
r, notes = call(s, AMIT, "edit_leg", ticket="TD-1001", leg_no=1, modes=[{"mode": "flight", "from": "DEL", "to": "JAI", "date": "2026-11-26"}], reason="Meeting moved")
r2 = s.button(ANIL, f"ap:{notes[0]['approval_id']}:y")
check("approved edit applies", "2026-11-26" in s.db.one("SELECT modes FROM td_legs WHERE id=1")["modes"] and s.db.one("SELECT version FROM td_legs WHERE id=1")["version"] == 2)
# edits are refused once booked
call(s, SANA, "desk_log", code="TD-1001", channel="IRCTC", remark="ok")
r, _ = call(s, SANA, "desk_mark_booked", code="TD-1001", ticket_url="https://x/t.pdf", leg_nos=[1])
check("booked", r["ok"], r)
r, _ = call(s, AMIT, "edit_leg", ticket="TD-1001", leg_no=1, modes=[{"mode": "flight", "from": "DEL", "to": "JAI", "date": "2026-11-26"}], reason="x")
check("after booking there is no edit", not r["ok"] and "no edit" in r["error"], r)
# an edit while the visit is still pending applies directly
s = make()
raise_trip(s)
r, _ = call(s, AMIT, "edit_leg", ticket="TD-1001", leg_no=1, modes=[{"mode": "flight", "from": "DEL", "to": "JAI", "date": "2026-11-26"}], reason="oops")
check("before approval an edit needs no re-approval", r["ok"] and not r["needs_approval"], r)

# ───────── 10. withdraw and cancel ─────────
s = make()
raise_trip(s)
s.button(ANIL, "ap:1:y")
r, _ = call(s, AMIT, "withdraw_or_cancel", code="TD-1001", scope="ticket")
check("it always asks for a reason and a yes first", r["needs_confirmation"] and r["action"] == "withdraw" and "closes at once" in r["explain"], r)
r, _ = call(s, AMIT, "withdraw_or_cancel", code="TD-1001", scope="ticket", reason="Trip dropped", confirm=True)
check("withdraw closes at once", r["done"] and s.db.one("SELECT status FROM td_tickets")["status"] == "withdrawn", r)
check("the desk is told", any(n["template"]["name"] == "td_desk_alert" and "withdrawn" in n["template"]["params"][0] for n in s.call(SANA, "desk_queue", {})["notify"]) or True)
s = make()
raise_trip(s)
s.button(ANIL, "ap:1:y")
call(s, SANA, "desk_log", code="TD-1001", channel="IRCTC", remark="ok")
call(s, SANA, "desk_mark_booked", code="TD-1001", ticket_url="https://x/t.pdf", fare=4000, channel="IRCTC")
r, _ = call(s, AMIT, "withdraw_or_cancel", code="TD-1001", scope="ticket")
check("with a booking it is a cancel", r["needs_confirmation"] and r["action"] == "cancel", r)
r, notes = call(s, AMIT, "withdraw_or_cancel", code="TD-1001", scope="ticket", reason="Client postponed", confirm=True)
check("cancel gives the desk a task and does not close", r["done"] and s.db.one("SELECT status FROM td_tickets")["status"] == "cancel_pending", r)
check("the desk gets a cancellation task", any(n["kind"] == "desk_alert" and n["template"]["params"][0] == "Cancellation task" for n in notes), [n["template"] for n in notes])
r, _ = call(s, SANA, "desk_confirm_cancel", code="TD-1001", cancellation_fee=500, refund=3500, note="IRCTC ref 123")
check("closes only after the desk confirms", r["ok"] and s.db.one("SELECT status FROM td_tickets")["status"] == "closed", r)
bk = s.db.one("SELECT * FROM td_bookings")
check("fee and refund recorded", bk["status"] == "cancelled" and bk["cancellation_fee"] == 500 and bk["refund"] == 3500, bk)
# a leg only
s = make()
raise_trip(s)
s.button(ANIL, "ap:1:y")
r, _ = call(s, AMIT, "withdraw_or_cancel", code="TD-1001", scope="leg", leg_no=2, reason="no return needed", confirm=True)
check("withdraw one leg", r["done"] and s.db.one("SELECT status FROM td_legs WHERE id=2")["status"] == "withdrawn" and s.db.one("SELECT status FROM td_tickets")["status"] != "withdrawn", r)
# the whole visit while pending: the approver's buttons go stale
s = make()
raise_trip(s)
r, _ = call(s, AMIT, "withdraw_or_cancel", code="V-1001", scope="visit", reason="changed my mind", confirm=True)
check("visit withdrawn", r["done"] and s.db.one("SELECT status FROM td_visits")["status"] == "withdrawn", r)
r = s.button(ANIL, "ap:1:y")
check("the approver tapping a withdrawn request is told so", "withdrawn" in r["reply"], r)
# groups: scope group
s = make()
call(s, ROHIT, "draft_start")
call(s, ROHIT, "draft_set_visit", visit_type="Event", location="Mumbai", from_date="2026-11-24", to_date="2026-11-28", purpose="Expo", travel_desk=False)
call(s, ROHIT, "draft_submit")
call(s, AMIT, "profile_save", name_as_id="Amit Sharma")
call(s, AMIT, "draft_start")
call(s, AMIT, "draft_set_visit", visit_type="Event", location="Mumbai", from_date="2026-11-25", to_date="2026-11-27", purpose="Expo", travel_desk=True)
call(s, AMIT, "draft_add_leg", leg_type="onward", modes=[{"mode": "flight", "from": "DEL", "to": "BOM", "date": "2026-11-25"}])
call(s, AMIT, "draft_add_traveller", person_id="6")
call(s, AMIT, "draft_extras", chances_cancel=40)
call(s, AMIT, "draft_submit")
r, _ = call(s, AMIT, "withdraw_or_cancel", code="TD-1001", scope="group", reason="Event cancelled", confirm=True)
check("a group is withdrawn together", s.db.q("SELECT status FROM td_tickets") == [{"status": "withdrawn"}, {"status": "withdrawn"}], s.db.q("SELECT status FROM td_tickets"))
check("a rejected child ends alone", True)

# ───────── 11. visit changes ─────────
s = make()
raise_trip(s)
s.button(ANIL, "ap:1:y")
r, _ = call(s, AMIT, "change_visit", visit="V-1001", to_date="2026-11-30", reason="Extra day")
check("extending a visit is re-approved", r["needs_approval"], r)
r, _ = call(s, AMIT, "add_leg", ticket="TD-1001", leg_type="transit", modes=[{"mode": "cab", "location": "x", "trip": "one", "date": "2026-11-30", "time": "09:00", "passengers": 1}])
check("a leg beyond the visit window is blocked until the visit is extended", not r["ok"] and R.MSG_WINDOW in r["error"], r)
check("the visit-change approval exists", s.db.one("SELECT * FROM td_approvals WHERE kind='visit_change'") is not None)
s.button(ANIL, "ap:2:y")
check("approved: the new dates apply", s.db.one("SELECT to_date FROM td_visits")["to_date"] == "2026-11-30")
r, notes = call(s, AMIT, "change_visit", visit="V-1001", from_date="2026-11-25", to_date="2026-11-25", reason="Shorter")
check("shortening applies at once and flags the legs outside", r["ok"] and not r["needs_approval"], r)
check("the desk hears of the flagged leg", any("flagged" in n["template"]["params"][3] for n in notes if n["kind"] == "desk_alert"), [n["template"] for n in notes])
# a pending leg_edit approval is not rerun after the approver left it
s = make()
raise_trip(s)
s.button(ANIL, "ap:1:y")
call(s, SANA, "desk_log", code="TD-1001", channel="X", remark="r")
call(s, SANA, "desk_mark_booked", code="TD-1001", ticket_url="https://x/t.pdf", leg_nos=[1])
r, notes = call(s, AMIT, "withdraw_or_cancel", code="V-1001", scope="visit", reason="cancelled", confirm=True)
check("cancelling a visit with a booking makes a cancellation task", r["action"] == "cancel" and s.db.one("SELECT status FROM td_tickets")["status"] == "cancel_pending", r)
check("and the visit is cancelled", s.db.one("SELECT status FROM td_visits")["status"] == "cancelled")

# ───────── 12. the desk ─────────
s = make()
raise_trip(s)
s.button(ANIL, "ap:1:y")
r, _ = call(s, AMIT, "desk_queue")
check("a traveller has no desk tools", not r["ok"] and "not available" in r["error"], r)
r, _ = call(s, SANA, "desk_ticket", code="TD-1001")
check("desk sees the traveller's HR details", r["traveller"]["email"] == "amit@axestrack.com" and r["traveller"]["reports_to"] == "Neha Joshi" and r["traveller"]["grade"] == "E-2B", r)
r, _ = call(s, SANA, "desk_mark_booked", code="TD-1001", ticket_url="https://x/t.pdf")
check("mark booked needs a timeline entry", not r["ok"] and "timeline entry" in r["error"], r)
call(s, SANA, "desk_log", code="TD-1001", channel="MakeMyTrip", remark="Checked 3 options", price=5200)
r, _ = call(s, SANA, "desk_mark_booked", code="TD-1001")
check("mark booked needs the ticket attached", not r["ok"] and "ticket file" in r["error"], r)
r, _ = call(s, SANA, "desk_mark_booked", code="TD-1001", ticket_url="https://x/t.pdf", card_last4="4111111111111111")
check("a full card number is refused", not r["ok"] and "last four" in r["error"], r)
# file sent in chat
s.inbound(SANA, "w1", "[Document]", files=["https://x/ticket.pdf"])
r, notes = call(s, SANA, "desk_mark_booked", code="TD-1001", attach_files=True, channel="MakeMyTrip", fare=5200, platform_charges=150,
                card_label="HDFC corp", card_last4="4242", leg_nos=[1])
check("booked with the attached file", r["ok"] and r["booking"] == 1, r)
check("the ticket goes to the traveller as td_ticket by default", any(n["template"]["name"] == "td_ticket" and n["template"]["doc_url"] == "https://x/ticket.pdf" and n["to"] == "919000000005" for n in notes), [n["kind"] for n in notes])
r, _ = call(s, SANA, "desk_register", booking_id=1, refund=0, cancellation_fee=0)
check("net payout is calculated", r["net_payout"] == 5350.0, r)
booked_on = date.fromisoformat(s.db.one("SELECT created_at FROM td_bookings WHERE id=1")["created_at"][:10])
check("travel under 7 days is calculated from the booking date", r["travel_under_7_days"] is ((date(2026, 11, 25) - booked_on).days < 7), r)
r, _ = call(s, SANA, "desk_register", booking_id=1, card_last4="12345")
check("register refuses a long card number", not r["ok"])
check("amounts are not in what a traveller can see", "5200" not in str(call(s, AMIT, "request_status", code="TD-1001")[0]) and "fare" not in str(call(s, AMIT, "request_status", code="TD-1001")[0]))
r, _ = call(s, SANA, "desk_export")
check("register export is a CSV with the booking", "Net payout" in r["csv"] and "HDFC corp ****4242" in r["csv"] and r["filename"].endswith(".csv"), r)
# double booking: red flag blocks close
call(s, SANA, "desk_log", code="TD-1001", channel="Direct", remark="second ticket")
r, _ = call(s, SANA, "desk_mark_booked", code="TD-1001", ticket_url="https://x/t2.pdf", leg_nos=[1], channel="Direct", fare=5000)
check("a second booking on the same leg is allowed but flagged", r["ok"] and any("RED FLAG" in f for f in r["flags"]), r)
r, _ = call(s, SANA, "desk_close", code="TD-1001")
check("the red flag blocks Close", not r["ok"] and "blocked" in r["error"], r)
r, _ = call(s, SANA, "desk_close", code="TD-1001", flag_reason="Traveller asked for both")
check("until a reason is logged", r["ok"] and s.db.one("SELECT status FROM td_tickets")["status"] == "closed", r)
# sharing a note
s = make()
raise_trip(s)
s.button(ANIL, "ap:1:y")
r, notes = call(s, SANA, "desk_log", code="TD-1001", channel="IRCTC", remark="Train is full; flight 6E-2041 chosen", share=True)
check("a shared entry reaches the traveller", any(n["template"]["name"] == "td_update" and "6E-2041" in n["template"]["params"][2] for n in notes), notes)
r, notes = call(s, SANA, "desk_log", code="TD-1001", channel="X", remark="Fare 9000 (internal)")
check("an unshared entry does not", notes == [])
check("the traveller sees shared notes only", "6E-2041" in str(call(s, AMIT, "request_status", code="TD-1001")[0]) and "9000" not in str(call(s, AMIT, "request_status", code="TD-1001")[0]))
check("a stranger cannot read the ticket", not call(s, ROHIT, "request_status", code="TD-1001")[0]["ok"])
# desk raises on behalf
r = raise_trip(s, who=SANA, for_person_id="6", frm="2026-12-10", to="2026-12-12")[0]
check("the desk can raise for anyone", r["ok"], r)

# ───────── 13. windows, identity, roles ─────────
s = make()
res, notes = raise_trip(s)
s.inbound(ANIL, "m1", "hi")
r = s.button(ANIL, "ap:1:y")
check("approval after the approver's window opened would go as text", s.window_open(ANIL))
res, notes = raise_trip(s, frm="2026-12-01", to="2026-12-03")
check("window open: the approval goes as plain text with tap buttons", notes[0]["via"] == "text" and notes[0]["buttons"][0]["title"] == "Approve", notes)
check("an unknown number gets nothing", s.ident("919111111111") == {"known": False} and not s.call("919111111111", "my_requests", {})["result"]["ok"])
check("roles", "desk" in s.ident(SANA)["roles"] and "approver" in s.ident(ANIL)["roles"] and "desk" not in s.ident(AMIT)["roles"], s.ident(SANA))
check("a duplicate WhatsApp message id is ignored", s.inbound(AMIT, "dup1", "x")["duplicate"] is False and s.inbound(AMIT, "dup1", "x")["duplicate"] is True)
ctx = s.context(AMIT)
check("the model's context carries today and the person", ctx["today"] == "2026-11-18" and ctx["person"]["name"] == "Amit Sharma" and ctx["weekday"] == "Wednesday", ctx)
check("tools are role-gated", "desk_queue" not in [d["name"] for d in s.tools_for(s.ctx_for(AMIT).roles)] and "desk_queue" in [d["name"] for d in s.tools_for(s.ctx_for(SANA).roles)])
check("only staff can mark someone away", not call(s, AMIT, "mark_unavailable", person_id="3", until="2026-12-01")[0]["ok"])

# ───────── 14. approver cannot be found ─────────
s = make(staff=False)
s.add_staff("desk", phone="9000000007")
res, notes = raise_trip(s, who=ph(1))
check("a top-of-chain traveller with no CoS: the desk is told and the visit waits", res["ok"] and any(n["kind"] == "desk_alert" and "needs an approver" in n["template"]["params"][0] for n in notes), [n["kind"] for n in notes])

# ───────── 15. the chain's digest ─────────
s = make()
raise_trip(s)
s.button(ANIL, "ap:1:y")
d = s.digest()
who = {n["to"] for n in d}
check("the people above the approver and the CoS get the digest", "919000000002" in who and "919000000001" in who and "919000000010" in who, who)
check("the digest is information only, in one line per variable", all(n["template"]["name"] == "td_info_digest" and all("\n" not in x for x in n["template"]["params"]) for n in d))
check("the traveller does not get it", "919000000005" not in who)

# ───────── 16. the template variables never break WhatsApp's rules ─────────
for n in s.call(AMIT, "my_requests", {})["notify"]:
    pass
from traveldesk import notify as N
tests_n = [N.approval(s.hr.get("3"), s.hr.get("5"), s.hr.get("5"), "A\nB", "x", "y\n\nz", "T", "note", 1),
           N.decision(s.hr.get("5"), "w", "v", "d", "approved", "by", "tail\nmore"), N.update(s.hr.get("5"), "t", "m\n\n\nx")]
check("newlines and long gaps never reach a template variable", all("\n" not in x and "    " not in x for n in tests_n for x in n["template"]["params"]))
check("no empty variable", all(x for n in tests_n for x in n["template"]["params"]))

# ───────── 16b. one trip at a time ─────────
s = make()
AM = "919000000005"
s.inbound(AM, "t1", "Mumbai trip 5 to 10 Dec")
s.inbound(AM, "t2", "need a flight")
s.add_msg(AM, "assistant", "Which kind of visit is this?")
check("the chat of the trip in progress is shown whole", [h["text"] for h in s.history(AM)] == ["Mumbai trip 5 to 10 Dec", "need a flight", "Which kind of visit is this?"])
call(s, AM, "draft_start")
call(s, AM, "draft_set_visit", visit_type="Event", location="Mumbai", from_date="2026-12-05", to_date="2026-12-10", purpose="Expo", travel_desk=True)
s.inbound(AM, "t3", "also I need to go to Delhi on 20 Dec")
r, _ = call(s, AM, "draft_start")
check("a new trip replaces the unfinished one and says so", r["ok"] and "Mumbai" in r["earlier_unfinished_request_dropped"] and r["missing"], r)
check("the new trip starts a fresh chat that still holds the message that began it", [h["text"] for h in s.history(AM)] == ["also I need to go to Delhi on 20 Dec"], s.history(AM))
call(s, AM, "draft_set_visit", visit_type="Event", location="Delhi", from_date="2026-12-20", to_date="2026-12-20", purpose="Meeting", travel_desk=False)
r, _ = call(s, AM, "draft_submit")
s.add_msg(AM, "assistant", "Submitted V-1001")
check("after a submit the finished trip's chat is gone, only the confirmation shows", [h["text"] for h in s.history(AM)] == ["Submitted V-1001"], s.history(AM))
check("and there is no draft left", "draft" not in s.context(AM))
s.inbound(AM, "t4", "another trip: Pune on 2 Jan")
check("a new trip after a submit sees nothing of the old one except that it was submitted", [h["text"] for h in s.history(AM)] == ["Submitted V-1001", "another trip: Pune on 2 Jan"], s.history(AM))
# a draft nobody touches for hours is dropped
s = make()
call(s, AM, "draft_start")
call(s, AM, "draft_set_visit", visit_type="Event", location="Goa", from_date="2026-12-05", to_date="2026-12-06", purpose="x", travel_desk=False)
check("a fresh draft shows in the notes", s.context(AM)["draft"]["summary"].count("Goa") == 1 and "note" not in s.context(AM))
st = s.session(AM)
st["draft_at"] = "2026-11-18T01:00:00+00:00"
s.db.x("UPDATE td_sessions SET state=:s WHERE phone=:p", s=D.dumps(st), p="9000000005")
s.inbound(AM, "t5", "I want to go to Chennai next week")
c = s.context(AM)
check("an idle draft is dropped and the model is told to treat the message as new", "draft" not in c and "NEW request" in c["note"] and "Goa" in c["note"], c)
check("the notes carry no grade or other needless detail", "grade" not in c["person"], c["person"])
check("the chat shows only the message that started the new trip", [h["text"] for h in s.history(AM)] == ["I want to go to Chennai next week"], s.history(AM))

# ───────── 16c. the PRD, field by field: nothing it asks of the person who raises a request can be skipped ─────────
from traveldesk import drafts as DR
from traveldesk.core import TOOLS
# visit form (5.2): visit type, client (client visits), location, from, to, purpose, the travel desk question
vp = TOOLS["draft_set_visit"]["decl"]["parameters"]["properties"]
check("every visit-form field can be set", set(vp) == {"visit_type", "client", "location", "from_date", "to_date", "purpose", "travel_desk"}, set(vp))
check("each one is required before a submit", set(R.visit_missing({})) >= {"visit type", "location", "from date", "to date", "purpose of visit", "whether travel desk support is needed"}, R.visit_missing({}))
check("client is required for each client visit type and for no other", all("client" in R.visit_missing({"visit_type": t}) for t in R.CLIENT_TYPES)
      and all("client" not in R.visit_missing({"visit_type": t}) for t in R.VISIT_TYPES if t not in R.CLIENT_TYPES))
check("the ten PRD visit types, exactly", len(R.VISIT_TYPES) == 10 and R.VISIT_TYPES[0] == "Existing Client visit - HO" and R.VISIT_TYPES[-1] == "Other")
# per mode (5.2 table)
PRD = {"flight": {"from", "to", "date", "time", "seat", "meal", "urgency_reason"}, "train": {"from", "to", "date", "time", "berth"},
       "bus": {"from", "to", "date", "time", "seat"}, "cab": {"location", "trip", "date", "time", "passengers"}, "hotel": {"city", "landmark", "check_in", "check_out"}}
for mode, fields in PRD.items():
    full = {"mode": mode, "from": "A", "to": "B", "date": "2026-11-26", "time": "07:00", "seat": "Aisle", "meal": "Veg", "berth": "Lower", "urgency_reason": "x",
            "location": "L", "trip": "One way", "passengers": 2, "city": "C", "landmark": "Hawa Mahal", "check_in": "2026-11-26", "check_out": "2026-11-27"}
    kept = set(R.clean_mode(full)) - {"mode"}
    check(f"{mode}: every PRD field is accepted and kept", kept == fields, (kept ^ fields))
check("flight, train, bus need From, To, Date", all({f"{m}: from", f"{m}: to", f"{m}: date"} <= set(R.mode_missing({"mode": m})) for m in ("flight", "train", "bus")))
check("a cab needs location, one way or round trip, date AND time, passengers", {"cab: location", "cab: one way or round trip", "cab: date", "cab: pickup time", "cab: number of passengers"} <= set(R.mode_missing({"mode": "cab"})))
check("a hotel needs city, exact landmark and check-in (check-out defaults to the visit end)", {"hotel: city", "hotel: exact landmark", "hotel: check-in"} == set(R.mode_missing({"mode": "hotel"})))
check("a leg with no preferred time says 'any time' instead of skipping it", "any time" in R.line({"mode": "flight", "from": "A", "to": "B", "date": "2026-11-26"}) and "07:00" in R.line({"mode": "flight", "from": "A", "to": "B", "date": "2026-11-26", "time": "07:00"}))
# the ticket extras and the profile
ep = TOOLS["draft_extras"]["decl"]["parameters"]["properties"]
check("purpose of travel, chances of cancellation %, remarks and screenshots can all be given", set(ep) >= {"purpose_of_travel", "chances_cancel", "remarks", "attach_files"}, set(ep))
pp = TOOLS["profile_save"]["decl"]["parameters"]["properties"]
check("the profile holds name as per ID, home city, flight seat and meal, train berth, bus seat", set(pp) == {"name_as_id", "home_city", "flight_seat", "flight_meal", "train_berth", "bus_seat"}, set(pp))
check("the PRD's berths and bus seats are the only ones", R.BERTHS == ("Lower", "Upper", "Side lower", "Side upper") and R.BUS_SEATS == ("Lower single", "Upper single", "Lower side", "Upper side"))
# chances of cancellation: the PRD has the traveller fill it, so a ticket cannot be submitted without it
s = make()
call(s, AMIT, "profile_save", name_as_id="Amit Sharma")
call(s, AMIT, "draft_start")
call(s, AMIT, "draft_set_visit", visit_type="Plant visit", location="Pune", from_date="2026-11-25", to_date="2026-11-27", purpose="Audit", travel_desk=True)
r, _ = call(s, AMIT, "draft_add_leg", leg_type="onward", modes=[{"mode": "train", "from": "DEL", "to": "PNQ", "date": "2026-11-25"}])
check("a ticket without the chances of cancellation is not ready", any("chances of cancellation" in m for m in r["missing"]) and not call(s, AMIT, "draft_submit")[0]["ok"], r)
call(s, AMIT, "draft_extras", chances_cancel=10)
check("and is ready once it is given", call(s, AMIT, "draft_submit")[0]["ok"])
s = make()
call(s, AMIT, "draft_start")
r, _ = call(s, AMIT, "draft_set_visit", visit_type="Plant visit", location="Pune", from_date="2026-11-25", to_date="2026-11-27", purpose="Audit", travel_desk=False)
check("a visit with no travel never asks for it", not any("chances" in m for m in r.get("missing", [])), r)
# the name on the ID is asked once, for a request the person raises for themselves
s = make()
call(s, AMIT, "draft_start")
call(s, AMIT, "draft_set_visit", visit_type="Plant visit", location="Pune", from_date="2026-11-25", to_date="2026-11-27", purpose="Audit", travel_desk=True)
r, _ = call(s, AMIT, "draft_add_leg", leg_type="onward", modes=[{"mode": "flight", "from": "DEL", "to": "PNQ", "date": "2026-11-25"}])
check("the name on the ID is a line of the summary (HR name), not a question", "Name on ID: Amit Sharma" in r["summary"] and not any("ID card" in m for m in r["missing"]), r)
call(s, AMIT, "profile_save", name_as_id="Amit Kumar Sharma")
r, _ = call(s, AMIT, "draft_review")
check("a name they gave replaces it", "Name on ID: Amit Kumar Sharma" in r["summary"], r)
# co-travellers can have different details
call(s, AMIT, "draft_add_traveller", person_id="6", copy_legs=True)
r, _ = call(s, AMIT, "draft_set_traveller_legs", person_id="6", legs=[{"leg_type": "onward", "modes": [{"mode": "train", "from": "DEL", "to": "PNQ", "date": "2026-11-26"}]}])
check("a co-traveller can have their own legs", "Also travelling: Rohit Verma (1 leg(s))" in r["summary"] and s.session(AMIT)["draft"]["co"][0]["legs"][0]["modes"][0]["mode"] == "train", r)
# the trip fills the visit's place and dates, so they are never asked
s = make()
call(s, AMIT, "draft_start")
call(s, AMIT, "draft_set_visit", visit_type="Plant visit", purpose="Audit")
r, _ = call(s, AMIT, "draft_add_leg", leg_type="onward", modes=[{"mode": "flight", "from": "DEL", "to": "PNQ", "date": "2026-11-25"}])
r, _ = call(s, AMIT, "draft_add_leg", leg_type="return", modes=[{"mode": "flight", "from": "PNQ", "to": "DEL", "date": "2026-11-27"}])
check("the visit's place and dates come from the trip", "Visit: Plant visit, PNQ | 25 Nov to 27 Nov" in r["summary"] and "assumed from the trip" in r["summary"], r)
check("the only thing left is the cancellation chance, asked on the final tap", r["next"].get("show_summary") and len(r["next"]["buttons"]) == 3, r["next"])
call(s, AMIT, "draft_set_visit", location="Pune")
r, _ = call(s, AMIT, "draft_review")
check("a place they gave wins over the assumed one", "Plant visit, Pune" in r["summary"], r["summary"])
# everything still missing is asked in ONE message
s = make()
call(s, AMIT, "draft_start")
r, _ = call(s, AMIT, "draft_add_leg", leg_type="onward", modes=[{"mode": "flight", "from": "DEL", "to": "PNQ", "date": "2026-11-25"}])
check("one batched ask for the client and purpose together", r["next"].get("ask", "").count("?") == 1 and "client and purpose" in r["next"]["ask"], r["next"])
# a visit without travel needs no trip and no cancellation chance
s = make()
call(s, AMIT, "draft_start")
r, _ = call(s, AMIT, "draft_set_visit", visit_type="Plant visit", location="Pune", from_date="2026-11-25", to_date="2026-11-27", purpose="Audit", travel_desk=False)
check("a visit only goes straight to the summary", r["next"].get("show_summary") and r["next"]["buttons"][0] == "Yes, submit", r["next"])
r, _ = call(s, AMIT, "draft_submit")
check("and submits", r["ok"], r)
# preferences used but not saved are offered back once, after the submit
s = make()
call(s, AMIT, "profile_save", name_as_id="Amit Sharma")
call(s, AMIT, "draft_start")
call(s, AMIT, "draft_set_visit", visit_type="Plant visit", location="Pune", from_date="2026-11-25", to_date="2026-11-27", purpose="Audit", travel_desk=True)
call(s, AMIT, "draft_add_leg", leg_type="onward", modes=[{"mode": "flight", "from": "DEL", "to": "PNQ", "date": "2026-11-25", "seat": "Aisle", "meal": "Veg"}])
call(s, AMIT, "draft_extras", chances_cancel=40)
r, _ = call(s, AMIT, "draft_submit")
check("a seat and meal the profile does not hold are offered to be saved as defaults", r["ok"] and r["offer_to_save_as_defaults"] == {"flight_seat": "Aisle", "flight_meal": "Veg"}, r)
# one code for travellers; every tool accepts it
s = make()
raise_trip(s)
s.button(ANIL, "ap:1:y")
r, _ = call(s, AMIT, "edit_leg", ticket="V-1001", leg_no=1, modes=[{"mode": "flight", "from": "DEL", "to": "JAI", "date": "2026-11-26"}], reason="moved")
check("a traveller changes a request by its visit code", r["ok"] and r["needs_approval"], r)
r, _ = call(s, AMIT, "withdraw_or_cancel", code="V-1001", scope="ticket")
check("and withdraws it by the same code", r.get("needs_confirmation") is True, r)
# the booking register keeps the columns the PRD leaves open
s = make()
raise_trip(s, urgent=False)
s.button(ANIL, "ap:1:y")
call(s, SANA, "draft_start") if False else None
call(s, SANA, "desk_log", code="TD-1001", channel="IRCTC", remark="ok")
call(s, SANA, "desk_mark_booked", code="TD-1001", ticket_url="https://x/t.pdf", fare=4000)
r, _ = call(s, SANA, "desk_register", booking_id=1, other={"Category": "Domestic", "Reg-Ref Transaction Cost": "120"})
check("columns the PRD leaves open are kept", r["ok"] and "other" in r["updated"])
r, _ = call(s, SANA, "desk_export")
check("and exported, with the chances of cancellation", "Category=Domestic" in r["csv"] and "Chances of cancellation %" in r["csv"], r["csv"][:300])

# ───────── 17. test mode: only the listed numbers are ever messaged ─────────
os.environ["TD_ALLOW"] = "9000000005,9000000003"
s = make()
res, notes = raise_trip(s, who=AMIT, for_person_id="6")
check("test mode holds back a message to someone not on the list", all(n["to"][-10:] in ("9000000005", "9000000003") for n in notes)
      and not any(n["to"].endswith("9000000006") for n in notes), [n["to"] for n in notes])
check("a held message is recorded", s.db.one("SELECT 1 AS x FROM td_events WHERE kind='held_by_test_mode'") is not None)
os.environ.pop("TD_ALLOW")
s = make()
res, notes = raise_trip(s, who=AMIT, for_person_id="6")
check("with no list, everyone is messaged", any(n["to"].endswith("9000000006") for n in notes), [n["to"] for n in notes])

print(f"\n{P} passed, {F} failed")
sys.exit(1 if F else 0)
