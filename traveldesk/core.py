"""Shared base of the Travel Desk service: who is calling, sessions, the tool registry, helpers every part uses."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

from . import db as D
from . import notify as N
from . import rules as R
from .hr import Directory, last10

WINDOW_HOURS = 23.5            # Meta's customer-service window is 24 h; kept a little inside it


class Err(Exception):
    """A refusal with the words the person should read."""


TOOLS: dict[str, dict] = {}


def S(kind: str, desc: str = "", enum: list | None = None, items: dict | None = None, props: dict | None = None) -> dict:
    o = {"type": kind.upper(), "description": desc}
    if enum:
        o["enum"] = enum
    if items:
        o["items"] = items
    if props:
        o["properties"] = props
    return o


def tool(name: str, desc: str, props: dict | None = None, required: list | None = None, who: str = "any"):
    """Register a method as a tool the model may call. `who`: any | approver | desk | staff."""
    def deco(fn):
        TOOLS[name] = {"fn": fn.__name__, "who": who, "decl": {
            "name": name, "description": desc,
            "parameters": {"type": "OBJECT", "properties": props or {}, **({"required": required} if required else {})}}}
        return fn
    return deco


class Ctx:
    def __init__(self, phone: str, me: dict | None, roles: set):
        self.phone, self.me, self.roles = phone, me, roles
        self.out: list[dict] = []
        self.files: list[str] = []


class Base:
    def __init__(self, store: D.Db, directory: Directory):
        self.db = store
        self.hr = directory

    # ── people and roles ──
    def staff(self, role: str) -> list[dict]:
        """Employees (or bare numbers) in a staff role: desk, cos, hr_head."""
        out = []
        for r in self.db.q("SELECT * FROM td_staff WHERE role=:r AND active=1 ORDER BY id", r=role):
            emp = self.hr.get(r["emp_id"]) if r["emp_id"] else (self.hr.by_phone(r["phone"]) if r["phone"] else None)
            if emp is None and r["phone"]:
                emp = {"id": f"staff-{r['id']}", "name": r["name"] or "Team", "mobile": last10(r["phone"]), "email": "", "left": False,
                       "grade": "", "department": "", "designation": "", "rm_id": None, "empid": "", "location": "", "status": "", "doj": ""}
            if emp:
                out.append(emp)
        return out

    def roles_of(self, emp: dict | None) -> set:
        roles = set()
        if not emp:
            return roles
        roles.add("traveller")
        for r in ("desk", "cos", "hr_head"):
            if any(s["id"] == emp["id"] or s["mobile"] == emp["mobile"] for s in self.staff(r)):
                roles.add(r)
        if roles & {"cos", "hr_head"}:
            roles.add("staff")
        from .hr import grade_rank, MIN_APPROVER_GRADE
        if grade_rank(emp["grade"]) >= grade_rank(MIN_APPROVER_GRADE) or self.db.one(
                "SELECT 1 AS x FROM td_approvals WHERE approver_id=:i LIMIT 1", i=emp["id"]):
            roles.add("approver")
        return roles

    def unavailable_ids(self) -> set:
        t = R.today().isoformat()
        return {r["emp_id"] for r in self.db.q("SELECT emp_id FROM td_unavailable WHERE until_date >= :t", t=t)}

    def approver_of(self, traveller: dict) -> tuple[dict | None, str | None]:
        """(who approves, the name they stand in for). The reporting chain per the PRD; if that person has left or
        is away, the CoS or HR head approves instead (logged); if there is none of those, the next one up."""
        normal = self.hr.approver_for(traveller, skip_left=False)
        away = self.unavailable_ids()
        if normal and not normal["left"] and normal["id"] not in away:
            return normal, None
        for role in ("cos", "hr_head"):
            for s in self.staff(role):
                if s["id"] not in away and s["id"] != traveller["id"]:
                    return s, (normal["name"] if normal else None)
        up = self.hr.approver_for(traveller, skip=away | ({normal["id"]} if normal else set()))
        return (up, normal["name"] if normal else None) if up else (None, normal["name"] if normal else None)

    # ── sessions ──
    def session(self, phone: str) -> dict:
        r = self.db.one("SELECT * FROM td_sessions WHERE phone=:p", p=last10(phone))
        return D.loads(r["state"], {}) if r else {}

    def save_session(self, phone: str, state: dict, inbound: bool = False):
        p = last10(phone)
        t = D.now()
        if "draft" not in state:
            state.pop("draft_at", None)
        elif not inbound:
            state["draft_at"] = t                      # the draft's age: a draft nobody touches for hours is dropped (service.context)
        if self.db.one("SELECT 1 AS x FROM td_sessions WHERE phone=:p", p=p):
            self.db.x("UPDATE td_sessions SET state=:s, updated_at=:t" + (", last_inbound_at=:t" if inbound else "") + " WHERE phone=:p",
                      s=D.dumps(state), t=t, p=p)
        else:
            self.db.x("INSERT INTO td_sessions (phone, state, last_inbound_at, updated_at) VALUES (:p, :s, :l, :t)",
                      p=p, s=D.dumps(state), l=t if inbound else None, t=t)

    def start_trip_history(self, phone: str, state: dict, keep_last_user: bool):
        """From now the chat the model sees starts afresh: one trip, one conversation. `keep_last_user` keeps the message that
        started the new trip (it describes it); otherwise everything so far is a finished trip."""
        p = last10(phone)
        if keep_last_user:
            u = self.db.one("SELECT MAX(id) AS i FROM td_msgs WHERE phone=:p AND role='user'", p=p)
            before = self.db.one("SELECT MAX(id) AS i FROM td_msgs WHERE phone=:p AND id < :u", p=p, u=(u or {}).get("i") or 0)
            state["epoch"] = (before or {}).get("i") or 0
        else:
            m = self.db.one("SELECT MAX(id) AS i FROM td_msgs WHERE phone=:p", p=p)
            state["epoch"] = (m or {}).get("i") or 0

    def window_open(self, phone: str) -> bool:
        r = self.db.one("SELECT last_inbound_at FROM td_sessions WHERE phone=:p", p=last10(phone))
        if not r or not r["last_inbound_at"]:
            return False
        try:
            at = datetime.fromisoformat(r["last_inbound_at"])
        except ValueError:
            return False
        return datetime.now(timezone.utc) - at < timedelta(hours=WINDOW_HOURS)

    def event(self, actor_id, what: str, ref: str = "", **data):
        self.db.x("INSERT INTO td_events (at, actor_id, kind, ref, data) VALUES (:t, :a, :k, :r, :d)",
                  t=D.now(), a=str(actor_id or ""), k=what, r=ref, d=D.dumps(data))

    # ── people shown to people ──
    def pub(self, p: dict) -> dict:
        return {"id": p["id"], "name": p["name"], "empid": p["empid"], "department": p["department"],
                "designation": p["designation"], "location": p["location"]}

    def emp(self, emp_id) -> dict:
        e = self.hr.get(emp_id)
        if not e:
            raise Err("I can't find that person in HR")
        return e

    # ── formatting a visit / ticket ──
    def visit_line(self, v: dict) -> str:
        bits = [v.get("visit_type") or "Visit"]
        if v.get("client"):
            bits.append(v["client"])
        if v.get("location"):
            bits.append(v["location"])
        return ", ".join(bits)

    def dates_of(self, v: dict) -> str:
        return R.fmt_range(v.get("from_date"), v.get("to_date"))

    def legs_of(self, ticket_id: int, live_only: bool = True) -> list[dict]:
        rows = self.db.q("SELECT * FROM td_legs WHERE ticket_id=:t ORDER BY id", t=ticket_id)
        out = []
        for r in rows:
            if live_only and r["status"] in ("withdrawn", "rejected", "cancelled"):
                continue
            out.append({**r, "modes": D.loads(r["modes"], []), "pending": D.loads(r["pending"]), "snapshot": D.loads(r["snapshot"])})
        return out

    def travel_line(self, ticket_id: int) -> str:
        legs = self.legs_of(ticket_id)
        return " | ".join(R.leg_line(l) for l in legs) if legs else "No travel added yet"

    def notify(self, ctx: Ctx, n: dict | None):
        if n:
            ctx.out.append(n)

    def to_desk(self, ctx: Ctx, event: str, ticket: dict, details: str):
        trav = self.emp(ticket["traveller_id"])
        tcode = R.code("TD", ticket["id"])
        for m in self.staff("desk"):
            self.notify(ctx, N.desk_alert(m, event, tcode, trav["name"], details, ticket["id"]))

    def can_see(self, ctx: Ctx, ticket: dict) -> bool:
        """A ticket belongs to its traveller, whoever raised it, its approver, the staff and the desk."""
        me = ctx.me
        if not me:
            return False
        if ctx.roles & {"desk", "staff"}:
            return True
        v = self.db.one("SELECT * FROM td_visits WHERE id=:i", i=ticket["visit_id"]) or {}
        return me["id"] in (ticket["traveller_id"], v.get("raised_by_id"), v.get("approver_id"))
