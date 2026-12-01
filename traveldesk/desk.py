"""The travel desk's side, all in chat: the queue, a ticket with the traveller's HR details, the activity timeline (append-only),
Mark Booked, the booking register, sharing with the traveller, cancellation tasks, closing, and the register export."""
from __future__ import annotations

import csv
import io

from . import db as D
from . import notify as N
from . import rules as R
from .core import Base, Ctx, Err, S, tool

DESK_VISIBLE = ("with_desk", "in_progress", "booked", "cancel_pending")


class Desk(Base):
    def _dticket(self, code: str) -> tuple[dict, dict]:
        n = R.unode(code, "TD")
        t = self.db.one("SELECT * FROM td_tickets WHERE id=:i", i=n) if n is not None else None
        if not t:
            raise Err("I can't find that ticket")
        return t, self.db.one("SELECT * FROM td_visits WHERE id=:i", i=t["visit_id"])

    def _flags(self, t: dict) -> list[str]:
        out = []
        for l in self.legs_of(t["id"], live_only=False):
            if l.get("flagged"):
                out.append(f"leg: {l['flagged']}")
            n = sum(1 for b in self.db.q("SELECT leg_ids FROM td_bookings WHERE ticket_id=:t AND status='booked'", t=t["id"])
                    if l["id"] in D.loads(b["leg_ids"], []))
            if n > 1:
                out.append(f"RED FLAG: two active bookings on {R.leg_line(l)}")
            if l["status"] == "edit_pending":
                out.append(f"edit waiting for re-approval on {R.leg_line(l)}")
        return out

    @tool("desk_queue", "The desk's work: tickets with the desk, in progress, booked, cancellation tasks, and urgent flights awaiting "
          "visit approval (seen but not bookable).",
          {"filter": S("string", "all, new, urgent, cancellations, booked", enum=["all", "new", "urgent", "cancellations", "booked"])}, who="desk")
    def desk_queue(self, ctx: Ctx, filter: str = "all"):
        rows = self.db.q("SELECT * FROM td_tickets WHERE status IN ('with_desk','in_progress','booked','cancel_pending','awaiting_visit_approval') ORDER BY id")
        out = []
        for t in rows:
            if t["status"] == "awaiting_visit_approval" and not t["urgent"]:
                continue
            if filter == "new" and t["status"] != "with_desk":
                continue
            if filter == "urgent" and not t["urgent"]:
                continue
            if filter == "cancellations" and t["status"] != "cancel_pending":
                continue
            if filter == "booked" and t["status"] != "booked":
                continue
            v = self.db.one("SELECT * FROM td_visits WHERE id=:i", i=t["visit_id"])
            status = t["status"] + (" (urgent flight, cannot be booked until the visit is approved)" if t["status"] == "awaiting_visit_approval" else "")
            out.append({"ticket": R.code("TD", t["id"]), "traveller": self.emp(t["traveller_id"])["name"], "visit": self.visit_line(v),
                        "dates": self.dates_of(v), "travel": self.travel_line(t["id"]), "status": status,
                        "urgent": bool(t["urgent"]), "flags": self._flags(t)})
        return {"tickets": out, "count": len(out)}

    @tool("desk_ticket", "One ticket in full for the desk: traveller's HR details and profile, legs, the timeline, bookings and flags.",
          {"code": S("string", "TD-1004")}, ["code"], who="desk")
    def desk_ticket(self, ctx: Ctx, code: str):
        t, v = self._dticket(code)
        tr = self.emp(t["traveller_id"])
        rm = self.hr.get(tr["rm_id"]) if tr.get("rm_id") else None
        legs = self.legs_of(t["id"], live_only=False)
        tl = self.db.q("SELECT * FROM td_timeline WHERE ticket_id=:t ORDER BY id", t=t["id"])
        bk = self.db.q("SELECT * FROM td_bookings WHERE ticket_id=:t ORDER BY id", t=t["id"])
        return {"ticket": R.code("TD", t["id"]), "status": t["status"], "urgent": bool(t["urgent"]),
                "traveller": {**self.pub(tr), "mobile": tr["mobile"], "email": tr["email"], "grade": tr["grade"],
                              "reports_to": rm["name"] if rm else None, "profile": self._profile(tr["id"])},
                "visit": {"code": R.code("V", v["id"]), "what": self.visit_line(v), "dates": self.dates_of(v), "purpose": v["purpose"], "status": v["status"]},
                "legs": [{"no": i, "status": l["status"], "line": R.leg_line(l), "flag": l.get("flagged"), "change_pending": bool(l.get("pending"))}
                         for i, l in enumerate(legs, 1)],
                "purpose_of_travel": t["purpose_of_travel"], "chances_cancel": t["chances_cancel"], "remarks": t["remarks"],
                "files": D.loads(t["files"], []),
                "timeline": [{"id": e["id"], "at": e["at"][:16], "channel": e["channel"], "booked": bool(e["booked"]), "price": e["price"],
                              "remark": e["remark"], "shared": bool(e["shared"]), "files": D.loads(e["files"], [])} for e in tl],
                "bookings": [{"id": b["id"], "status": b["status"], "channel": b["channel"], "fare": b["fare"], "ticket_file": bool(b["ticket_file"])} for b in bk],
                "flags": self._flags(t)}

    def _files(self, ctx: Ctx, attach: bool, urls: list | None) -> list:
        out = list(urls or [])
        if attach:
            st = self.session(ctx.phone)
            out += st.get("files_in") or []
            st["files_in"] = []
            self.save_session(ctx.phone, st)
        return list(dict.fromkeys(out))

    @tool("desk_log", "Add an entry to the ticket's activity timeline (append-only): the channel checked (from the channel list), "
          "whether it was booked, the price, a remark, files. Set share=true to show this entry to the traveller (they cannot reply: "
          "the desk's decision is final).",
          {"code": S("string"), "channel": S("string", "Where this option was checked, like MakeMyTrip, IRCTC, direct"), "booked": S("boolean"),
           "price": S("number", "Visible only to the desk unless shared"), "remark": S("string"),
           "share": S("boolean", "Show this entry (note and files) to the traveller"), "attach_files": S("boolean", "Attach the files just sent in this chat"),
           "file_urls": S("array", items=S("string"))}, ["code"], who="desk")
    def desk_log(self, ctx: Ctx, code: str, channel: str = "", booked: bool = False, price=None, remark: str = "", share: bool = False,
                 attach_files: bool = False, file_urls: list | None = None):
        t, v = self._dticket(code)
        if t["status"] not in DESK_VISIBLE + ("awaiting_visit_approval",) or (t["status"] == "awaiting_visit_approval" and not t["urgent"]):
            raise Err("That ticket hasn't reached the desk (or is closed)")
        files = self._files(ctx, attach_files, file_urls)
        if not (channel or remark or files or price is not None):
            raise Err("Nothing to log: give a channel, a price, a remark or a file")
        eid = self.db.x("INSERT INTO td_timeline (ticket_id, at, by_id, channel, booked, price, remark, files, shared) VALUES (:t,:a,:b,:c,:k,:p,:r,:f,:s)",
                        t=t["id"], a=D.now(), b=ctx.me["id"], c=channel or None, k=1 if booked else 0, p=price, r=remark or None,
                        f=D.dumps(files), s=1 if share else 0)
        if t["status"] == "with_desk":
            self.db.x("UPDATE td_tickets SET status='in_progress', updated_at=:n WHERE id=:i", n=D.now(), i=t["id"])
        if share:
            self._share(ctx, t, v, remark, files)
        self.event(ctx.me["id"], "desk_log", R.code("TD", t["id"]), entry=eid, shared=share)
        return {"logged": True, "entry": eid, "shared_with_traveller": share}

    def _share(self, ctx: Ctx, t: dict, v: dict, remark: str, files: list):
        tr = self.emp(t["traveller_id"])
        trip = f"{self.visit_line(v)}, {self.dates_of(v)}"
        pdf = next((f for f in files if str(f).lower().split("?")[0].endswith(".pdf")), None)
        if pdf:
            self.notify(ctx, N.ticket_doc(tr, trip, remark or self.travel_line(t["id"]), pdf, "Ticket.pdf"))
        elif remark or files:
            msg = remark or "The desk has shared a file with you."
            self.notify(ctx, N.update(tr, trip, msg + (" (a file is attached to your request)" if files and remark else "")))

    @tool("desk_share_entry", "Show an earlier timeline entry to the traveller.", {"entry_id": S("integer")}, ["entry_id"], who="desk")
    def desk_share_entry(self, ctx: Ctx, entry_id: int):
        e = self.db.one("SELECT * FROM td_timeline WHERE id=:i", i=int(entry_id))
        if not e:
            raise Err("I can't find that entry")
        t = self.db.one("SELECT * FROM td_tickets WHERE id=:i", i=e["ticket_id"])
        v = self.db.one("SELECT * FROM td_visits WHERE id=:i", i=t["visit_id"])
        self.db.x("UPDATE td_timeline SET shared=1 WHERE id=:i", i=e["id"])
        self._share(ctx, t, v, e["remark"] or "", D.loads(e["files"], []))
        return {"shared": True}

    # ── booking ──
    @tool("desk_mark_booked", "Mark legs booked. Needs the ticket file attached and at least one timeline entry. An urgent flight "
          "cannot be booked until its visit is approved. Registers the booking and, unless share_ticket is false, sends the ticket to the "
          "traveller. link_tickets: other travellers' tickets covered by the SAME booking (one booking, one payment).",
          {"code": S("string"), "leg_nos": S("array", "Which legs; all live legs when empty", items=S("integer")),
           "attach_files": S("boolean", "The ticket file was just sent in this chat"), "ticket_url": S("string"),
           "channel": S("string"), "fare": S("number"), "reschedule_amount": S("number"), "platform_charges": S("number"),
           "card_label": S("string", "Label only, like 'HDFC corporate'"), "card_last4": S("string", "Last four digits only"),
           "hotel_name": S("string"), "remarks": S("string"), "link_tickets": S("array", items=S("string")),
           "share_ticket": S("boolean", "Send the ticket to the traveller (default true)")}, ["code"], who="desk")
    def desk_mark_booked(self, ctx: Ctx, code: str, leg_nos: list | None = None, attach_files: bool = False, ticket_url: str = "",
                         channel: str = "", fare=None, reschedule_amount=None, platform_charges=None, card_label: str = "", card_last4: str = "",
                         hotel_name: str = "", remarks: str = "", link_tickets: list | None = None, share_ticket: bool = True):
        t, v = self._dticket(code)
        if t["status"] == "awaiting_visit_approval":
            raise Err("This urgent flight can't be booked until the visit is approved")
        if t["status"] not in ("with_desk", "in_progress", "booked"):
            raise Err("That ticket can't be booked in its current state")
        if not self.db.one("SELECT 1 AS x FROM td_timeline WHERE ticket_id=:t LIMIT 1", t=t["id"]):
            raise Err("Add at least one timeline entry (the options you checked) before marking booked")
        files = self._files(ctx, attach_files, [ticket_url] if ticket_url else [])
        if not files:
            raise Err("Attach the ticket first: Mark Booked needs the ticket file")
        digits = "".join(ch for ch in str(card_last4 or "") if ch.isdigit())
        if len(digits) > 4 or len(str(card_last4 or "").strip()) > 4:
            raise Err("Only the card label and the last four digits are kept, never the full number")
        if any(l["status"] == "edit_pending" for l in self.legs_of(t["id"])):
            raise Err("A leg has a change waiting for approval: desk work waits until it is decided")
        chosen = [l for i, l in enumerate(self.legs_of(t["id"], False), 1)
                  if (not leg_nos or i in [int(x) for x in leg_nos]) and l["status"] in ("approved", "booked")]
        if not chosen:
            raise Err("There is no approved leg to mark booked")
        linked = []
        for c in link_tickets or []:
            lt, _ = self._dticket(c)
            if lt["status"] not in ("with_desk", "in_progress"):
                raise Err(f"{c} can't be added to this booking")
            linked.append(lt)
        with self.db.tx():
            leg_ids = [l["id"] for l in chosen]
            for lt in linked:
                leg_ids += [l["id"] for l in self.legs_of(lt["id"]) if l["status"] in ("approved", "booked")]
            bid = self.db.x(
                "INSERT INTO td_bookings (ticket_id, leg_ids, traveller_ids, status, channel, fare, reschedule_amount, platform_charges, card_label, card_last4, "
                "hotel_name, remarks, ticket_file, created_at, updated_at) VALUES (:t,:l,:tr,'booked',:c,:f,:r,:p,:cl,:c4,:h,:rm,:tf,:n,:n)",
                t=t["id"], l=D.dumps(leg_ids), tr=D.dumps([t["traveller_id"]] + [x["traveller_id"] for x in linked]),
                c=channel or None, f=fare, r=reschedule_amount, p=platform_charges, cl=card_label or None, c4=digits or None,
                h=hotel_name or None, rm=remarks or None, tf=files[0], n=D.now())
            for tk in [t] + linked:
                for l in self.legs_of(tk["id"]):
                    if l["id"] in leg_ids:
                        n = sum(1 for b in self.db.q("SELECT leg_ids FROM td_bookings WHERE status='booked' AND id<>:b", b=bid)
                                if l["id"] in D.loads(b["leg_ids"], []))
                        self.db.x("UPDATE td_legs SET status='booked', flagged=:f, updated_at=:n WHERE id=:i",
                                  f="two active bookings: cancel the extra ticket or log a reason" if n else None, n=D.now(), i=l["id"])
                live = [l for l in self.legs_of(tk["id"]) if l["status"] != "booked"]
                self.db.x("UPDATE td_tickets SET status=:s, updated_at=:n WHERE id=:i", s="booked" if not live else "in_progress", n=D.now(), i=tk["id"])
            self.db.x("INSERT INTO td_timeline (ticket_id, at, by_id, channel, booked, price, remark, files, shared) VALUES (:t,:a,:b,:c,1,:p,:r,:f,:s)",
                      t=t["id"], a=D.now(), b=ctx.me["id"], c=channel or None, p=fare, r="Booked", f=D.dumps(files), s=1 if share_ticket else 0)
            self.event(ctx.me["id"], "booked", R.code("TD", t["id"]), booking=bid, legs=leg_ids)
        if share_ticket:
            for tk in [t] + linked:
                tv = self.db.one("SELECT * FROM td_visits WHERE id=:i", i=tk["visit_id"])
                tr = self.emp(tk["traveller_id"])
                what = "; ".join(R.leg_line(l) for l in self.legs_of(tk["id"]) if l["id"] in leg_ids) or "Your booking"
                self.notify(ctx, N.ticket_doc(tr, f"{self.visit_line(tv)}, {self.dates_of(tv)}", what, files[0]))
        return {"booked": True, "booking": bid, "flags": self._flags(t), "ticket_sent_to_traveller": share_ticket}

    @tool("desk_register", "Update a booking's register row: channel, fare, reschedule amount, platform charges, cancellation fee, refund, "
          "card label and last four digits only, hotel name, remarks. Net payout and 'travel under 7 days' are calculated.",
          {"booking_id": S("integer"), "channel": S("string"), "fare": S("number"), "reschedule_amount": S("number"), "platform_charges": S("number"),
           "cancellation_fee": S("number"), "refund": S("number"), "card_label": S("string"), "card_last4": S("string"),
           "hotel_name": S("string"), "remarks": S("string"),
           "other": S("object", "Any other column of the desk's sheet the PRD leaves open (second fare, second cancellation fee, "
                      "Reg-Ref transaction cost, booking to do, category): name and value")}, ["booking_id"], who="desk")
    def desk_register(self, ctx: Ctx, booking_id: int, other: dict | None = None, **f):
        b = self.db.one("SELECT * FROM td_bookings WHERE id=:i", i=int(booking_id))
        if not b:
            raise Err("I can't find that booking")
        if f.get("card_last4") is not None:
            digits = "".join(ch for ch in str(f["card_last4"]) if ch.isdigit())
            if len(digits) > 4 or len(str(f["card_last4"]).strip()) > 4:
                raise Err("Only the card label and the last four digits are kept, never the full number")
            f["card_last4"] = digits
        allowed = ("channel", "fare", "reschedule_amount", "platform_charges", "cancellation_fee", "refund", "card_label", "card_last4", "hotel_name", "remarks")
        cols = [k for k in allowed if f.get(k) not in (None, "")]
        for k in cols:
            self.db.x(f"UPDATE td_bookings SET {k}=:v, updated_at=:n WHERE id=:i", v=f[k], n=D.now(), i=b["id"])
        if other:
            extra = {**D.loads(b["extra"], {}), **{str(k)[:40]: str(v)[:200] for k, v in other.items()}}
            self.db.x("UPDATE td_bookings SET extra=:e, updated_at=:n WHERE id=:i", e=D.dumps(extra), n=D.now(), i=b["id"])
            cols.append("other")
        return {"updated": cols, **self._register_row(self.db.one("SELECT * FROM td_bookings WHERE id=:i", i=b["id"]))}

    def _register_row(self, b: dict) -> dict:
        net = (b["fare"] or 0) + (b["reschedule_amount"] or 0) + (b["platform_charges"] or 0) - (b["refund"] or 0)
        t = self.db.one("SELECT * FROM td_tickets WHERE id=:i", i=b["ticket_id"])
        ids = D.loads(b["leg_ids"], [])
        dts = [R.mode_date(m) for l in self.legs_of(t["id"], False) if l["id"] in ids for m in l["modes"] if R.mode_date(m)]
        booked_on = R.d((b["created_at"] or "")[:10])
        return {"net_payout": round(net, 2), "travel_under_7_days": bool(dts and booked_on and (min(dts) - booked_on).days < 7)}

    @tool("desk_confirm_cancel", "Confirm that a cancellation task is done: records the fee, refund and proof, cancels the booking and "
          "closes the request.", {"code": S("string"), "cancellation_fee": S("number"), "refund": S("number"), "proof_urls": S("array", items=S("string")),
                                  "attach_files": S("boolean"), "note": S("string")}, ["code"], who="desk")
    def desk_confirm_cancel(self, ctx: Ctx, code: str, cancellation_fee=None, refund=None, proof_urls: list | None = None, attach_files: bool = False, note: str = ""):
        t, v = self._dticket(code)
        if t["status"] != "cancel_pending":
            raise Err("That ticket has no cancellation waiting")
        proofs = self._files(ctx, attach_files, proof_urls)
        with self.db.tx():
            for b in self.db.q("SELECT * FROM td_bookings WHERE ticket_id=:t AND status='cancel_pending'", t=t["id"]):
                self.db.x("UPDATE td_bookings SET status='cancelled', cancellation_fee=COALESCE(:f, cancellation_fee), refund=COALESCE(:r, refund), updated_at=:n WHERE id=:i",
                          f=cancellation_fee, r=refund, n=D.now(), i=b["id"])
            self.db.x("UPDATE td_legs SET status='cancelled', updated_at=:n WHERE ticket_id=:t AND status='cancel_pending'", n=D.now(), t=t["id"])
            self.db.x("UPDATE td_tickets SET status='closed', closed_reason=COALESCE(closed_reason,'Cancelled'), updated_at=:n WHERE id=:i", n=D.now(), i=t["id"])
            self.db.x("INSERT INTO td_timeline (ticket_id, at, by_id, channel, booked, price, remark, files, shared) VALUES (:t,:a,:b,NULL,0,NULL,:r,:f,0)",
                      t=t["id"], a=D.now(), b=ctx.me["id"], r=f"Cancellation confirmed. Fee {cancellation_fee}, refund {refund}. {note}".strip(), f=D.dumps(proofs))
            self.event(ctx.me["id"], "cancel_confirmed", R.code("TD", t["id"]), fee=cancellation_fee, refund=refund)
        tr = self.emp(t["traveller_id"])
        self.notify(ctx, N.update(tr, f"{self.visit_line(v)}, {self.dates_of(v)}", "The travel desk confirmed the cancellation. This request is now closed."))
        return {"closed": True}

    @tool("desk_close", "Close a ticket once the desk's work is complete. A red flag (two active bookings on one leg) blocks it until the "
          "extra ticket is cancelled or a reason is given in flag_reason.", {"code": S("string"), "flag_reason": S("string")}, ["code"], who="desk")
    def desk_close(self, ctx: Ctx, code: str, flag_reason: str = ""):
        t, v = self._dticket(code)
        if t["status"] in ("closed", "withdrawn", "rejected"):
            raise Err("That ticket is already closed")
        red = [f for f in self._flags(t) if f.startswith("RED FLAG")]
        if red and not str(flag_reason or "").strip():
            raise Err("Closing is blocked: " + "; ".join(red) + ". Cancel the extra ticket or give a reason.")
        if red:
            self.db.x("INSERT INTO td_timeline (ticket_id, at, by_id, remark, shared, booked) VALUES (:t,:a,:b,:r,0,0)", t=t["id"], a=D.now(), b=ctx.me["id"],
                      r=f"Closed with two bookings: {flag_reason.strip()}")
        self.db.x("UPDATE td_tickets SET status='closed', closed_reason='Completed', updated_at=:n WHERE id=:i", n=D.now(), i=t["id"])
        self.event(ctx.me["id"], "closed", R.code("TD", t["id"]))
        return {"closed": True}

    @tool("desk_export", "Export the booking register as a spreadsheet file (CSV) the desk can open in Excel.", who="desk")
    def desk_export(self, ctx: Ctx):
        out = io.StringIO()
        w = csv.writer(out)
        w.writerow(["Booking", "Ticket", "Visit", "Traveller(s)", "Employee code", "Client", "Location", "Travel date", "Channel", "Fare", "Reschedule amount",
                    "Platform charges", "Cancellation fee", "Refund", "Net payout", "Travel < 7 days", "Chances of cancellation %", "Card", "Hotel name", "Status", "Remarks",
                    "Other columns"])
        for b in self.db.q("SELECT * FROM td_bookings ORDER BY id"):
            t = self.db.one("SELECT * FROM td_tickets WHERE id=:i", i=b["ticket_id"])
            v = self.db.one("SELECT * FROM td_visits WHERE id=:i", i=t["visit_id"])
            ids = [self.emp(x) for x in D.loads(b["traveller_ids"], [])]
            reg = self._register_row(b)
            legs = D.loads(b["leg_ids"], [])
            dts = [R.mode_date(m) for l in self.legs_of(t["id"], False) if l["id"] in legs for m in l["modes"] if R.mode_date(m)]
            card = f"{b['card_label'] or ''} ****{b['card_last4']}".strip() if b["card_last4"] else (b["card_label"] or "")
            w.writerow([b["id"], R.code("TD", t["id"]), R.code("V", v["id"]), ", ".join(e["name"] for e in ids), ", ".join(e["empid"] for e in ids),
                        v["client"], v["location"], min(dts).isoformat() if dts else "", b["channel"], b["fare"], b["reschedule_amount"],
                        b["platform_charges"], b["cancellation_fee"], b["refund"], reg["net_payout"], "Yes" if reg["travel_under_7_days"] else "No",
                        t["chances_cancel"], card, b["hotel_name"], b["status"], b["remarks"],
                        "; ".join(f"{k}={v}" for k, v in D.loads(b["extra"], {}).items())])
        return {"csv": "﻿" + out.getvalue(), "filename": f"travel-desk-register-{R.today().isoformat()}.csv"}
