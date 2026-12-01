"""What the Axestrack ERP's Travel Desk module may ask WhatsApp to do (PRD "WhatsApp usage", v1.1): three message kinds and nothing else.

  1. notice    information-only message to a traveller when a visit or ticket is raised on their behalf, or they are added to one
  2. approval  urgent flight (within 2 days): the approver is reached on WhatsApp; Approve / Reject taps are recorded here and handed back to the ERP
  3. share     the desk's manual share of a note, remark or file to a traveller or manager (logged)

The ERP stays the system of record: nothing here creates a request, books, cancels or reminds. A reply on WhatsApp changes nothing
(the flow answers once that the module is the place for that). Every send goes through the same test-mode gate as the chat (TD_ALLOW).
The ERP identifies people by employee code, official email or mobile; it never sends a WhatsApp number we have not matched to a person.
"""
from __future__ import annotations

import json
import os
import re
import threading
import time
import urllib.request
from urllib.parse import urlparse

from . import db as D
from . import notify as N
from . import rules as R
from .core import Base, Err
from .hr import last10

MSG_LEN = 700                                  # a share is a note, not a document: files go as attachments
MAX_PER_MIN = int(os.getenv("TD_ERP_MAX_PER_MIN", "60"))        # a loop on the ERP side must not flood WhatsApp (quality rating, cost)
MAX_PER_PERSON_HOUR = int(os.getenv("TD_ERP_MAX_PER_PERSON_HOUR", "20"))
_STAMPS: list[float] = []
_STAMP_LOCK = threading.Lock()


def _within_rate() -> bool:
    now = time.time()
    with _STAMP_LOCK:
        while _STAMPS and now - _STAMPS[0] > 60:
            _STAMPS.pop(0)
        if len(_STAMPS) >= MAX_PER_MIN:
            return False
        _STAMPS.append(now)
        return True


def _clean(s, n: int = 400) -> str:
    return re.sub(r"\s+", " ", str(s or "")).strip()[:n]


class Erp(Base):
    pusher = None                              # callable(list[note]) -> list[{"to", "error"}]; tests set it, production posts to the WhatsApp process (traveldesk/wa)

    # ── people ──
    def erp_person(self, ref, label: str) -> dict:
        q = _clean(ref, 120)
        if not q:
            raise Err(f"{label} is required (employee code, official email or mobile)")
        p = self.hr.get(q)
        if p and not p["left"]:
            return p
        digits = re.sub(r"\D", "", q)
        hits = [x for x in self.hr.search(q, 10)
                if q.lower() in (x["empid"].lower(), x["email"].lower()) or (len(digits) >= 10 and x["mobile"] == digits[-10:])]
        if len(hits) != 1:
            raise Err(f"{label} '{q}' does not match exactly one active employee")
        return hits[0]

    # ── the three kinds ──
    def erp_notice(self, b: dict) -> dict:
        ref = self._erp_ref(b)
        trav = self.erp_person(b.get("traveller"), "traveller")
        raiser = self.erp_person(b["raised_by"], "raised_by") if b.get("raised_by") else {"id": "", "name": "the Travel Desk"}
        event = str(b.get("event") or "raised")
        if event not in ("raised", "added"):
            raise Err("event must be 'raised' (a visit or ticket raised on their behalf) or 'added' (added to an existing ticket)")
        vline, dates, travel = self._erp_visit(b)
        n = N.raised_for_you(trav, raiser, vline, dates, travel)
        n["text"] = (f"*Travel arrangements started in your name*\nHi {trav['name'].split()[0]}, {raiser['name']} "
                     f"{'raised' if event == 'raised' else 'added you to'} a travel request.\nVisit: {vline}\nDates: {dates}\nTravel: {travel}\n"
                     "This is for your information, no reply is needed. If something is wrong, please withdraw it in the Travel Desk module.")
        return self._erp_send("notice", ref, n, trav, b)

    def erp_approval(self, b: dict) -> dict:
        ref = self._erp_ref(b)
        trav = self.erp_person(b.get("traveller"), "traveller")
        raiser = self.erp_person(b["raised_by"], "raised_by") if b.get("raised_by") else trav
        reason = _clean(b.get("urgency_reason"))
        if not reason:
            raise Err("urgency_reason is required for a flight within 2 days")
        fdate = R.iso(b.get("flight_date"))
        if not fdate:
            raise Err("flight_date is required (YYYY-MM-DD)")
        if not R.is_urgent({"mode": "flight", "date": fdate}):
            raise Err(f"flight_date {fdate} is not within {R.URGENT_DAYS} days, so it is not an urgent flight")
        covering = None
        if b.get("approver"):
            appr = self.erp_person(b["approver"], "approver")
        else:
            appr, covering = self.approver_of(trav)
            if not appr:
                raise Err("No approver could be found for this traveller: pass `approver`")
        vline, dates, _ = self._erp_visit(b)
        flight = _clean(b.get("flight") or f"Flight on {R.fmt(fdate)}", 200)
        row = self._erp_row("approval", ref, appr, b)
        if row["status"] != "queued":
            return self._erp_view(row, duplicate=True)
        n = N.approval(appr, trav, raiser, vline, dates, flight, "Urgent flight (within 2 days)", f"Urgency reason: {reason}", row["id"], covering)
        yes, no = f"ea:{row['id']}:y", f"ea:{row['id']}:n"
        n["template"]["buttons"] = [yes, no]
        n["buttons"] = [{"id": yes, "title": "Approve"}, {"id": no, "title": "Reject"}]
        return self._erp_deliver(row, n, ok_status="pending")

    def erp_share(self, b: dict) -> dict:
        ref = self._erp_ref(b)
        to = self.erp_person(b.get("to"), "to")
        msg = _clean(b.get("message"), MSG_LEN)
        url = _clean(b.get("file_url"), 600)
        if not msg and not url:
            raise Err("message or file_url is required")
        trip = _clean(b.get("ticket") or b.get("ticket_ref") or "your travel request", 120)
        if url:
            host = (urlparse(url).hostname or "").lower()
            allow = [h.strip().lower() for h in os.getenv("TD_ERP_FILE_HOSTS", "").split(",") if h.strip()]
            if urlparse(url).scheme != "https" or not host or (allow and not any(host == h or host.endswith("." + h) for h in allow)):
                raise Err("file_url must be an https link on an allowed host")
            n = N.ticket_doc(to, trip, msg or "File shared by the Travel Desk", url, _clean(b.get("file_name") or "Travel-Desk-file", 100))
            n["text"] = f"Hi {to['name'].split()[0]}, the Travel Desk shared a file for {trip}.\n{msg}".strip()
        else:
            n = N.update(to, trip, msg)
            n["text"] = f"*Update from the Travel Desk*\nHi {to['name'].split()[0]}, about {trip}:\n{msg}"
        return self._erp_send("share", ref, n, to, b)

    # ── the tap ──
    def erp_tap(self, ctx, payload: str) -> dict:
        _, rid, yn = payload.split(":")
        row = self.db.one("SELECT * FROM td_erp WHERE id=:i AND kind='approval'", i=int(rid))
        if not row:
            raise Err("That button isn't valid any more.")
        if ctx.me["id"] != row["to_id"] and "staff" not in ctx.roles:
            raise Err("That approval isn't yours to decide")
        if row["status"] != "pending":
            raise Err({"approved": "That was already approved", "rejected": "That was already rejected"}.get(row["status"], "That request is closed"))
        status = "approved" if yn == "y" else "rejected"
        self.db.x("UPDATE td_erp SET status=:s, decided_by=:d, decided_at=:t, updated_at=:t WHERE id=:i", s=status, d=ctx.me["id"], t=D.now(), i=row["id"])
        self.event(ctx.me["id"], f"erp_{status}", row["erp_ref"], erp_id=row["id"])
        self.erp_callback(self.db.one("SELECT * FROM td_erp WHERE id=:i", i=row["id"]))
        return {"reply": f"{status.capitalize()}. The Travel Desk module has been told."}

    def erp_callback(self, row: dict) -> bool:
        """Tell the ERP the decision (best effort; it can always read GET /erp/v1/approvals/<ref>)."""
        url = os.getenv("TD_ERP_CALLBACK_URL", "")
        if not url or not url.lower().startswith("https://"):
            return False
        body = json.dumps(self.erp_status(row)).encode()
        req = urllib.request.Request(url, data=body, method="POST", headers={
            "Content-Type": "application/json", "Authorization": "Bearer " + os.getenv("TD_ERP_CALLBACK_KEY", "")})
        try:
            urllib.request.urlopen(req, timeout=10).read()
            return True
        except Exception as e:
            self.event(None, "erp_callback_failed", row["erp_ref"], error=f"{type(e).__name__}: {e}"[:200])
            return False

    # ── reading back ──
    def erp_status(self, row: dict) -> dict:
        return {"ref": row["erp_ref"], "kind": row["kind"], "status": row["status"], "to": row["to_name"], "detail": row["detail"],
                "decided_by": (self.hr.get(row["decided_by"]) or {}).get("empid") if row.get("decided_by") else None,
                "decided_at": row.get("decided_at"), "sent_at": row["created_at"]}

    def erp_lookup(self, kind: str, ref: str) -> dict:
        row = self.db.one("SELECT * FROM td_erp WHERE kind=:k AND erp_ref=:r", k=kind, r=_clean(ref, 100))
        if not row:
            raise Err("No such reference")
        return self.erp_status(row)

    # ── plumbing ──
    @staticmethod
    def _erp_ref(b: dict) -> str:
        ref = _clean(b.get("ref"), 100)
        if not ref:
            raise Err("ref is required: your own id for this event, so a retry is never sent twice")
        return ref

    @staticmethod
    def _erp_visit(b: dict) -> tuple[str, str, str]:
        v = b.get("visit") or {}
        bits = [x for x in (_clean(v.get("type"), 60), _clean(v.get("client"), 60), _clean(v.get("location"), 60)) if x]
        if not bits:
            raise Err("visit needs at least a type, client or location")
        a, z = R.iso(v.get("from")), R.iso(v.get("to"))
        dates = R.fmt_range(a, z or a) if a else "dates not given"
        return ", ".join(bits), dates, _clean(b.get("travel") or v.get("travel") or "As in the Travel Desk module", 220)

    def _erp_row(self, kind: str, ref: str, to: dict, b: dict) -> dict:
        row = self.db.one("SELECT * FROM td_erp WHERE kind=:k AND erp_ref=:r", k=kind, r=ref)
        if row and row["status"] == "failed":
            self.db.x("UPDATE td_erp SET status='queued', to_id=:i, to_phone=:p, to_name=:n, updated_at=:t WHERE id=:x", i=to["id"], p=to["mobile"], n=to["name"], t=D.now(), x=row["id"])
            return {**row, "status": "queued"}
        if row:
            return row
        recent = self.db.one("SELECT COUNT(*) AS c FROM td_erp WHERE to_id=:i AND created_at > :c", i=to["id"], c=D.ago(hours=1))
        if recent and recent["c"] >= MAX_PER_PERSON_HOUR:
            raise Err(f"Too many messages to {to['name']} in the last hour: refused")
        try:
            rid = self.db.x("INSERT INTO td_erp (kind, erp_ref, to_id, to_phone, to_name, status, payload, created_at, updated_at) VALUES (:k,:r,:i,:p,:n,'queued',:b,:t,:t)",
                            k=kind, r=ref, i=to["id"], p=to["mobile"], n=to["name"], b=D.dumps({k: v for k, v in b.items() if k != "file_url"}), t=D.now())
        except Exception:                                    # the same ref arrived twice at once: the unique index let one in
            row = self.db.one("SELECT * FROM td_erp WHERE kind=:k AND erp_ref=:r", k=kind, r=ref)
            if row:
                return row
            raise
        return self.db.one("SELECT * FROM td_erp WHERE id=:i", i=rid)

    def _erp_send(self, kind: str, ref: str, note: dict, to: dict, b: dict) -> dict:
        row = self._erp_row(kind, ref, to, b)
        if row["status"] != "queued":
            return self._erp_view(row, duplicate=True)
        return self._erp_deliver(row, note, ok_status="sent")

    def _erp_deliver(self, row: dict, note: dict, ok_status: str) -> dict:
        note = {**note, "no_log": True}                   # sent without its text going into any chat log (td_erp keeps it)
        held: list = []
        routed = self._route([note], held)
        if held:
            return self._erp_finish(row, "held", "Held: test mode, this number is not on the allowed list")
        err = None
        if not _within_rate():
            return self._erp_finish(row, "failed", "Rate limit: too many sends in a minute, retry the same ref shortly")
        try:
            res = (self.pusher or self._erp_push_http)(routed)
            err = (res[0] or {}).get("error") if res else "no answer from the sender"
        except Exception as e:
            err = f"{type(e).__name__}: {e}"[:200]
        if err:
            return self._erp_finish(row, "failed", str(err)[:300])
        return self._erp_finish(row, ok_status, "")

    def _erp_finish(self, row: dict, status: str, detail: str) -> dict:
        self.db.x("UPDATE td_erp SET status=:s, detail=:d, updated_at=:t WHERE id=:i", s=status, d=detail or None, t=D.now(), i=row["id"])
        self.event(None, f"erp_{row['kind']}_{status}", row["erp_ref"], erp_id=row["id"], to=row["to_name"])
        return self._erp_view({**row, "status": status, "detail": detail})

    def _erp_view(self, row: dict, duplicate: bool = False) -> dict:
        ok = row["status"] in ("sent", "pending", "approved", "rejected")
        return {"ok": True, "ref": row["erp_ref"], "status": row["status"], "delivered": ok, "to": row["to_name"],
                **({"detail": row["detail"]} if row.get("detail") else {}), **({"duplicate": True} if duplicate else {})}

    @staticmethod
    def _erp_push_http(notes: list) -> list:
        """The WhatsApp process holds the number's credentials: hand it the finished messages (it only sends, it decides nothing).
        TD_SENDER_URL = the Travel Desk's own WhatsApp process on aterp (http://127.0.0.1:17901); TD_OLD_SENDER_URL = the way back."""
        base, tok = (os.getenv("TD_SENDER_URL") or os.getenv("TD_OLD_SENDER_URL", "")).rstrip("/"), os.getenv("TD_TOKEN", "")
        if not base or not tok:
            raise RuntimeError("TD_SENDER_URL is not set")
        req = urllib.request.Request(base + "/td/deliver", data=json.dumps({"notes": notes}).encode(), method="POST",
                                     headers={"Content-Type": "application/json", "Authorization": f"Bearer {tok}"})
        return json.loads(urllib.request.urlopen(req, timeout=30).read().decode()).get("results") or []
