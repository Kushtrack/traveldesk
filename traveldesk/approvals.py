"""Approvals: asking the approver, applying a decision (visit, leg edit, later transit leg, visit change), handing a
ticket to the desk, and the lists people ask for ("what is pending", "where is my request")."""
from __future__ import annotations

from . import db as D
from . import notify as N
from . import rules as R
from .core import Base, Ctx, Err, S, tool


class Approvals(Base):
    # ── asking ──
    def open_approval(self, ctx: Ctx, kind: str, visit: dict, ticket: dict | None = None, leg: dict | None = None,
                      summary: dict | None = None, typ: str = "New visit with travel", note: str = "None", approver=None):
        trav = self.emp(visit["traveller_id"])
        covering = None
        if approver is None:
            if kind == "visit" and visit.get("approver_id") and not str(visit["approver_id"]).startswith("staff-"):
                approver, covering = self.emp(visit["approver_id"]), visit.get("covered_for")
            else:
                approver, covering = self.approver_of(trav)
        aid = self.db.x(
            "INSERT INTO td_approvals (kind, visit_id, ticket_id, leg_id, approver_id, approver_phone, covering_for, status, summary, created_at) "
            "VALUES (:k,:v,:t,:l,:a,:p,:c,'pending',:s,:n)", k=kind, v=visit["id"], t=ticket["id"] if ticket else None,
            l=leg["id"] if leg else None, a=approver["id"] if approver else None, p=approver["mobile"] if approver else None,
            c=covering, s=D.dumps(summary or {}), n=D.now())
        raiser = self.emp((summary or {}).get("by") or visit["raised_by_id"])
        vline, dates = self.visit_line(visit), self.dates_of(visit)
        travel = (summary or {}).get("what") or (self.travel_line(ticket["id"]) if ticket else "No travel added yet")
        if approver:
            self.notify(ctx, N.approval(approver, trav, raiser, vline, dates, travel, typ, note, aid, covering))
        else:
            # nobody in the chain, no CoS or HR head: the desk is told, and a CoS/HR head added later can still approve
            for role in ("cos", "hr_head"):
                for s in self.staff(role):
                    self.notify(ctx, N.approval(s, trav, raiser, vline, dates, travel, typ, note, aid, None))
            if ticket:
                self.to_desk(ctx, "Visit needs an approver", ticket, f"No approver could be found for {trav['name']}. {vline}")
        self.event(raiser["id"], "approval_asked", f"A-{aid}", kind=kind, approver=approver["id"] if approver else None, covering=covering)
        return self.db.one("SELECT * FROM td_approvals WHERE id=:i", i=aid)

    def _release_to_desk(self, ctx: Ctx, ticket: dict):
        """The visit is approved: the ticket reaches the desk (an urgent one has been there since it was raised)."""
        legs = self.legs_of(ticket["id"])
        if not legs:
            self.db.x("UPDATE td_tickets SET status='empty', updated_at=:n WHERE id=:i", n=D.now(), i=ticket["id"])
            return
        self.db.x("UPDATE td_tickets SET status='with_desk', updated_at=:n WHERE id=:i", n=D.now(), i=ticket["id"])
        self.db.x("UPDATE td_legs SET status='approved', updated_at=:n WHERE ticket_id=:i AND status='pending_approval'", n=D.now(), i=ticket["id"])
        v = self.db.one("SELECT * FROM td_visits WHERE id=:i", i=ticket["visit_id"])
        t = self.db.one("SELECT * FROM td_tickets WHERE id=:i", i=ticket["id"])
        if ticket.get("urgent"):
            self.to_desk(ctx, "Ticket changed", t, f"Visit approved: the urgent flight can now be booked | {self.travel_line(t['id'])}")
        else:
            self.to_desk(ctx, "New ticket", t, f"{self.visit_line(v)} | {self.travel_line(t['id'])}")

    # ── deciding ──
    def _may_decide(self, ctx: Ctx, a: dict) -> bool:
        return bool(ctx.me and (ctx.me["id"] == a["approver_id"] or ctx.roles & {"staff"}))

    def decide_approval(self, ctx: Ctx, approval_id: int, approve: bool, note: str = "") -> dict:
        a = self.db.one("SELECT * FROM td_approvals WHERE id=:i", i=approval_id)
        if not a:
            raise Err("I can't find that approval")
        if not self._may_decide(ctx, a):
            raise Err("That approval isn't yours to decide")
        if a["status"] != "pending":
            raise Err({"approved": "That was already approved", "rejected": "That was already rejected",
                       "withdrawn": "That request was withdrawn, so there is nothing to decide",
                       "superseded": "That request has changed since; a new approval was sent if one is needed"}.get(a["status"], "That is already closed"))
        visit = self.db.one("SELECT * FROM td_visits WHERE id=:i", i=a["visit_id"])
        if visit["status"] in ("withdrawn", "cancelled", "rejected") and a["kind"] == "visit":
            raise Err("That request was withdrawn, so there is nothing to decide")
        me = ctx.me
        stand_in = a["approver_id"] and a["approver_id"] != me["id"]
        with self.db.tx():
            self.db.x("UPDATE td_approvals SET status=:s, decided_by=:d, decided_at=:t, note=:n WHERE id=:i",
                      s="approved" if approve else "rejected", d=me["id"], t=D.now(), n=note or None, i=a["id"])
            self._apply(ctx, a, visit, approve, me, note)
            self.event(me["id"], "approved" if approve else "rejected", f"A-{a['id']}", kind=a["kind"], stand_in=bool(stand_in))
        if stand_in and a["approver_id"] and not str(a["approver_id"]).startswith("staff-"):
            orig = self.hr.get(a["approver_id"])
            if orig:
                self.notify(ctx, N.update(orig, self.visit_line(visit) + ", " + self.dates_of(visit),
                                          f"{me['name']} {'approved' if approve else 'rejected'} the request in your place."))
        return {"decided": "approved" if approve else "rejected", "kind": a["kind"], "visit": R.code("V", visit["id"])}

    def _tell_requester(self, ctx: Ctx, a: dict, visit: dict, what: str, outcome: str, by: str, tail: str):
        s = D.loads(a["summary"], {})
        raiser = self.hr.get(s.get("by") or visit["raised_by_id"])
        trav = self.hr.get(visit["traveller_id"])
        vl, dates = self.visit_line(visit), self.dates_of(visit)
        seen = set()
        for p in (raiser, trav):
            if p and p["id"] not in seen:
                seen.add(p["id"])
                self.notify(ctx, N.decision(p, what, vl, dates, outcome, by, tail))

    def _apply(self, ctx: Ctx, a: dict, visit: dict, approve: bool, me: dict, note: str):
        kind, now = a["kind"], D.now()
        out = "approved" if approve else "rejected"
        if kind == "visit":
            tickets = self.db.q("SELECT * FROM td_tickets WHERE visit_id=:v AND status NOT IN ('withdrawn','closed','rejected')", v=visit["id"])
            if approve:
                self.db.x("UPDATE td_visits SET status='approved', decided_by=:d, decided_at=:t, decision_note=:n, updated_at=:t WHERE id=:i",
                          d=me["id"], t=now, n=note or None, i=visit["id"])
                has_legs = False
                for t in tickets:
                    self._release_to_desk(ctx, t)
                    has_legs = has_legs or bool(self.legs_of(t["id"]))
                if has_legs:
                    tail = "The travel desk will now work on your ticket."
                elif visit["travel_desk"]:
                    tail = 'Your ticket has no legs yet. Reply here with "add travel" to add them.'
                else:
                    tail = 'If you need travel, reply here with "add travel".'
                self._tell_requester(ctx, a, visit, "visit and travel request" if visit["travel_desk"] else "visit", out, me["name"], tail)
            else:
                self.db.x("UPDATE td_visits SET status='rejected', decided_by=:d, decided_at=:t, decision_note=:n, updated_at=:t WHERE id=:i",
                          d=me["id"], t=now, n=note or None, i=visit["id"])
                for t in tickets:
                    seen_by_desk = t["urgent"]
                    self.db.x("UPDATE td_tickets SET status='rejected', closed_reason='Visit rejected', updated_at=:n WHERE id=:i", n=now, i=t["id"])
                    self.db.x("UPDATE td_legs SET status='rejected', updated_at=:n WHERE ticket_id=:i", n=now, i=t["id"])
                    if seen_by_desk:
                        self.to_desk(ctx, "Ticket withdrawn", t, "Visit rejected by the approver")
                self._tell_requester(ctx, a, visit, "visit and travel request", out, me["name"],
                                     f"Reason: {note}" if note else "The visit and its ticket are closed.")
        elif kind == "leg_edit":
            leg = self.db.one("SELECT * FROM td_legs WHERE id=:i", i=a["leg_id"])
            t = self.db.one("SELECT * FROM td_tickets WHERE id=:i", i=a["ticket_id"])
            if approve and leg and leg["pending"]:
                self.db.x("UPDATE td_legs SET modes=:m, snapshot=:m, pending=NULL, status='approved', version=version+1, updated_at=:n WHERE id=:i",
                          m=leg["pending"], n=now, i=leg["id"])
                self._tell_requester(ctx, a, visit, "change to your travel request", out, me["name"], "The updated details are now with the desk.")
                self.to_desk(ctx, "Ticket changed", t, f"Edit approved by {me['name']} | {self.travel_line(t['id'])}")
            else:
                self.db.x("UPDATE td_legs SET pending=NULL, status='approved', updated_at=:n WHERE id=:i", n=now, i=a["leg_id"])
                self._tell_requester(ctx, a, visit, "change to your travel request", out, me["name"], "Your last approved version stays as it was.")
                self.to_desk(ctx, "Ticket changed", t, "Edit rejected: the last approved version stays")
        elif kind == "leg_add":
            t = self.db.one("SELECT * FROM td_tickets WHERE id=:i", i=a["ticket_id"])
            if approve:
                self.db.x("UPDATE td_legs SET status='approved', updated_at=:n WHERE id=:i", n=now, i=a["leg_id"])
                self._tell_requester(ctx, a, visit, "change to your travel request", out, me["name"], "The new leg is now with the desk.")
                self.to_desk(ctx, "Ticket changed", t, f"New leg approved | {self.travel_line(t['id'])}")
            else:
                self.db.x("UPDATE td_legs SET status='rejected', updated_at=:n WHERE id=:i", n=now, i=a["leg_id"])
                self._tell_requester(ctx, a, visit, "change to your travel request", out, me["name"], "The new leg was not added.")
        elif kind == "visit_change":
            s = D.loads(a["summary"], {})
            if approve:
                self.db.x("UPDATE td_visits SET from_date=:f, to_date=:e, updated_at=:n WHERE id=:i", f=s["new_from"], e=s["new_to"], n=now, i=visit["id"])
                visit = self.db.one("SELECT * FROM td_visits WHERE id=:i", i=visit["id"])
                self._flag_outside(ctx, visit)
                self._tell_requester(ctx, a, visit, "change to your visit", out, me["name"], "The new dates are in place. You can now add legs for them.")
            else:
                self._tell_requester(ctx, a, visit, "change to your visit", out, me["name"], "The visit keeps its earlier dates.")

    def _flag_outside(self, ctx: Ctx, visit: dict):
        lo, hi = R.window(visit)
        for t in self.db.q("SELECT * FROM td_tickets WHERE visit_id=:v AND status NOT IN ('withdrawn','closed','rejected')", v=visit["id"]):
            out = []
            for l in self.legs_of(t["id"]):
                dts = [R.mode_date(m) for m in l["modes"] if R.mode_date(m)]
                if dts and not all(lo <= x <= hi for x in dts):
                    out.append(R.leg_line(l))
                    self.db.x("UPDATE td_legs SET flagged='outside the new visit dates' WHERE id=:i", i=l["id"])
            if out:
                self.to_desk(ctx, "Visit changed", t, "Legs outside the new dates are flagged: " + " | ".join(out))

    # ── tools ──
    @tool("approvals_pending", "The approvals waiting for this person (for the CoS or HR head: all of them).", who="approver")
    def approvals_pending(self, ctx: Ctx):
        rows = self.db.q("SELECT * FROM td_approvals WHERE status='pending' ORDER BY id")
        out = []
        for a in rows:
            if not (ctx.me["id"] == a["approver_id"] or "staff" in ctx.roles):
                continue
            v = self.db.one("SELECT * FROM td_visits WHERE id=:i", i=a["visit_id"])
            out.append({"approval_id": a["id"], "type": a["kind"], "traveller": self.emp(v["traveller_id"])["name"],
                        "visit": f"{R.code('V', v['id'])} {self.visit_line(v)} ({self.dates_of(v)})",
                        "asked": a["created_at"][:10], "what": D.loads(a["summary"], {}).get("what")})
        return {"pending": out, "count": len(out)}

    @tool("approval_decide", "Approve or reject a waiting approval. Only when the person clearly says so for that request.",
          {"approval_id": S("integer"), "decision": S("string", "approve or reject", enum=["approve", "reject"]), "reason": S("string", "Optional reason")},
          ["approval_id", "decision"], who="approver")
    def approval_decide(self, ctx: Ctx, approval_id: int, decision: str, reason: str = ""):
        return self.decide_approval(ctx, int(approval_id), decision == "approve", reason)

    @tool("mark_unavailable", "CoS / HR head: mark an approver as away until a date, so their approvals go to the CoS or HR head.",
          {"person_id": S("string"), "until": S("string", "YYYY-MM-DD"), "note": S("string")}, ["person_id", "until"], who="staff")
    def mark_unavailable(self, ctx: Ctx, person_id: str, until: str, note: str = ""):
        p = self.emp(person_id)
        u = R.iso(until)
        if not u:
            raise Err("I need the date they are back, like 2026-11-25")
        self.db.x("INSERT INTO td_unavailable (emp_id, until_date, note, by_id, at) VALUES (:i,:u,:n,:b,:t) ON CONFLICT(emp_id) DO UPDATE SET until_date=:u, note=:n, by_id=:b, at=:t",
                  i=p["id"], u=u, n=note, b=ctx.me["id"], t=D.now())
        self.event(ctx.me["id"], "unavailable", p["id"], until=u)
        return {"marked": p["name"], "until": u}

    # ── status ──
    def status_text(self, t: dict, v: dict) -> str:
        s = {"awaiting_visit_approval": "waiting for the visit to be approved", "with_desk": "with the travel desk",
             "booked": "booked", "cancel_pending": "cancellation with the desk", "closed": "closed", "withdrawn": "withdrawn",
             "rejected": "rejected", "empty": "no legs added yet", "in_progress": "being worked by the desk"}.get(t["status"], t["status"])
        if t["status"] == "awaiting_visit_approval" and v["status"] == "pending":
            a = self.db.one("SELECT * FROM td_approvals WHERE visit_id=:i AND kind='visit' AND status='pending' ORDER BY id DESC", i=v["id"])
            who = self.hr.get(a["approver_id"]) if a and a["approver_id"] else None
            s = "waiting for approval" + (f" from {who['name']}" if who else "")
        return s

    @tool("my_requests", "The person's visits and tickets (as traveller or raiser), newest first, with their status.")
    def my_requests(self, ctx: Ctx):
        me = ctx.me["id"]
        rows = self.db.q("SELECT * FROM td_visits WHERE traveller_id=:m OR raised_by_id=:m ORDER BY id DESC LIMIT 12", m=me)
        out = []
        for v in rows:
            ts = self.db.q("SELECT * FROM td_tickets WHERE visit_id=:v ORDER BY id", v=v["id"])
            desk = "desk" in ctx.roles
            out.append({"request": R.code("V", v["id"]), "traveller": self.emp(v["traveller_id"])["name"], "what": self.visit_line(v),
                        "dates": self.dates_of(v), "visit_status": v["status"],
                        "travel": [{**({"desk_ticket": R.code("TD", t["id"])} if desk else {}), "status": self.status_text(t, v),
                                    "legs": self.travel_line(t["id"])} for t in ts]})
        return {"requests": out}

    @tool("request_status", "Details and status of one visit (V-1004) or ticket (TD-1004), including every leg.",
          {"code": S("string", "V-1004 or TD-1004")}, ["code"])
    def request_status(self, ctx: Ctx, code: str):
        n = R.unode(code, "TD")
        if n is not None:
            t = self.db.one("SELECT * FROM td_tickets WHERE id=:i", i=n)
        else:
            vn = R.unode(code, "V")
            v0 = self.db.one("SELECT * FROM td_visits WHERE id=:i", i=vn) if vn is not None else None
            t = self.db.one("SELECT * FROM td_tickets WHERE visit_id=:i ORDER BY id LIMIT 1", i=v0["id"]) if v0 else None
            if v0 and not t:
                if ctx.me["id"] not in (v0["traveller_id"], v0["raised_by_id"], v0["approver_id"]) and not (ctx.roles & {"desk", "staff"}):
                    raise Err("I can't find that request")
                return {"request": R.code("V", v0["id"]), "what": self.visit_line(v0), "dates": self.dates_of(v0), "visit_status": v0["status"], "travel": []}
        if not t or not self.can_see(ctx, t):
            raise Err("I can't find that request")
        v = self.db.one("SELECT * FROM td_visits WHERE id=:i", i=t["visit_id"])
        shared = self.db.q("SELECT remark, at FROM td_timeline WHERE ticket_id=:t AND shared=1 ORDER BY id", t=t["id"])
        return {**({"desk_ticket": R.code("TD", t["id"])} if "desk" in ctx.roles else {}), "request": R.code("V", v["id"]), "traveller": self.emp(t["traveller_id"])["name"],
                "what": self.visit_line(v), "dates": self.dates_of(v), "visit_status": v["status"], "status": self.status_text(t, v),
                "legs": [{"no": i, "status": l["status"], "line": R.leg_line(l), "flag": l.get("flagged")} for i, l in enumerate(self.legs_of(t["id"], False), 1)],
                "desk_notes_shared": [s["remark"] for s in shared if s["remark"]]}
