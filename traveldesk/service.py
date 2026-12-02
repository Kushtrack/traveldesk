"""The Travel Desk service: every part assembled, plus what the WhatsApp side calls:
identify a number, run a tool, take a button tap, give the model its context, build the daily digest."""
from __future__ import annotations

import os
from datetime import datetime, timedelta, timezone

from . import db as D
from . import notify as N
from . import rules as R
from .approvals import Approvals
from .core import TOOLS, Base, Ctx, Err
from .desk import Desk
from .drafts import Drafts
from .erp import Erp
from .hr import Directory, last10
from .lifecycle import Lifecycle

SKIP_WORDS = {"skip", "no", "nahi", "nahin", "nope", "none", "na", "n", "-"}
DRAFT_IDLE_H = 3          # an unfinished request nobody touches for this long is dropped; the next message starts a new one


class Service(Desk, Lifecycle, Approvals, Drafts, Erp, Base):
    def __init__(self, store: D.Db, directory: Directory):
        super().__init__(store, directory)

    # ── who is this ──
    def ctx_for(self, phone: str) -> Ctx | None:
        me = self.hr.by_phone(phone)
        if not me:
            return None
        return Ctx(last10(phone), me, self.roles_of(me))

    def ident(self, phone: str) -> dict:
        ctx = self.ctx_for(phone)
        if not ctx:
            return {"known": False}
        return {"known": True, "emp": self.pub(ctx.me), "roles": sorted(ctx.roles)}

    def tools_for(self, roles: set) -> list[dict]:
        out = []
        for t in TOOLS.values():
            w = t["who"]
            if w == "any" or (w == "approver" and roles & {"approver", "staff"}) or (w == "desk" and "desk" in roles) or (w == "staff" and "staff" in roles):
                out.append(t["decl"])
        return out

    # ── tools ──
    def call(self, phone: str, name: str, args: dict | None = None) -> dict:
        ctx = self.ctx_for(phone)
        if not ctx:
            return {"result": {"ok": False, "error": "This number is not registered as an employee"}, "notify": []}
        spec = TOOLS.get(name)
        if not spec or not any(d["name"] == name for d in self.tools_for(ctx.roles)):
            return {"result": {"ok": False, "error": f"{name} is not available to this person"}, "notify": []}
        try:
            res = getattr(self, spec["fn"])(ctx, **(args or {}))
            res = {"ok": True, **(res if isinstance(res, dict) else {"result": res})}
        except Err as e:
            res = {"ok": False, "error": str(e)}
        except TypeError as e:
            res = {"ok": False, "error": f"Those details don't fit {name}: {e}"}
        held: list = []
        routed = self._route(ctx.out, held)
        if held:
            res["test_mode_not_sent"] = held          # the model may say so; nobody outside the test list is messaged
        return {"result": res, "notify": routed}

    def allowed(self, phone: str) -> bool:
        """Test mode (TD_ALLOW = last-10 mobiles, comma separated): only those numbers are ever messaged. Empty = everyone."""
        allow = {last10(x) for x in os.getenv("TD_ALLOW", "").split(",") if x.strip()}
        return not allow or last10(phone) in allow

    def _route(self, notes: list[dict], held: list | None = None) -> list[dict]:
        """Each message goes as the free-form text when the person's 24-hour window is open, else as the approved template.
        In test mode a message to anyone not on the list is held back and named, never sent."""
        out = []
        for n in notes:
            if not self.allowed(n["to"]):
                self.event(n.get("to_id"), "held_by_test_mode", n.get("kind", ""), to=n["to"][-10:], name=n.get("name"))
                if held is not None:
                    held.append(f"{n.get('name')} ({n.get('kind')})")
                continue
            n = dict(n)
            n["via"] = "text" if self.window_open(n["to"]) else "template"
            self.add_msg(n["to"], "assistant", n["text"])
            out.append(n)
        return out

    # ── messages and history ──
    def add_msg(self, phone: str, role: str, text: str, wamid: str = ""):
        self.db.x("INSERT INTO td_msgs (phone, role, text, at, wamid) VALUES (:p,:r,:t,:a,:w)", p=last10(phone), r=role, t=(text or "")[:4000], a=D.now(), w=wamid or None)

    def history(self, phone: str, n: int = 14) -> list[dict]:
        """The chat of the trip in progress: only what came after the last trip began or ended."""
        epoch = int(self.session(phone).get("epoch") or 0)
        rows = self.db.q("SELECT role, text FROM td_msgs WHERE phone=:p AND id > :e ORDER BY id DESC LIMIT :n", p=last10(phone), e=epoch, n=n)
        return list(reversed(rows))

    def inbound(self, phone: str, wamid: str, text: str, files: list | None = None, kind: str = "text") -> dict:
        """A message arrived. Opens the 24-hour window, drops a repeat of the same message, keeps files for later tools."""
        if wamid:
            if self.db.one("SELECT 1 AS x FROM td_seen WHERE wamid=:w", w=wamid):
                return {"duplicate": True}
            self.db.x("INSERT INTO td_seen (wamid, at) VALUES (:w,:a)", w=wamid, a=D.now())
        st = self.session(phone)
        if files:
            st["files_in"] = list(dict.fromkeys((st.get("files_in") or []) + list(files)))[-10:]
        self.save_session(phone, st, inbound=True)
        self.add_msg(phone, "user", text, wamid)
        return {"duplicate": False}

    def prune(self, days: int = 30):
        cut = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat(timespec="seconds")
        self.db.x("DELETE FROM td_seen WHERE at < :c", c=cut)
        self.db.x("DELETE FROM td_msgs WHERE at < :c", c=cut)
        self.db.x("DELETE FROM td_erp WHERE created_at < :c", c=D.ago(days=180))      # the ERP keeps the record; this is only the send log

    # ── what the model is told each turn ──
    def context(self, phone: str) -> dict:
        ctx = self.ctx_for(phone)
        if not ctx:
            return {"known": False}
        st = self.session(phone)
        me = ctx.me
        out = {"known": True, "today": R.today().isoformat(), "weekday": R.today().strftime("%A"), "person": self.pub(me),
               "roles": sorted(ctx.roles), "tools": [d["name"] for d in self.tools_for(ctx.roles)]}
        if st.get("draft"):
            age_h = self._age_hours(st.get("draft_at"))
            if age_h is not None and age_h > DRAFT_IDLE_H:
                v = st["draft"].get("visit") or {}
                out["note"] = (f"An earlier unfinished request ({v.get('location') or 'no place yet'}) was dropped because nobody touched it for "
                               f"{int(age_h)} hours. Treat what they say now as a NEW request.")
                st.pop("draft", None)
                self.start_trip_history(phone, st, keep_last_user=True)
                self.save_session(phone, st)
            else:
                out["draft"] = self._review(ctx, st["draft"])
        pend = self.db.q("SELECT id FROM td_approvals WHERE status='pending' AND approver_id=:i", i=me["id"])
        if pend or "staff" in ctx.roles:
            n = len(self.db.q("SELECT id FROM td_approvals WHERE status='pending'")) if "staff" in ctx.roles else len(pend)
            out["approvals_waiting"] = n
        if "desk" in ctx.roles:
            out["desk_open_tickets"] = len(self.db.q("SELECT id FROM td_tickets WHERE status IN ('with_desk','in_progress','cancel_pending')"))
        if st.get("files_in"):
            out["files_just_sent"] = len(st["files_in"])
        if st.get("await_reason"):
            out["awaiting_reject_reason_for"] = st["await_reason"]
        out["profile"] = self._profile(me["id"])
        try:                                   # what they already submitted, so "it is urgent" is never "which request?"
            mine = self.my_requests(ctx)["requests"]
            out["open_requests"] = [{"request": r["request"], "what": r["what"], "dates": r["dates"],
                                     "status": (r["travel"][0]["status"] if r["travel"] else r["visit_status"])} for r in mine
                                    if r["visit_status"] not in ("closed", "withdrawn", "cancelled", "rejected")][:3]
        except Exception:
            pass
        return out

    @staticmethod
    def _age_hours(iso: str | None) -> float | None:
        try:
            return (datetime.now(timezone.utc) - datetime.fromisoformat(iso)).total_seconds() / 3600
        except (TypeError, ValueError):
            return None

    # ── buttons ──
    def button(self, phone: str, payload: str) -> dict:
        if str(payload or "").startswith("ea:"):               # the ERP's urgent approval: matched by the number we sent it to, Prime's list not needed
            return {**self.erp_tap_phone(phone, str(payload)), "notify": []}
        ctx = self.ctx_for(phone)
        if not ctx:
            return {"reply": "This number isn't registered as an employee, so I can't act on that.", "notify": []}
        payload = str(payload or "")
        try:
            if payload.startswith("ap:"):
                _, aid, yn = payload.split(":")
                res = self.decide_approval(ctx, int(aid), yn == "y")
                v = self.db.one("SELECT * FROM td_visits WHERE id=:i", i=R.unode(res["visit"], "V"))
                who = f"{self.emp(v['traveller_id'])['name']}, {v['location']} {self.dates_of(v)}"
                if yn == "y":
                    reply = f"Approved: {who}."
                else:
                    st = self.session(phone)
                    st["await_reason"] = int(aid)
                    self.save_session(phone, st)
                    reply = f"Rejected: {who}. Add a reason? Reply with it, or say skip."
                return {"reply": reply, "notify": self._route(ctx.out)}
            if payload.startswith("ea:"):
                return {**self.erp_tap(ctx, payload), "notify": []}
            if payload.startswith("dk:"):
                if "desk" not in ctx.roles:
                    return {"reply": "That ticket is for the travel desk.", "notify": []}
                d = self.desk_ticket(ctx, R.code("TD", int(payload.split(":")[1])))
                return {"reply": self._ticket_text(d), "notify": []}
        except Err as e:
            return {"reply": str(e), "notify": []}
        except (ValueError, IndexError):
            return {"reply": "That button isn't valid any more.", "notify": []}
        return {"reply": "That button isn't valid any more.", "notify": []}

    def _ticket_text(self, d: dict) -> str:
        t = d["traveller"]
        lines = [f"*{d['ticket']}* - {d['status']}{' (URGENT)' if d['urgent'] else ''}",
                 f"{t['name']} ({t['empid']}), {t['designation']}, {t['department']}",
                 f"Visit: {d['visit']['what']} | {d['visit']['dates']} | {d['visit']['purpose']}"]
        lines += [f"Leg {l['no']} [{l['status']}]: {l['line']}" for l in d["legs"]]
        if d["flags"]:
            lines.append("Flags: " + "; ".join(d["flags"]))
        lines.append("Tell me what to log, book or share.")
        return "\n".join(lines)

    def maybe_reason(self, phone: str, text: str) -> dict | None:
        """After a Reject tap the next message is the optional reason (or 'skip'). None = not a reason, carry on as normal."""
        st = self.session(phone)
        aid = st.get("await_reason")
        if not aid:
            return None
        st.pop("await_reason", None)
        self.save_session(phone, st)
        if str(text or "").strip().lower() in SKIP_WORDS or len(str(text or "")) > 600:
            return {"reply": "Okay.", "notify": []} if str(text or "").strip().lower() in SKIP_WORDS else None
        ctx = self.ctx_for(phone)
        a = self.db.one("SELECT * FROM td_approvals WHERE id=:i", i=int(aid))
        if not ctx or not a:
            return None
        self.db.x("UPDATE td_approvals SET note=:n WHERE id=:i", n=text.strip(), i=a["id"])
        v = self.db.one("SELECT * FROM td_visits WHERE id=:i", i=a["visit_id"])
        s = D.loads(a["summary"], {})
        for pid in dict.fromkeys([s.get("by") or v["raised_by_id"], v["traveller_id"]]):
            p = self.hr.get(pid)
            if p:
                self.notify(ctx, N.update(p, f"{self.visit_line(v)}, {self.dates_of(v)}", f"Reason from {ctx.me['name']}: {text.strip()}"))
        self.event(ctx.me["id"], "reject_reason", f"A-{a['id']}")
        return {"reply": "Noted, passed on.", "notify": self._route(ctx.out)}

    # ── the chain's batched update ──
    def digest(self, since_hours: int = 24) -> list[dict]:
        """One information-only message per person above the approvers (and the CoS / HR head): what was decided or raised lately."""
        cut = (datetime.now(timezone.utc) - timedelta(hours=since_hours)).isoformat(timespec="seconds")
        items: dict[str, list[str]] = {}
        stats = {"approved": 0, "rejected": 0, "urgent": 0}
        rows = self.db.q("SELECT * FROM td_approvals WHERE kind='visit' AND (decided_at >= :c OR created_at >= :c)", c=cut)
        for a in rows:
            v = self.db.one("SELECT * FROM td_visits WHERE id=:i", i=a["visit_id"])
            tr = self.hr.get(v["traveller_id"])
            if not tr:
                continue
            state = a["status"] if a["status"] in ("approved", "rejected") else "raised"
            if state in stats:
                stats[state] += 1
            line = f"{tr['name']} {v['location']} {state}"
            above = []
            appr = self.hr.get(a["approver_id"]) if a["approver_id"] else None
            if appr:
                above = self.hr.chain_above(appr)
            for s in self.staff("cos") + self.staff("hr_head"):
                above.append(s)
            for p in above:
                if p["id"] != tr["id"]:
                    items.setdefault(p["id"], []).append(line)
        day = R.today().strftime("%d %b")
        out = []
        for pid, lines in items.items():
            p = self.hr.get(pid) or next((s for s in self.staff("cos") + self.staff("hr_head") if s["id"] == pid), None)
            if not p:
                continue
            lines = list(dict.fromkeys(lines))
            summ = f"{stats['approved']} approved, {stats['rejected']} rejected, {len(lines)} request(s) in the update"
            out.append(N.digest(p, day, summ, " | ".join(lines[:8]) + (f" | and {len(lines) - 8} more" if len(lines) > 8 else "")))
        return self._route(out)

    # ── set up ──
    def add_staff(self, role: str, phone: str = "", emp_id: str = "", name: str = "") -> int:
        if role not in ("desk", "cos", "hr_head"):
            raise Err("role must be desk, cos or hr_head")
        if not (phone or emp_id):
            raise Err("give a phone or an employee id")
        emp = self.hr.get(emp_id) if emp_id else self.hr.by_phone(phone)
        return self.db.x("INSERT INTO td_staff (role, emp_id, phone, name, active) VALUES (:r,:e,:p,:n,1)",
                         r=role, e=emp["id"] if emp else None, p=last10(phone) if phone else (emp["mobile"] if emp else None),
                         n=name or (emp["name"] if emp else None))
