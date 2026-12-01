"""After a request exists: edit a leg (until booked, with a reason and re-approval), add a leg later, withdraw (nothing
booked, closes at once) or cancel (a booking exists, closes when the desk confirms), change or cancel the visit."""
from __future__ import annotations

from . import db as D
from . import notify as N
from . import rules as R
from .core import Base, Ctx, Err, S, tool
from .drafts import MODES_ARG


class Lifecycle(Base):
    # ── lookups ──
    def _ticket(self, ctx: Ctx, code: str) -> tuple[dict, dict]:
        """The request, by its ticket code or (what a traveller knows) its visit code."""
        n = R.unode(code, "TD")
        t = self.db.one("SELECT * FROM td_tickets WHERE id=:i", i=n) if n is not None else None
        if not t and R.unode(code, "V") is not None:
            t = self.db.one("SELECT * FROM td_tickets WHERE visit_id=:v AND status NOT IN ('withdrawn','closed','rejected') ORDER BY id LIMIT 1", v=R.unode(code, "V"))
        if not t:
            raise Err("I can't find that ticket")
        v = self.db.one("SELECT * FROM td_visits WHERE id=:i", i=t["visit_id"])
        if not (ctx.me["id"] in (t["traveller_id"], v["raised_by_id"]) or "desk" in ctx.roles):
            raise Err("I can't find that ticket")
        return t, v

    def _visit(self, ctx: Ctx, code: str) -> dict:
        n = R.unode(code, "V")
        v = self.db.one("SELECT * FROM td_visits WHERE id=:i", i=n) if n is not None else None
        if not v or not (ctx.me["id"] in (v["traveller_id"], v["raised_by_id"]) or "desk" in ctx.roles):
            raise Err("I can't find that visit")
        return v

    def _leg(self, t: dict, n) -> dict:
        legs = self.legs_of(t["id"], live_only=False)
        try:
            return legs[int(n) - 1]
        except (ValueError, IndexError, TypeError):
            raise Err("There is no such leg on that ticket")

    def _open_until(self, v: dict):
        end = R.d(v["to_date"])
        if end and R.today() > end + R.timedelta(days=1):
            raise Err("That visit is over: legs can be added or changed until the visit end date + 1 day")

    def _booked(self, ticket_id: int, leg_id: int | None = None) -> bool:
        for b in self.db.q("SELECT * FROM td_bookings WHERE ticket_id=:t AND status IN ('booked','cancel_pending')", t=ticket_id):
            ids = D.loads(b["leg_ids"], [])
            if leg_id is None or not ids or leg_id in ids:
                return True
        return False

    def _clean_modes(self, d: dict, trav_id: str, modes: list, leg_type: str) -> list:
        out = []
        for m in modes or []:
            cm = R.clean_mode(m)
            if cm["mode"] not in R.MODES:
                raise Err(f"A mode is one of: {', '.join(R.MODES)}")
            if cm["mode"] == "hotel" and not cm.get("check_out") and d["visit"].get("to_date"):
                cm["check_out"] = R.iso(d["visit"]["to_date"])
            out.append(cm)
        if not out:
            raise Err("Pick at least one mode for the leg")
        return out

    # ── edit ──
    @tool("edit_leg", "Change a leg that is not booked yet. A reason is mandatory (text or voice). The change goes to the approver "
          "again; until it is approved the leg stays as it was. leg_no is the leg's number in request_status.",
          {"ticket": S("string", "The request code, like V-1004"), "leg_no": S("integer"), "modes": MODES_ARG, "reason": S("string", "Why it changes")},
          ["ticket", "leg_no", "modes", "reason"])
    def edit_leg(self, ctx: Ctx, ticket: str, leg_no: int, modes: list, reason: str):
        t, v = self._ticket(ctx, ticket)
        leg = self._leg(t, leg_no)
        if not str(reason or "").strip():
            raise Err("A reason is needed for the change")
        if t["status"] in ("withdrawn", "closed", "rejected", "cancel_pending") or leg["status"] in ("withdrawn", "rejected", "cancelled"):
            raise Err("That leg is closed, so it can't be changed")
        if leg["status"] == "booked" or self._booked(t["id"], leg["id"]):
            raise Err("After booking there is no edit: cancel it and raise a new request")
        if leg["status"] == "edit_pending":
            raise Err("This leg already has a change waiting for approval")
        self._open_until(v)
        trav = self.emp(t["traveller_id"])
        d = {"visit": v}
        new = {"leg_type": leg["leg_type"], "modes": self._clean_modes(d, trav["id"], modes, leg["leg_type"])}
        others = [l for l in self.legs_of(t["id"]) if l["id"] != leg["id"]]
        onward = next((R.mode_date(m) for l in others + [new] if l["leg_type"] == "onward" for m in l["modes"] if R.mode_date(m)), None)
        errs, missing = [], []
        for m in new["modes"]:
            missing += R.mode_missing(m)
            e, _ = R.mode_errors(m, leg["leg_type"], v, onward_date=onward)
            errs += e
            if self._dup_in_db(trav["id"], leg["leg_type"], m["mode"], str(R.mode_date(m)), exclude_ticket=t["id"]) or any(
                    o["leg_type"] == leg["leg_type"] and any(x["mode"] == m["mode"] and R.mode_date(x) == R.mode_date(m) for x in o["modes"]) for o in others):
                errs.append(R.MSG_DUPLICATE)
        if missing or errs:
            raise Err("; ".join(errs + ["Still missing: " + ", ".join(missing)] * bool(missing)))
        before, after = R.leg_line(leg), R.leg_line(new)
        if v["status"] == "pending" or leg["status"] == "pending_approval":
            self.db.x("UPDATE td_legs SET modes=:m, snapshot=:m, updated_at=:n WHERE id=:i", m=D.dumps(new["modes"]), n=D.now(), i=leg["id"])
            self.event(ctx.me["id"], "leg_edited_before_approval", R.code("TD", t["id"]), reason=reason)
            if any(R.is_urgent(m) for m in new["modes"]):
                self.db.x("UPDATE td_tickets SET urgent=1 WHERE id=:i", i=t["id"])
            return {"changed": True, "needs_approval": False, "note": "The visit is not approved yet, so the approver will see the updated request."}
        with self.db.tx():
            self.db.x("UPDATE td_legs SET pending=:m, status='edit_pending', edit_reason=:r, updated_at=:n WHERE id=:i",
                      m=D.dumps(new["modes"]), r=reason.strip(), n=D.now(), i=leg["id"])
            what = f"Leg {leg_no}: {before} -> {after}"
            self.open_approval(ctx, "leg_edit", v, ticket=t, leg=leg, summary={"by": ctx.me["id"], "what": what}, typ="Change to an approved request",
                               note=f"Reason for change: {reason.strip()}")
            self.to_desk(ctx, "Ticket changed", t, f"Edit waiting for re-approval, desk work waits | {what}")
            self.event(ctx.me["id"], "leg_edit_requested", R.code("TD", t["id"]), leg=leg["id"], reason=reason)
        return {"changed": False, "needs_approval": True, "note": "Sent to the approver. Until it is approved the leg stays as it was."}

    @tool("add_leg", "Add a leg to a ticket that already exists (onward, return or transit). A transit leg added after approval "
          "goes to the approver; other legs are covered by the visit's approval.",
          {"ticket": S("string", "The request code, like V-1004"), "leg_type": S("string", enum=list(R.LEG_TYPES)), "modes": MODES_ARG}, ["ticket", "leg_type", "modes"])
    def add_leg(self, ctx: Ctx, ticket: str, leg_type: str, modes: list):
        t, v = self._ticket(ctx, ticket)
        if t["status"] in ("withdrawn", "closed", "rejected", "cancel_pending") or v["status"] not in ("pending", "approved"):
            raise Err("That request is closed, so no leg can be added")
        self._open_until(v)
        trav = self.emp(t["traveller_id"])
        lt = str(leg_type).lower()
        if lt not in R.LEG_TYPES:
            raise Err("A leg is Onward, Return or Transit")
        new = {"leg_type": lt, "modes": self._clean_modes({"visit": v}, trav["id"], modes, lt)}
        existing = self.legs_of(t["id"])
        errs, _, missing = self._check_legs({"visit": v}, existing + [new], trav["id"], trav["name"], exclude_ticket=t["id"])
        # only problems of the NEW leg matter: the old ones were accepted when they were raised
        errs = [e for e in errs if any(m["mode"] in e for m in new["modes"]) or "at most one" in e]
        if missing or errs:
            raise Err("; ".join(errs + (["Still missing: " + ", ".join(missing)] if missing else [])))
        was_empty = not existing
        needs = v["status"] == "approved" and lt == "transit" and not was_empty
        status = "pending_approval" if (needs or v["status"] == "pending") else "approved"
        with self.db.tx():
            lid = self.db.x("INSERT INTO td_legs (ticket_id, leg_type, status, modes, snapshot, created_at, updated_at) VALUES (:t,:lt,:s,:m,:m,:n,:n)",
                            t=t["id"], lt=lt, s=status, m=D.dumps(new["modes"]), n=D.now())
            leg = self.db.one("SELECT * FROM td_legs WHERE id=:i", i=lid)
            if any(R.is_urgent(m) for m in new["modes"]):
                self.db.x("UPDATE td_tickets SET urgent=1 WHERE id=:i", i=t["id"])
            if needs:
                self.open_approval(ctx, "leg_add", v, ticket=t, leg=leg, summary={"by": ctx.me["id"], "what": f"New leg: {R.leg_line(new)}"},
                                   typ="Change to an approved request", note="Reason for change: a transit leg was added")
            elif v["status"] == "approved":
                self.db.x("UPDATE td_tickets SET status='with_desk', updated_at=:n WHERE id=:i", n=D.now(), i=t["id"])
                t2 = self.db.one("SELECT * FROM td_tickets WHERE id=:i", i=t["id"])
                self.to_desk(ctx, "New ticket" if was_empty else "Ticket changed", t2, f"{self.visit_line(v)} | {self.travel_line(t['id'])}")
            elif was_empty:
                self.db.x("UPDATE td_tickets SET status='awaiting_visit_approval' WHERE id=:i", i=t["id"])
        return {"added": True, "leg": R.leg_line(new), "needs_approval": needs}

    # ── withdraw and cancel ──
    def _scope_tickets(self, ctx: Ctx, t: dict, v: dict, scope: str) -> list[dict]:
        if scope == "group" and t["group_id"]:
            g = self.db.one("SELECT * FROM td_groups WHERE id=:i", i=t["group_id"])
            if g["raised_by_id"] != ctx.me["id"] and "desk" not in ctx.roles and ctx.me["id"] != t["traveller_id"]:
                raise Err("Only the person who raised the group can withdraw all of it")
            if g["raised_by_id"] != ctx.me["id"] and "desk" not in ctx.roles:
                return [t]
            return self.db.q("SELECT * FROM td_tickets WHERE group_id=:g", g=t["group_id"])
        return [t]

    @tool("withdraw_or_cancel", "Withdraw (nothing booked yet: closes at once) or cancel (a booking exists: the desk cancels it and the "
          "request closes after they confirm). The kind is chosen for you. ALWAYS ask the person for a reason and a clear yes, and "
          "for scope (a leg, this traveller's ticket, the whole group, or the visit), then call with confirm=true.",
          {"code": S("string", "The request code, like V-1004"), "scope": S("string", "leg, ticket, group or visit", enum=["leg", "ticket", "group", "visit"]),
           "leg_no": S("integer", "Which leg, when scope is leg"), "reason": S("string"), "confirm": S("boolean", "true only after the person said yes")},
          ["code", "scope"])
    def withdraw_or_cancel(self, ctx: Ctx, code: str, scope: str, leg_no=None, reason: str = "", confirm: bool = False):
        if scope == "visit" or R.unode(code, "V") is not None:
            v = self._visit(ctx, code)
            tickets = self.db.q("SELECT * FROM td_tickets WHERE visit_id=:v AND status NOT IN ('withdrawn','closed','rejected')", v=v["id"])
            t = tickets[0] if tickets else None
            scope = "visit"
        else:
            t, v = self._ticket(ctx, code)
            tickets = self._scope_tickets(ctx, t, v, scope)
        if scope == "leg":
            leg = self._leg(t, leg_no)
            if leg["status"] in ("withdrawn", "rejected", "cancelled"):
                raise Err("That leg is already closed")
        for x in tickets:
            if x["status"] in ("withdrawn", "closed", "rejected"):
                tickets = [y for y in tickets if y["id"] != x["id"]]
        if not tickets and scope != "visit":
            raise Err("That is already closed")
        legs_scope = [self._leg(t, leg_no)] if scope == "leg" else None
        booked = any(self._booked(x["id"], legs_scope[0]["id"] if legs_scope else None) for x in tickets)
        kind = "cancel" if booked else "withdraw"
        label = {"leg": f"leg {leg_no} of {R.code('TD', t['id'])}" if t else "", "ticket": f"ticket {R.code('TD', t['id'])}" if t else "",
                 "group": f"the whole group ({len(tickets)} tickets)", "visit": f"visit {R.code('V', v['id'])} and its tickets"}[scope]
        if not confirm or not str(reason or "").strip():
            return {"needs_confirmation": True, "action": kind, "what": label,
                    "explain": ("A booking exists, so the desk will cancel it and record the fee and refund; the request closes after they confirm."
                                if booked else "Nothing is booked, so this closes at once and cannot be reopened."),
                    "ask": "Ask for a reason and a clear yes, then call again with the reason and confirm=true."}
        with self.db.tx():
            now = D.now()
            for x in tickets:
                xv = self.db.one("SELECT * FROM td_visits WHERE id=:i", i=x["visit_id"])
                was_visible = x["status"] in ("with_desk", "in_progress", "booked", "cancel_pending") or x["urgent"]
                x_booked = self._booked(x["id"], legs_scope[0]["id"] if legs_scope else None)
                if scope == "leg":
                    lg = legs_scope[0]
                    self.db.x("UPDATE td_legs SET status=:s, updated_at=:n WHERE id=:i", s="cancel_pending" if x_booked else "withdrawn", n=now, i=lg["id"])
                    self.db.x("UPDATE td_approvals SET status='withdrawn' WHERE leg_id=:i AND status='pending'", i=lg["id"])
                    live = [l for l in self.legs_of(x["id"]) if l["status"] not in ("cancel_pending",)]
                    if not live and not x_booked:
                        self.db.x("UPDATE td_tickets SET status='withdrawn', closed_reason=:r, updated_at=:n WHERE id=:i", r=reason, n=now, i=x["id"])
                elif x_booked:
                    self.db.x("UPDATE td_tickets SET status='cancel_pending', closed_reason=:r, updated_at=:n WHERE id=:i", r=reason, n=now, i=x["id"])
                    self.db.x("UPDATE td_bookings SET status='cancel_pending', updated_at=:n WHERE ticket_id=:i AND status='booked'", n=now, i=x["id"])
                    for l in self.legs_of(x["id"]):
                        self.db.x("UPDATE td_legs SET status=:s WHERE id=:i", s="cancel_pending" if self._booked(x["id"], l["id"]) else "withdrawn", i=l["id"])
                else:
                    self.db.x("UPDATE td_tickets SET status='withdrawn', closed_reason=:r, updated_at=:n WHERE id=:i", r=reason, n=now, i=x["id"])
                    self.db.x("UPDATE td_legs SET status='withdrawn', updated_at=:n WHERE ticket_id=:i AND status NOT IN ('rejected','cancelled')", n=now, i=x["id"])
                    self.db.x("UPDATE td_approvals SET status='withdrawn' WHERE ticket_id=:i AND status='pending'", i=x["id"])
                if scope == "visit":
                    self.db.x("UPDATE td_visits SET status=:s, updated_at=:n WHERE id=:i", s="cancelled" if x_booked else "withdrawn", n=now, i=x["visit_id"])
                    self.db.x("UPDATE td_approvals SET status='withdrawn' WHERE visit_id=:i AND status='pending'", i=x["visit_id"])
                if was_visible or x_booked:
                    x2 = self.db.one("SELECT * FROM td_tickets WHERE id=:i", i=x["id"])
                    self.to_desk(ctx, "Cancellation task" if x_booked else "Ticket withdrawn", x2, f"Reason: {reason.strip()} | {self.travel_line(x['id'])}")
                tr = self.emp(x["traveller_id"])
                if tr["id"] != ctx.me["id"]:
                    self.notify(ctx, N.update(tr, f"{self.visit_line(xv)}, {self.dates_of(xv)}",
                                              f"{ctx.me['name']} {'started the cancellation of' if x_booked else 'withdrew'} your travel request. Reason: {reason.strip()}"))
            if scope == "visit" and not tickets:
                self.db.x("UPDATE td_visits SET status='withdrawn', updated_at=:n WHERE id=:i", n=now, i=v["id"])
                self.db.x("UPDATE td_approvals SET status='withdrawn' WHERE visit_id=:i AND status='pending'", i=v["id"])
            self.event(ctx.me["id"], kind, code, scope=scope, reason=reason)
        return {"done": True, "action": kind, "what": label,
                "next": "The desk has been given a cancellation task; the request closes after they confirm." if booked else "Closed."}

    # ── the visit itself ──
    @tool("change_visit", "Change a visit's dates. Making the stay longer (earlier start or later end) goes to the approver again; "
          "shortening applies at once and flags any leg left outside the new dates.",
          {"visit": S("string", "V-1004"), "from_date": S("string"), "to_date": S("string"), "reason": S("string")}, ["visit", "reason"])
    def change_visit(self, ctx: Ctx, visit: str, reason: str, from_date: str = "", to_date: str = ""):
        v = self._visit(ctx, visit)
        if v["status"] not in ("pending", "approved"):
            raise Err(f"That visit is {v['status']}")
        if not str(reason or "").strip():
            raise Err("A reason is needed")
        nf, nt = R.iso(from_date) or v["from_date"], R.iso(to_date) or v["to_date"]
        errs = R.visit_errors({"from_date": nf, "to_date": nt})
        if errs:
            raise Err("; ".join(errs))
        extends = R.d(nf) < R.d(v["from_date"]) or R.d(nt) > R.d(v["to_date"])
        if v["status"] == "pending" or not extends:
            self.db.x("UPDATE td_visits SET from_date=:f, to_date=:t, updated_at=:n WHERE id=:i", f=nf, t=nt, n=D.now(), i=v["id"])
            v2 = self.db.one("SELECT * FROM td_visits WHERE id=:i", i=v["id"])
            self._flag_outside(ctx, v2)
            self.event(ctx.me["id"], "visit_dates_changed", R.code("V", v["id"]), old=[v["from_date"], v["to_date"]], new=[nf, nt])
            return {"changed": True, "needs_approval": False, "dates": R.fmt_range(nf, nt)}
        with self.db.tx():
            self.open_approval(ctx, "visit_change", v, summary={"by": ctx.me["id"], "new_from": nf, "new_to": nt,
                                                                "what": f"Visit dates {R.fmt_range(v['from_date'], v['to_date'])} -> {R.fmt_range(nf, nt)}"},
                               typ="Change to an approved request", note=f"Reason for change: {reason.strip()}")
        return {"changed": False, "needs_approval": True, "note": "Extending a visit goes to the approver again. Legs for the new dates can be added once it is approved."}
