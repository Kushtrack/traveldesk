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
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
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


_CODE_KEYS = ("employee_code", "emp_code", "empid", "emp_id", "employee_id", "code", "id")
_NAME_KEYS = ("name", "full_name", "employee_name")
_MOBILE_KEYS = ("mobile", "mobile_no", "mobileno", "phone", "whatsapp", "contact")
# The WhatsApp templates this module sends (approved at Meta; the old td_raised_for_you / td_update / td_ticket invite replies, which the PRD forbids).
TPL_NOTICE = os.getenv("TD_TPL_NOTICE", "td_notice_fyi")
TPL_SHARE = os.getenv("TD_TPL_SHARE", "td_desk_share")
TPL_FILE = os.getenv("TD_TPL_FILE", "td_desk_file")


def _first(d: dict, keys) -> str:
    for k in keys:
        if d.get(k) not in (None, ""):
            return _clean(d[k], 120)
    return ""


def _snake(v):
    """The ERP writes camelCase (empCode, raisedBy, visitCode, urgencyReason, fileUrl): read it as snake_case; an own snake_case key wins."""
    if isinstance(v, dict):
        out = {}
        for k, x in v.items():
            out[k] = _snake(x)
        for k, x in v.items():
            n = re.sub(r"(?<=[a-z0-9])([A-Z])", lambda m: "_" + m.group(1).lower(), str(k)).lower()
            out.setdefault(n, _snake(x))
        return out
    return v


def _ist(ts) -> str:
    try:
        d = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
        if d.tzinfo is None:
            d = d.replace(tzinfo=timezone.utc)
        return d.astimezone(timezone(timedelta(hours=5, minutes=30))).isoformat(timespec="seconds")
    except Exception:
        return str(ts or "")


def _squash(s) -> str:
    return re.sub(r"\s+", "", str(s or "")).lower()


class Erp(Base):
    pusher = None                              # callable(list[note]) -> list[{"to", "error"}]; tests set it, production posts to the WhatsApp process (traveldesk/wa)

    # ── people ──
    @staticmethod
    def _erp_who(b: dict, role: str):
        """A person as the ERP sends them: a string (code, email or mobile), an object {code, name, mobile, email}, or flat keys
        (traveller + traveller_name + traveller_mobile)."""
        v = b.get(role)
        extra = {k: b.get(f"{role}_{k}") for k in ("code", "name", "mobile", "email") if b.get(f"{role}_{k}")}
        if isinstance(v, dict):
            return {**extra, **v}
        if extra:
            return {**({"code": v} if v and "code" not in extra else {}), **extra}
        return v

    def _erp_by_code(self, code: str) -> dict | None:
        want = _squash(code)
        if not want:
            return None
        for p in self.hr.search(code, 10):
            if want in (_squash(p["empid"]), _squash(p["email"])) and not p["left"]:
                return p
        return None

    def erp_person(self, ref, label: str) -> dict:
        """Who the ERP means. The ERP's own name and mobile win (it holds the number HR keeps: personal, then office, then alternate);
        Prime supplies the grade and reporting chain when the code matches. A person Prime does not know is accepted when the ERP
        sends code, name and mobile."""
        if isinstance(ref, dict):
            code, name, email = _first(ref, _CODE_KEYS), _first(ref, _NAME_KEYS), _first(ref, ("email", "official_email")).lower()
            mob = last10(_first(ref, _MOBILE_KEYS))
            if _first(ref, _MOBILE_KEYS) and len(mob) != 10:
                raise Err(f"{label}: the mobile number '{_first(ref, _MOBILE_KEYS)}' is not a 10-digit Indian mobile")
            p = self._erp_by_code(code) or (self._erp_by_code(email) if email else None)
            if p:
                return {**p, "mobile": mob or p["mobile"], "name": p["name"] or name}
            if code and name and mob:
                return {"id": f"erp-{_squash(code)}", "empid": code, "name": name, "mobile": mob, "email": email, "left": False, "grade": "",
                        "department": "", "designation": "", "rm_id": None, "location": "", "status": "", "doj": ""}
            if mob and not code:
                ref = mob                                          # only a mobile: the string path below needs exactly one match
            else:
                raise Err(f"{label} '{code or name}' is not known: send employee code, name and mobile")
        q = _clean(ref, 120)
        if not q:
            raise Err(f"{label} is required (employee code, official email or mobile)")
        p = self.hr.get(q)
        if p and not p["left"]:
            return p
        digits = re.sub(r"\D", "", q)
        hits = [x for x in self.hr.search(q, 10)
                if _squash(q) in (_squash(x["empid"]), _squash(x["email"])) or (len(digits) >= 10 and x["mobile"] == digits[-10:])]
        if len(hits) != 1:
            raise Err(f"{label} '{q}' does not match exactly one active employee")
        return hits[0]

    def _erp_raiser(self, b: dict, fallback: dict) -> dict:
        """The one who raised it is only shown by name: never refuse a message because that person cannot be matched."""
        v = self._erp_who(b, "raised_by")
        if not v:
            return fallback
        try:
            return self.erp_person(v, "raised_by")
        except Err:
            nm = _first(v, _NAME_KEYS) if isinstance(v, dict) else _clean(v, 80)
            return {"id": "", "name": nm or "the Travel Desk", "empid": ""}

    # ── the three kinds ──
    def erp_notice(self, b: dict) -> dict:
        b = _snake(b)
        ref = self._erp_ref(b)
        trav = self.erp_person(self._erp_who(b, "traveller"), "traveller")
        raiser = self._erp_raiser(b, {"id": "", "name": "the Travel Desk", "empid": ""})
        event = str(b.get("event") or "raised")
        if event not in ("raised", "added"):
            raise Err("event must be 'raised' (a visit or ticket raised on their behalf) or 'added' (added to an existing ticket)")
        vline, dates, travel = self._erp_visit(b)
        n = N.raised_for_you(trav, raiser, vline, dates, travel)
        first = trav["name"].split()[0]
        n["text"] = (f"*Travel arrangements started in your name*\nHi {first}, {raiser['name']} "
                     f"{'has started travel arrangements in your name' if event == 'raised' else 'has added you to a travel request'}: {vline}, {dates}.\n"
                     f"Travel: {travel}\nThis is for your information. If something is wrong, please withdraw it in the Travel Desk module.")
        # the approved template: "Hi {{1}}, {{2}} has started travel arrangements in your name: {{3}}, {{4}}. This is for your information. ..."
        n["template"] = {"name": TPL_NOTICE, "buttons": [], "params": [first, N._v(raiser["name"], 80), N._v(vline), N._v(f"{dates}. Travel: {travel}", 300)]}
        return self._erp_send("notice", ref, n, trav, b)

    def erp_approval(self, b: dict) -> dict:
        b = _snake(b)
        ref = self._erp_ref(b)
        trav = self.erp_person(self._erp_who(b, "traveller"), "traveller")
        raiser = self._erp_raiser(b, {"id": "", "name": "Not stated", "empid": ""})     # the urgent payload has no raisedBy: never say "Self"
        reason = _clean(b.get("urgency_reason"))
        if not reason:
            raise Err("urgency_reason is required for a flight within 2 days")
        fdate = R.iso(b.get("flight_date"))
        if fdate and not R.is_urgent({"mode": "flight", "date": fdate}):       # the ERP decides what is urgent; a date it sends is only checked
            raise Err(f"flight_date {fdate} is not within {R.URGENT_DAYS} days, so it is not an urgent flight")
        covering = None
        if self._erp_who(b, "approver"):
            appr = self.erp_person(self._erp_who(b, "approver"), "approver")    # the ERP resolved the approver (PRD rule): used as sent
        else:
            appr, covering = self.approver_of(trav)
            if not appr:
                raise Err("No approver could be found for this traveller: pass `approver`")
        vline, dates, _ = self._erp_visit(b)
        flight = _clean(b.get("flight") or b.get("travel") or ", ".join(x for x in (_clean(b.get("location"), 60), dates) if x) or "Urgent flight", 200)
        row = self._erp_row("approval", ref, appr, b)
        if row["status"] != "queued":
            return self._erp_view(row, duplicate=True)
        tv = {**trav, "name": f"{trav['name']} ({trav['empid']})" if trav.get("empid") else trav["name"]}      # traveller name and employee code
        n = N.approval(appr, tv, raiser, vline, dates, flight, "Urgent flight (within 2 days)", f"Urgency reason: {reason}", row["id"], covering)
        yes, no = f"ea:{row['id']}:y", f"ea:{row['id']}:n"
        n["template"]["buttons"] = [yes, no]
        n["buttons"] = [{"id": yes, "title": "Approve"}, {"id": no, "title": "Reject"}]
        return self._erp_deliver(row, n, ok_status="pending")

    def erp_share(self, b: dict) -> dict:
        b = _snake(b)
        ref = self._erp_ref(b)
        to = self.erp_person(self._erp_who(b, "to") or self._erp_who(b, "traveller"), "to")
        msg = _clean(b.get("message"), MSG_LEN)
        url = _clean(b.get("file_url"), 600)
        if not msg and not url:
            raise Err("message or file_url is required")
        trip = _clean(self._erp_codes(b) or b.get("ticket_ref") or "your travel request", 120)
        first = to["name"].split()[0] if to["name"] else "there"
        if url:
            host = (urlparse(url).hostname or "").lower()
            allow = [h.strip().lower() for h in os.getenv("TD_ERP_FILE_HOSTS", "").split(",") if h.strip()]
            if urlparse(url).scheme != "https" or not host or (allow and not any(host == h or host.endswith("." + h) for h in allow)):
                raise Err("file_url must be an https link on an allowed host")
            fname = _clean(b.get("file_name") or "Travel-Desk-file", 100)
            n = N.ticket_doc(to, trip, msg or "File shared by the Travel Desk", url, fname)
            n["text"] = f"Hi {first}, the Travel Desk shared a file for {trip}: {msg or fname} Please use the Travel Desk module for anything further."
            n["template"] = {"name": TPL_FILE, "buttons": [], "doc_url": url, "doc_name": fname,
                             "params": [first, N._v(trip, 120), N._v(msg or fname, 500)]}
        else:
            n = N.update(to, trip, msg)
            n["text"] = f"Hi {first}, the Travel Desk shared an update on {trip}: {msg} Please use the Travel Desk module for anything further."
            n["template"] = {"name": TPL_SHARE, "buttons": [], "params": [first, N._v(trip, 120), N._v(msg, 500)]}
        return self._erp_send("share", ref, n, to, b)

    # ── the tap ──
    def erp_tap(self, ctx, payload: str, phone: str | None = None) -> dict:
        """An Approve / Reject tap. The approver is who the ERP named, matched by the number we sent to: that person need not be in Prime's list."""
        _, rid, yn = payload.split(":")
        row = self.db.one("SELECT * FROM td_erp WHERE id=:i AND kind='approval'", i=int(rid))
        if not row:
            raise Err("That button isn't valid any more.")
        sender = last10(phone or (ctx.phone if ctx else ""))
        is_approver = bool(sender) and sender == last10(row["to_phone"])
        if not is_approver and not (ctx and (ctx.me["id"] == row["to_id"] or "staff" in ctx.roles)):
            raise Err("That approval isn't yours to decide")
        if row["status"] != "pending":
            raise Err({"approved": "That was already approved", "rejected": "That was already rejected"}.get(row["status"], "That request is closed"))
        status = "approved" if yn == "y" else "rejected"
        who = ctx.me["id"] if ctx else row["to_id"]
        # `note` holds the approver's employee code as the ERP knows it: the ERP gets that back, not our internal id
        self.db.x("UPDATE td_erp SET status=:s, decided_by=:d, decided_at=:t, updated_at=:t WHERE id=:i AND status='pending'", s=status, d=who, t=D.now(), i=row["id"])
        self.event(who, f"erp_{status}", row["erp_ref"], erp_id=row["id"])
        told = self.erp_callback(self.db.one("SELECT * FROM td_erp WHERE id=:i", i=row["id"]))
        if told:
            return {"reply": f"{status.capitalize()}. The Travel Desk module has been told."}
        # never say "told" when it was not: the decision is kept and re-sent until the ERP takes it
        return {"reply": f"{status.capitalize()}. Recorded. The Travel Desk module will be updated shortly."}

    def erp_tap_phone(self, phone: str, payload: str) -> dict:
        try:
            return self.erp_tap(self.ctx_for(phone), payload, phone)
        except (Err, ValueError) as e:
            return {"reply": str(e) if isinstance(e, Err) else "That button isn't valid any more."}

    def erp_callback(self, row: dict) -> bool:
        """Tell the ERP the decision: POST to TD_ERP_CALLBACK_URL, key in TD_ERP_CALLBACK_KEY (sent as Bearer and X-API-Key; or only in the header
        named by TD_ERP_CALLBACK_HEADER). Marked ok only on a 2xx answer; erp_retry_callbacks tries again with a growing gap until it is."""
        url = os.getenv("TD_ERP_CALLBACK_URL", "")
        if not url or not url.lower().startswith("https://"):
            return False
        key, only = os.getenv("TD_ERP_CALLBACK_KEY", ""), os.getenv("TD_ERP_CALLBACK_HEADER", "").strip()
        headers = {"Content-Type": "application/json", "User-Agent": "Axestrack-TravelDesk-WhatsApp/1"}
        headers.update({only: key} if only else {"Authorization": "Bearer " + key, "X-Travel-WhatsApp-Key": key})
        st = self.erp_status(row)
        # the ERP's own shape (2 Dec): ref as they sent it, APPROVED / REJECTED, the approver's code, the time in IST; it answers IGNORED when already processed (still a 2xx)
        ok_word = "APPROVED" if st["status"] == "approved" else "REJECTED"
        body = json.dumps({"ref": st["ref"], "decision": ok_word, "approverEmpCode": st["decided_by"], "decidedAt": _ist(st["decided_at"]),
                           "remark": f"{ok_word.capitalize()} via WhatsApp"}).encode()
        ok, err, code = False, "", 0
        try:
            with urllib.request.urlopen(urllib.request.Request(url, data=body, method="POST", headers=headers), timeout=10) as r:
                code = r.status
                ok = 200 <= r.status < 300
                err = "" if ok else f"HTTP {r.status}"
        except urllib.error.HTTPError as e:                        # keep what the ERP said: "HTTP 409" alone cannot be acted on
            code = e.code
            try:
                said = e.read(400).decode("utf-8", "replace")
            except Exception:
                said = ""
            err = f"HTTP {e.code}: {_clean(said, 300)}"
        except Exception as e:
            err = f"{type(e).__name__}: {e}"[:200]
        # 5xx, timeouts and a refused key (401/403) can heal: keep trying. 400/404/409/422 will not change by asking again: stop and say so.
        tries = int(row.get("cb_tries") or 0) + 1
        refused = (not ok) and code in (400, 404, 409, 410, 422) and tries >= 3
        status = "ok" if ok else ("refused" if refused else "failed")
        self.db.x("UPDATE td_erp SET cb_status=:s, cb_at=:t, cb_tries=COALESCE(cb_tries,0)+1 WHERE id=:i", s=status, t=D.now(), i=row["id"])
        kind = "erp_callback_ok" if ok else ("erp_callback_refused" if refused else "erp_callback_failed")
        self.event(None, kind, row["erp_ref"], **({} if ok else {"error": err, "tries": tries}))
        return ok

    def erp_retry_callbacks(self) -> int:
        """Decisions the ERP has not acknowledged (it was down, a wrong key): gaps of 1, 2, 4 ... 60 minutes (then hourly), for 7 days.
        A decision the ERP refused for good (400/404/409/422 three times) is not retried, and one marked `parked` by hand waits for a person: both show in /health/callbacks and the log."""
        if not os.getenv("TD_ERP_CALLBACK_URL", ""):
            return 0
        done = 0
        for row in self.db.q("SELECT * FROM td_erp WHERE kind='approval' AND status IN ('approved','rejected') AND COALESCE(cb_status,'') NOT IN ('ok','refused','parked') "
                             "AND decided_at > :c ORDER BY id LIMIT 20", c=D.ago(days=7)):
            tries = int(row.get("cb_tries") or 0)
            if tries:
                age = self._age_hours(row.get("cb_at"))
                if age is not None and age * 60 < min(60, 2 ** min(tries - 1, 10)):
                    continue
            done += 1 if self.erp_callback(row) else 0
        return done

    def erp_undelivered(self, older_min: int = 15) -> list[dict]:
        """Decisions people made on WhatsApp that the ERP has not accepted (still retrying, or refused for good). Empty = nothing is lost."""
        return self.db.q("SELECT erp_ref, status, decided_at, cb_status, cb_tries, cb_at FROM td_erp WHERE kind='approval' AND status IN ('approved','rejected') "
                         "AND COALESCE(cb_status,'')<>'ok' AND decided_at < :c AND decided_at > :w ORDER BY id", c=D.ago(hours=older_min / 60), w=D.ago(days=14))

    # ── reading back ──
    def erp_status(self, row: dict) -> dict:
        code = None
        if row.get("decided_by"):
            code = row.get("note") or (self.hr.get(row["decided_by"]) or {}).get("empid") or str(row["decided_by"]).removeprefix("erp-")
        return {"ref": row["erp_ref"], "kind": row["kind"], "status": row["status"], "to": row["to_name"], "detail": row["detail"],
                "decided_by": code, "decided_at": row.get("decided_at"), "sent_at": row["created_at"]}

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
    def _erp_codes(b: dict) -> str:
        """The ERP's visit code and ticket code: both go in every message so the person can search for the record in Travel Desk."""
        v = b.get("visit") if isinstance(b.get("visit"), dict) else {}
        vc = _clean(b.get("visit_code") or v.get("visit_code") or v.get("code") or b.get("visit_no") or b.get("visit_id") or v.get("id"), 40)
        tc = _clean(b.get("ticket_code") or v.get("ticket_code") or b.get("ticket") or b.get("ticket_no") or b.get("ticket_id") or v.get("ticket"), 40)
        return ", ".join(x for x in ((f"Visit {vc}" if vc else ""), (f"Ticket {tc}" if tc else "")) if x)

    @staticmethod
    def _erp_visit(b: dict) -> tuple[str, str, str]:
        v = b.get("visit") if isinstance(b.get("visit"), dict) else {}
        bits = [x for x in (_clean(v.get("type"), 60), _clean(v.get("client"), 60), _clean(v.get("location") or b.get("location"), 60),
                            _clean(v.get("summary") or b.get("summary"), 120)) if x]
        if not bits:
            raise Err("visit needs at least a summary, location, type or client")
        codes = Erp._erp_codes(b)
        if codes:
            bits.insert(0, codes)
        a, z = R.iso(v.get("from")), R.iso(v.get("to"))
        dates = R.fmt_range(a, z or a) if a else (_clean(b.get("dates") or v.get("dates"), 60) or "dates not given")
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
            rid = self.db.x("INSERT INTO td_erp (kind, erp_ref, to_id, to_phone, to_name, status, payload, note, created_at, updated_at) VALUES (:k,:r,:i,:p,:n,'queued',:b,:c,:t,:t)",
                            k=kind, r=ref, i=to["id"], p=to["mobile"], n=to["name"], c=to.get("empid") or None,
                            b=D.dumps({k: v for k, v in b.items() if k != "file_url"}), t=D.now())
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
