"""Who is who: Prime's people directory (the same list Meeting Notes keeps, `Admin/getAllAdmin.json`).

It gives every employee's mobile, email, department, designation, grade, reporting manager and whether they have
left. Kept in memory and in `td_people` (so a Prime outage never stops the bot), refreshed three times a day.

The PRD's approver rule lives here: the reporting manager if at GM level or above, else the first manager at GM
level or above further up the chain. Grades read S-1 (AGM), S-2 (DGM), S-3 (GM), then P (AVP, VP, SVP), D
(directors), T (C-level): the order is I < E < M < S < P < D < T, then the number, then A < B.
"""
from __future__ import annotations

import os
import re
import threading
import time

from . import db as D

DIRECTORY_URL = os.getenv("PRIME_DIRECTORY_URL", "https://primeapis.elogist.in/Admin/getAllAdmin.json")
REFRESH_SECONDS = int(os.getenv("TD_DIRECTORY_REFRESH_S", str(6 * 3600)))
MIN_APPROVER_GRADE = os.getenv("TD_MIN_APPROVER_GRADE", "S-3")        # "GM level or above"
_LETTER = {"I": 0, "E": 1, "M": 2, "S": 3, "P": 4, "D": 5, "T": 6}


def grade_rank(grade: str | None) -> int:
    """A sortable number for a grade like E-1B, S-3A, T-2; -1 when there is none."""
    m = re.match(r"^\s*([A-Za-z])\s*-?\s*(\d*)\s*([A-Za-z]?)\s*$", str(grade or ""))
    if not m or m.group(1).upper() not in _LETTER:
        return -1
    num = int(m.group(2) or 0)
    sub = ord(m.group(3).upper()) - 64 if m.group(3) else 0
    return _LETTER[m.group(1).upper()] * 1000 + num * 10 + sub


def last10(phone) -> str:
    d = re.sub(r"\D", "", str(phone or ""))
    return d[-10:] if len(d) >= 10 else d


def _clean(row: dict) -> dict:
    left = bool(str(row.get("_dol") or "").strip())
    return {"id": str(row.get("id")), "name": str(row.get("name") or "").strip(),
            "email": str(row.get("email") or "").strip().lower(), "empid": str(row.get("empid") or "").strip(),
            "mobile": last10(row.get("mobileno")), "department": str(row.get("department_name") or "").strip(),
            "designation": str(row.get("designation") or "").strip(), "grade": str(row.get("grade") or "").strip(),
            "rm_id": str(row.get("_reporting_user_id") or "").strip() or None,
            "location": str(row.get("work_location") or "").strip(), "status": str(row.get("employeestatus") or "").strip(),
            "doj": str(row.get("_doj") or row.get("doj") or "").strip(), "left": left}


class Directory:
    def __init__(self, store: D.Db, token: str = "", fetch=None):
        self.db = store
        self.token = token
        self._fetch = fetch                     # tests pass a function returning the raw rows
        self._lock = threading.Lock()
        self._people: dict[str, dict] = {}
        self._by_mobile: dict[str, list] = {}
        self._loaded_at = 0.0
        self._tried_at = 0.0

    # ── loading ──
    def _http(self) -> list[dict]:
        import httpx
        if not self.token:
            raise RuntimeError("no Prime directory key")
        r = httpx.get(DIRECTORY_URL, timeout=60, headers={
            "accept": "application/json", "content-type": "application/json", "authkey": self.token,
            "apptype": "dashboard", "entrymode": "3", "version": "1.0"})
        r.raise_for_status()
        d = r.json()
        rows = d.get("data") if isinstance(d, dict) else d
        if not isinstance(rows, list) or not rows:
            raise RuntimeError("Prime's people list came back empty")
        return rows

    def _index(self, people: list[dict]):
        self._people = {p["id"]: p for p in people if p["id"] and p["name"]}
        self._by_mobile = {}
        for p in self._people.values():
            if p["mobile"]:
                self._by_mobile.setdefault(p["mobile"], []).append(p)
        self._loaded_at = time.time()

    def refresh(self, force: bool = False) -> int:
        with self._lock:
            if not force and self._people and time.time() - self._loaded_at < REFRESH_SECONDS:
                return len(self._people)
            if not force and time.time() - self._tried_at < 60:      # a failing Prime is asked once a minute, not per message
                return len(self._people)
            self._tried_at = time.time()
            try:
                rows = (self._fetch or self._http)()
                people = [_clean(r) for r in rows]
                self._index(people)
                with self.db.tx():
                    self.db.x("DELETE FROM td_people")
                    for p in people:
                        self.db.x("INSERT INTO td_people (emp_id, data, seen_at) VALUES (:i, :d, :t)",
                                  i=p["id"], d=D.dumps(p), t=D.now())
                return len(self._people)
            except Exception as e:
                print(f"[traveldesk] Prime directory refresh failed: {type(e).__name__}: {e}", flush=True)
                if not self._people:
                    rows = self.db.q("SELECT data FROM td_people")
                    if rows:
                        self._index([D.loads(r["data"], {}) for r in rows])
                return len(self._people)

    def _ready(self):
        if not self._people or time.time() - self._loaded_at >= REFRESH_SECONDS:
            self.refresh()

    # ── lookups ──
    def get(self, emp_id) -> dict | None:
        self._ready()
        return self._people.get(str(emp_id)) if emp_id is not None else None

    def by_phone(self, phone) -> dict | None:
        """The one active employee with this mobile; None if none or (rarely) two people share it."""
        self._ready()
        hits = [p for p in self._by_mobile.get(last10(phone), []) if not p["left"]]
        return hits[0] if len(hits) == 1 else None

    def search(self, query: str, limit: int = 6) -> list[dict]:
        """People whose name, employee code, email or mobile matches. A full code, email or mobile is one person."""
        self._ready()
        q = str(query or "").strip().lower()
        if not q:
            return []
        digits = re.sub(r"\D", "", q)
        live = [p for p in self._people.values() if not p["left"]]
        if len(digits) >= 10:
            return [p for p in live if p["mobile"] == digits[-10:]][:limit]
        exact = [p for p in live if q in (p["empid"].lower(), p["email"], p["name"].lower())]
        if exact:
            return exact[:limit]
        words = [w for w in re.split(r"[^\w]+", q) if w]
        hits = [p for p in live if all(w in p["name"].lower() for w in words)]
        hits.sort(key=lambda p: (len(p["name"]), p["name"]))
        return hits[:limit]

    def manager(self, emp: dict) -> dict | None:
        m = self.get(emp.get("rm_id")) if emp else None
        return m if m and m["id"] != emp["id"] else None

    def chain_above(self, emp: dict, limit: int = 12) -> list[dict]:
        out, seen, cur = [], {emp["id"]}, emp
        while len(out) < limit:
            m = self.manager(cur)
            if not m or m["id"] in seen:
                break
            out.append(m)
            seen.add(m["id"])
            cur = m
        return out

    def approver_for(self, emp: dict, skip: set | None = None, skip_left: bool = True) -> dict | None:
        """The PRD's rule: RM if GM or above, else the first GM or above up the chain. `skip` are people who are
        away: the search goes on above them (and above people who have left, unless skip_left is False)."""
        floor = grade_rank(MIN_APPROVER_GRADE)
        for m in self.chain_above(emp):
            if skip and m["id"] in skip:
                continue
            if skip_left and m["left"]:
                continue
            if grade_rank(m["grade"]) >= floor:
                return m
        return None

    def complete(self, emp: dict) -> list[str]:
        """What HR still lacks for this person (the PRD blocks a submit until HR data is complete)."""
        missing = []
        for k, label in (("mobile", "mobile"), ("email", "official email"), ("department", "department"),
                         ("designation", "designation")):
            if not emp.get(k):
                missing.append(label)
        return missing
