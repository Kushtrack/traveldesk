"""Raising a request in chat: find people, the saved profile, the draft (visit + legs + travellers), review, submit.

The draft lives in the person's session. Every tool returns what is still missing and the PRD's exact messages for
anything wrong, so the model only ever has to ask about the next missing thing. Nothing is saved to the real tables
until `draft_submit`, which writes everything or nothing.
"""
from __future__ import annotations

import re

from . import db as D
from . import notify as N
from . import rules as R
from .core import Base, Ctx, Err, S, tool

PROFILE_FIELDS = ["name_as_id", "home_city", "flight_seat", "flight_meal", "train_berth", "bus_seat"]
MODE_PROPS = {
    "mode": S("string", "flight, train, bus, cab or hotel", enum=list(R.MODES)),
    "from": S("string", "From (flight, train, bus)"), "to": S("string", "To (flight, train, bus)"),
    "date": S("string", "Travel date, YYYY-MM-DD"), "time": S("string", "Preferred time, like 07:00"),
    "seat": S("string", "Flight seat, or bus seat (Lower single, Upper single, Lower side, Upper side)"),
    "meal": S("string", "Flight meal"), "berth": S("string", "Train berth: Lower, Upper, Side lower, Side upper"),
    "urgency_reason": S("string", "Why, for a flight within 2 days"),
    "location": S("string", "Cab pickup location"), "trip": S("string", "Cab: One way or Round trip"),
    "passengers": S("integer", "Cab: number of passengers"),
    "city": S("string", "Hotel city"), "landmark": S("string", "Hotel: the exact landmark (not an area or highway)"),
    "check_in": S("string", "Hotel check-in, YYYY-MM-DD"), "check_out": S("string", "Hotel check-out, YYYY-MM-DD (defaults to the visit end)"),
}
MODES_ARG = S("array", "One or more modes for this leg", items=S("object", props=MODE_PROPS))


class Drafts(Base):
    # ── session draft ──
    def _st(self, ctx: Ctx) -> dict:
        return self.session(ctx.phone)

    def _draft(self, ctx: Ctx, st: dict, create: bool = False) -> dict:
        d = st.get("draft")
        if not d:
            if not create:
                raise Err("There is no request in progress. Start one first (draft_start).")
            d = {"traveller_id": ctx.me["id"], "raised_by": ctx.me["id"], "visit": {}, "legs": [], "extras": {}, "co": [], "for_visit_id": None}
            st["draft"] = d
        return d

    # ── people ──
    @tool("find_person", "Find an employee by name, employee code, email or mobile. Returns up to 6 candidates; if there is "
          "more than one, ask which. Never guess.", {"query": S("string", "Name, employee code, email or mobile")}, ["query"])
    def find_person(self, ctx: Ctx, query: str):
        hits = self.hr.search(query)
        return {"people": [self.pub(p) for p in hits], "count": len(hits)}

    # ── profile ──
    def _profile(self, emp_id: str) -> dict:
        r = self.db.one("SELECT * FROM td_profiles WHERE emp_id=:i", i=emp_id) or {}
        return {k: r.get(k) for k in PROFILE_FIELDS if r.get(k)}

    @tool("profile_get", "The person's saved travel profile (name as per ID, home city, flight seat and meal, train berth, bus seat).")
    def profile_get(self, ctx: Ctx):
        return {"profile": self._profile(ctx.me["id"]), "from_hr": {"name": ctx.me["name"], "designation": ctx.me["designation"],
                                                                      "department": ctx.me["department"], "grade": ctx.me["grade"]}}

    @tool("profile_save", "Save the person's repeat travel choices to their profile. Only what they ask to save.",
          {k: S("string") for k in PROFILE_FIELDS})
    def profile_save(self, ctx: Ctx, **f):
        f = {k: str(v).strip() for k, v in f.items() if k in PROFILE_FIELDS and str(v or "").strip()}
        if f.get("train_berth") and f["train_berth"] not in R.BERTHS:
            raise Err("Berth must be one of: " + ", ".join(R.BERTHS))
        if f.get("bus_seat") and f["bus_seat"] not in R.BUS_SEATS:
            raise Err("Bus seat must be one of: " + ", ".join(R.BUS_SEATS))
        cur = {**self._profile(ctx.me["id"]), **f}
        self.db.x("INSERT INTO td_profiles (emp_id, name_as_id, home_city, flight_seat, flight_meal, train_berth, bus_seat, updated_at) "
                  "VALUES (:i, :a, :b, :c, :d, :e, :f, :t) ON CONFLICT(emp_id) DO UPDATE SET name_as_id=:a, home_city=:b, "
                  "flight_seat=:c, flight_meal=:d, train_berth=:e, bus_seat=:f, updated_at=:t",
                  i=ctx.me["id"], a=cur.get("name_as_id"), b=cur.get("home_city"), c=cur.get("flight_seat"), d=cur.get("flight_meal"),
                  e=cur.get("train_berth"), f=cur.get("bus_seat"), t=D.now())
        return {"saved": cur}

    # ── the draft ──
    @tool("draft_start", "Begin a new travel request. For yourself by default; pass for_person_id to raise for someone else. "
          "Pass visit_id to add travel to a visit that already exists (an approved or pending visit, open until its end date + 1 day).",
          {"for_person_id": S("string", "Employee id from find_person, when raising for someone else"),
           "visit_id": S("string", "An existing visit code like V-1004, to add travel to it")})
    def draft_start(self, ctx: Ctx, for_person_id: str = "", visit_id: str = ""):
        st = self._st(ctx)
        trav = self.emp(for_person_id) if for_person_id else ctx.me
        if trav["left"]:
            raise Err("That person has left the company")
        miss = self.hr.complete(trav)
        if miss:
            raise Err(f"HR data for {trav['name']} is incomplete (missing {', '.join(miss)}). It has to be completed in HR before a request can be submitted.")
        d = {"traveller_id": trav["id"], "raised_by": ctx.me["id"], "visit": {}, "legs": [], "extras": {}, "co": [], "for_visit_id": None}
        old = st.get("draft")
        replaced = None
        if old and (old.get("visit") or old.get("legs")):
            ov = old.get("visit") or {}
            replaced = ", ".join(x for x in (ov.get("location"), R.fmt_range(ov.get("from_date"), ov.get("to_date")) if ov.get("from_date") else "") if x) or "an unfinished request"
        self.start_trip_history(ctx.phone, st, keep_last_user=True)       # a new trip: the earlier chat no longer counts
        if visit_id:
            n = R.unode(visit_id, "V")
            v = self.db.one("SELECT * FROM td_visits WHERE id=:i", i=n) if n is not None else None
            if not v or v["traveller_id"] != trav["id"] or (ctx.me["id"] not in (v["traveller_id"], v["raised_by_id"]) and "desk" not in ctx.roles):
                raise Err("I can't find that visit for this person")
            if v["status"] not in ("pending", "approved"):
                raise Err(f"That visit is {v['status']}, so travel can't be added")
            if R.d(v["to_date"]) and R.today() > R.d(v["to_date"]) + R.timedelta(days=1):
                raise Err("That visit is over (legs can be added until the visit end date + 1 day)")
            d["for_visit_id"] = v["id"]
            d["visit"] = {k: v[k] for k in ("visit_type", "client", "location", "from_date", "to_date", "purpose")}
            d["visit"]["travel_desk"] = True
        st["draft"] = d
        self.save_session(ctx.phone, st)
        return {"started": True, "traveller": self.pub(trav), "on_behalf": trav["id"] != ctx.me["id"],
                "adding_to_visit": visit_id or None, **({"earlier_unfinished_request_dropped": replaced} if replaced else {}), **self._review(ctx, d)}

    @tool("draft_set_visit", "Set or change the visit details of the request in progress (only what the person said).",
          {"visit_type": S("string", "One of the PRD visit types", enum=R.VISIT_TYPES), "client": S("string", "Client name (needed for client visits)"),
           "location": S("string"), "from_date": S("string", "YYYY-MM-DD"), "to_date": S("string", "YYYY-MM-DD"),
           "purpose": S("string", "Purpose of the visit"), "travel_desk": S("boolean", "Does the traveller need travel desk support?")})
    def draft_set_visit(self, ctx: Ctx, **f):
        st = self._st(ctx)
        d = self._draft(ctx, st, create=True)
        if d.get("for_visit_id"):
            raise Err("This request adds travel to an existing visit; the visit details can't be changed here")
        for k in ("visit_type", "client", "location", "from_date", "to_date", "purpose", "travel_desk"):
            if k in f and f[k] not in (None, ""):
                v = f[k]
                if k in ("from_date", "to_date"):
                    v = R.iso(v) or str(v)
                d["visit"][k] = v
                if k in d.get("inferred", []):
                    d["inferred"].remove(k)
        self.save_session(ctx.phone, st)
        return self._review(ctx, d)

    def _prefill(self, trav_id: str, m: dict) -> dict:
        """Saved choices fill the fields the person left out; what they typed wins."""
        prof = self._profile(trav_id)
        pre = []
        for key, src in (("seat", "flight_seat" if m["mode"] == "flight" else "bus_seat"), ("meal", "flight_meal"), ("berth", "train_berth")):
            ok = (key == "seat" and m["mode"] in ("flight", "bus")) or (key == "meal" and m["mode"] == "flight") or (key == "berth" and m["mode"] == "train")
            if ok and not m.get(key) and prof.get(src):
                m[key] = prof[src]
                pre.append(key)
        if pre:
            m["prefilled"] = pre
        return m

    def _legs_in(self, ctx: Ctx, d: dict, legs: list, trav_id: str, defaults: dict | None = None) -> list:
        out = []
        for leg in legs:
            lt = str(leg.get("leg_type") or "").lower()
            if lt not in R.LEG_TYPES:
                raise Err("A leg is Onward, Return or Transit")
            modes = []
            for m in leg.get("modes") or []:
                cm = R.clean_mode(m)
                if cm["mode"] not in R.MODES:
                    raise Err(f"A mode is one of: {', '.join(R.MODES)}")
                if cm["mode"] == "hotel" and not cm.get("check_out") and d["visit"].get("to_date"):
                    cm["check_out"] = R.iso(d["visit"]["to_date"])          # check-out defaults to the visit end
                modes.append(self._prefill(trav_id, cm))
            if not modes:
                raise Err("Pick at least one mode for the leg (flight, train, bus, cab, hotel)")
            out.append({"leg_type": lt, "modes": modes})
        return out

    @tool("draft_add_leg", "Add a leg (onward, return or transit) with one or more modes to the request in progress. A return "
          "defaults to the reverse route and the visit end date: fill those in yourself from the onward leg.",
          {"leg_type": S("string", "onward, return or transit", enum=list(R.LEG_TYPES)), "modes": MODES_ARG}, ["leg_type", "modes"])
    def draft_add_leg(self, ctx: Ctx, leg_type: str, modes: list):
        st = self._st(ctx)
        d = self._draft(ctx, st)
        legs = self._legs_in(ctx, d, [{"leg_type": leg_type, "modes": modes}], d["traveller_id"])
        d["legs"] += legs
        d["visit"].setdefault("travel_desk", True)
        self.save_session(ctx.phone, st)
        return self._review(ctx, d)

    @tool("draft_change_leg", "Change a leg of the request in progress. leg_no is its number in the review (1, 2, ...).",
          {"leg_no": S("integer"), "modes": MODES_ARG}, ["leg_no", "modes"])
    def draft_change_leg(self, ctx: Ctx, leg_no: int, modes: list):
        st = self._st(ctx)
        d = self._draft(ctx, st)
        i = int(leg_no) - 1
        if not 0 <= i < len(d["legs"]):
            raise Err("There is no such leg in the request")
        d["legs"][i] = self._legs_in(ctx, d, [{"leg_type": d["legs"][i]["leg_type"], "modes": modes}], d["traveller_id"])[0]
        self.save_session(ctx.phone, st)
        return self._review(ctx, d)

    @tool("draft_remove_leg", "Remove a leg from the request in progress.", {"leg_no": S("integer")}, ["leg_no"])
    def draft_remove_leg(self, ctx: Ctx, leg_no: int):
        st = self._st(ctx)
        d = self._draft(ctx, st)
        i = int(leg_no) - 1
        if not 0 <= i < len(d["legs"]):
            raise Err("There is no such leg in the request")
        d["legs"].pop(i)
        self.save_session(ctx.phone, st)
        return self._review(ctx, d)

    @tool("draft_add_traveller", "Add another traveller to the request. They need their own visit covering the dates (checked at "
          "review). copy_legs fills the same legs for them in one go.",
          {"person_id": S("string", "Employee id from find_person"), "copy_legs": S("boolean", "Give them the same legs as the first traveller")},
          ["person_id"])
    def draft_add_traveller(self, ctx: Ctx, person_id: str, copy_legs: bool = True):
        st = self._st(ctx)
        d = self._draft(ctx, st)
        p = self.emp(person_id)
        if p["left"]:
            raise Err("That person has left the company")
        if p["id"] == d["traveller_id"] or any(c["id"] == p["id"] for c in d["co"]):
            raise Err(f"{p['name']} is already on this request")
        miss = self.hr.complete(p)
        if miss:
            raise Err(f"HR data for {p['name']} is incomplete (missing {', '.join(miss)}), so they can't be added yet")
        legs = []
        if copy_legs:
            import copy
            legs = copy.deepcopy(d["legs"])
            for l in legs:
                for m in l["modes"]:
                    m.pop("prefilled", None)
                    self._prefill(p["id"], m)
        d["co"].append({"id": p["id"], "legs": legs})
        self.save_session(ctx.phone, st)
        return self._review(ctx, d)

    @tool("draft_set_traveller_legs", "Give a co-traveller their OWN legs (different from the first traveller's): replaces the legs "
          "they were given by 'copy legs'.", {"person_id": S("string"), "legs": S("array", items=S("object", props={
              "leg_type": S("string", enum=list(R.LEG_TYPES)), "modes": MODES_ARG}))}, ["person_id", "legs"])
    def draft_set_traveller_legs(self, ctx: Ctx, person_id: str, legs: list):
        st = self._st(ctx)
        d = self._draft(ctx, st)
        c = next((c for c in d["co"] if c["id"] == str(person_id)), None)
        if not c:
            raise Err("That person isn't on this request: add them first")
        c["legs"] = self._legs_in(ctx, d, legs, c["id"])
        self.save_session(ctx.phone, st)
        return self._review(ctx, d)

    @tool("draft_remove_traveller", "Take a co-traveller off the request in progress.", {"person_id": S("string")}, ["person_id"])
    def draft_remove_traveller(self, ctx: Ctx, person_id: str):
        st = self._st(ctx)
        d = self._draft(ctx, st)
        d["co"] = [c for c in d["co"] if c["id"] != str(person_id)]
        self.save_session(ctx.phone, st)
        return self._review(ctx, d)

    @tool("draft_extras", "Set the optional extras of the request: purpose of travel (defaults to the visit purpose), chances of "
          "cancellation in %, remarks (free text), and screenshots of a preferred option. Files the person sent in this chat are "
          "attached with attach_files=true.",
          {"purpose_of_travel": S("string"), "chances_cancel": S("integer", "0 to 100"), "remarks": S("string"),
           "attach_files": S("boolean", "Attach the files/screenshots the person just sent")})
    def draft_extras(self, ctx: Ctx, purpose_of_travel: str = "", chances_cancel=None, remarks: str = "", attach_files: bool = False):
        st = self._st(ctx)
        d = self._draft(ctx, st)
        e = d["extras"]
        if purpose_of_travel:
            e["purpose_of_travel"] = purpose_of_travel.strip()
        if chances_cancel not in (None, ""):
            try:
                n = int(chances_cancel)
            except (TypeError, ValueError):
                raise Err("Chances of cancellation is a percentage, 0 to 100")
            if not 0 <= n <= 100:
                raise Err("Chances of cancellation is a percentage, 0 to 100")
            e["chances_cancel"] = n
        if remarks:
            e["remarks"] = (e.get("remarks", "") + "\n" + remarks.strip()).strip() if e.get("remarks") else remarks.strip()
        if attach_files:
            e["files"] = list(dict.fromkeys((e.get("files") or []) + (st.get("files_in") or [])))
            st["files_in"] = []
        self.save_session(ctx.phone, st)
        return self._review(ctx, d)

    @tool("draft_discard", "Throw away the request in progress.")
    def draft_discard(self, ctx: Ctx):
        st = self._st(ctx)
        st.pop("draft", None)
        self.start_trip_history(ctx.phone, st, keep_last_user=False)
        self.save_session(ctx.phone, st)
        return {"discarded": True}

    # ── checking ──
    def _covering_visit(self, emp_id: str, d: dict, legs: list) -> dict | None:
        """A visit of that person (approved or pending) that covers the dates of this request."""
        dates = [x for l in legs for m in l["modes"] for x in [R.mode_date(m)] if x]
        a, b = R.d(d["visit"].get("from_date")), R.d(d["visit"].get("to_date"))
        for v in self.db.q("SELECT * FROM td_visits WHERE traveller_id=:i AND status IN ('pending','approved') ORDER BY id DESC", i=emp_id):
            lo, hi = R.window(v)
            if dates and all(lo <= x <= hi for x in dates):
                return v
            if not dates and a and b and R.d(v["from_date"]) <= b and R.d(v["to_date"]) >= a:
                return v
        return None

    def _check_legs(self, d: dict, legs: list, trav_id: str, name: str, exclude_ticket: int | None = None):
        errs, warns, missing = [], [], []
        onward = next((R.mode_date(m) for l in legs if l["leg_type"] == "onward" for m in l["modes"] if R.mode_date(m)), None)
        for lt in ("onward", "return"):
            if sum(1 for l in legs if l["leg_type"] == lt) > 1:
                errs.append(f"{name}: at most one {lt} leg (use a transit leg for a stop)")
        seen = set()
        for n, l in enumerate(legs, 1):
            for m in l["modes"]:
                missing += [f"{name}, leg {n}: {x}" for x in R.mode_missing(m, l["leg_type"])]
                e, w = R.mode_errors(m, l["leg_type"], d["visit"], onward_date=onward)
                errs += [f"{name}, leg {n} ({m['mode']}): {x}" for x in e]
                warns += [f"{name}, leg {n}: {x}" for x in w]
                key = (l["leg_type"], m["mode"], str(R.mode_date(m)))
                if key in seen or self._dup_in_db(trav_id, *key, exclude_ticket=exclude_ticket):
                    errs.append(f"{name}, leg {n} ({m['mode']}): {R.MSG_DUPLICATE}")
                seen.add(key)
        return errs, warns, missing

    def _dup_in_db(self, trav_id: str, leg_type: str, mode: str, dt: str, exclude_ticket: int | None = None) -> bool:
        rows = self.db.q("SELECT l.modes, l.leg_type, l.ticket_id FROM td_legs l JOIN td_tickets t ON t.id=l.ticket_id "
                         "WHERE t.traveller_id=:i AND l.leg_type=:lt AND l.status NOT IN ('withdrawn','rejected','cancelled') "
                         "AND t.status NOT IN ('withdrawn','rejected','closed')", i=trav_id, lt=leg_type)
        for r in rows:
            if exclude_ticket and r["ticket_id"] == exclude_ticket:
                continue
            for m in D.loads(r["modes"], []):
                if m.get("mode") == mode and str(R.mode_date(m)) == dt:
                    return True
        return False

    def _infer(self, d: dict) -> None:
        """The visit's place and dates default to the trip (PRD: nothing is typed twice); the person's own words always win."""
        if d.get("for_visit_id") or not d["legs"]:
            return
        v, inf = d["visit"], d.setdefault("inferred", [])
        dates, place = [], None
        for l in d["legs"]:
            for m in l["modes"]:
                dates += [x for x in (R.d(m.get(k)) for k in ("date", "check_in", "check_out")) if x]
                if l["leg_type"] == "onward" and not place:
                    place = m.get("to") or m.get("city") or m.get("location")

        def free(k):
            return not str(v.get(k) or "").strip() or k in inf

        for k, val in (("location", place), ("from_date", min(dates).isoformat() if dates else None), ("to_date", max(dates).isoformat() if dates else None)):
            if val and free(k):
                v[k] = val
                if k not in inf:
                    inf.append(k)

    def _review(self, ctx: Ctx, d: dict) -> dict:
        trav = self.emp(d["traveller_id"])
        self._infer(d)
        v = d["visit"]
        missing = R.visit_missing(v) if not d.get("for_visit_id") else []
        errors = R.visit_errors(v)
        warnings = []
        e, w, m = self._check_legs(d, d["legs"], trav["id"], trav["name"])
        errors += e
        warnings += w
        missing += m
        for c in d["co"]:
            p = self.emp(c["id"])
            e, w, m = self._check_legs(d, c["legs"], p["id"], p["name"])
            errors += e
            warnings += w
            missing += m
            if not self._covering_visit(p["id"], d, c["legs"]):
                errors.append(f"{p['name']}: {R.MSG_NOVISIT}")
        if d["legs"] and v.get("travel_desk") is False:
            errors.append("Travel desk support is set to No, but legs were added")
        if (d["legs"] or d["co"]) and v.get("travel_desk") is not False and d["extras"].get("chances_cancel") is None:
            missing.append("chances of cancellation in % (the PRD makes the traveller fill it: ask ONE question with [buttons: Low, about 10% | Medium, about 40% | High, about 70%], or take a number they say; then draft_extras chances_cancel)")
        lines = [f"Traveller: {trav['name']}" + (f" (raised by {self.emp(d['raised_by'])['name']})" if d["raised_by"] != trav["id"] else "")]
        if v:
            ass = [x for x in ("location", "dates") if ("from_date" if x == "dates" else x) in d.get("inferred", [])]
            lines.append(f"Visit: {self.visit_line(v)} | {R.fmt_range(v.get('from_date'), v.get('to_date'))} | Purpose: {v.get('purpose') or '?'}"
                         + (f" (assumed from the trip: {', '.join(ass)})" if ass else ""))
        for n, l in enumerate(d["legs"], 1):
            pre = sorted({k for m in l["modes"] for k in m.get("prefilled", [])})
            lines.append(f"Leg {n} - {R.leg_line(l)}" + (f" (from profile: {', '.join(pre)})" if pre else ""))
        for c in d["co"]:
            lines.append(f"Also travelling: {self.emp(c['id'])['name']} ({len(c['legs'])} leg(s))")
        ex = d["extras"]
        if (d["legs"] or d["co"]) and d["raised_by"] == trav["id"]:
            lines.append(f"Name on ID: {self._profile(trav['id']).get('name_as_id') or trav['name']}")
        if ex.get("remarks"):
            lines.append(f"Remarks: {ex['remarks']}")
        if ex.get("chances_cancel") is not None:
            lines.append(f"Chances of cancellation: {ex['chances_cancel']}%")
        if ex.get("files"):
            lines.append(f"Screenshots attached: {len(ex['files'])}")
        urgent = any(R.is_urgent(m) for l in d["legs"] for m in l["modes"])
        nxt = self._next(d, missing, errors)
        if nxt.get("show_summary"):
            nxt["card"] = self._card(d, trav, warnings)
        return {"summary": "\n".join(lines), "missing": missing, "errors": errors, "warnings": warnings,
                "urgent": urgent, "ready": not missing and not errors, "next": nxt}

    def _card(self, d: dict, trav: dict, warnings: list) -> str:
        """The final summary, composed here so it is always exact and short (the model never retypes it)."""
        v, ex = d["visit"], d["extras"]
        head = " - ".join(x for x in (v.get("location"), v.get("visit_type"), R.fmt_range(v.get("from_date"), v.get("to_date"))) if x)
        rows = [f"*{head}*"]
        who = [x for x in (("Client: *" + v["client"] + "*") if v.get("client") else "", ("Purpose: *" + v["purpose"] + "*") if v.get("purpose") else "") if x]
        if who:
            rows.append(" | ".join(who))
        if v.get("travel_desk") is False and not d["legs"]:
            rows.append("Visit only, no travel")
        for l in d["legs"]:
            pre = sorted({k for m in l["modes"] for k in m.get("prefilled", [])})
            rows.append(f"{l['leg_type'].capitalize()}: " + "; ".join("*" + R.line(m) + "*" for m in l["modes"]) + (f" (saved: {', '.join(pre)})" if pre else ""))
            rows += [f"Reason for urgency: *{m['urgency_reason']}*" for m in l["modes"] if m.get("urgency_reason")]
        for c in d["co"]:
            rows.append(f"Also travelling: {self.emp(c['id'])['name']}")
        if ex.get("remarks"):
            rows.append(f"Remarks: *{ex['remarks']}*")
        if ex.get("chances_cancel") is not None:
            rows.append(f"Chance of cancellation: *{ex['chances_cancel']}%*")
        if (d["legs"] or d["co"]) and d["raised_by"] == trav["id"]:
            rows.append(f"Name on ID: *{self._profile(trav['id']).get('name_as_id') or trav['name']}*")
        ass = [x for x in ("location", "dates") if ("from_date" if x == "dates" else x) in d.get("inferred", [])]
        if ass:
            rows.append(f"Visit {' and '.join(ass)} taken from the trip")
        rows += [str(w) for w in warnings[:2]]
        return "\n".join(rows)

    def _next(self, d: dict, missing: list, errors: list) -> dict:
        """The ONE message to send now, decided here and not by the model: everything still needed in a single question, or the
        summary. Fewest turns: items of the same kind go together; the cancellation chance rides on the final tap."""
        def ask(text, buttons=None):
            return {"ask": text, **({"buttons": buttons} if buttons else {})}
        parts, solo = [], None                      # parts for a batched ask; solo = a closed question that can carry buttons
        if not d.get("for_visit_id"):
            who = [x for x in ("visit type", "client", "purpose of visit") if x in missing]
            if len(who) == 3 or (len(who) == 2 and "visit type" in who):
                parts.append("*who you're visiting and why* (client and purpose)")
            elif who == ["visit type"]:
                parts.append("the *visit type*"); solo = ask("What *kind of visit* is it?", list(R.VISIT_TYPES))
            elif who == ["client"]:
                parts.append("the *client*")
            elif who == ["purpose of visit"]:
                parts.append("the *purpose* of the visit")
            elif who:
                parts.append("the *client and purpose*")
            if "location" in missing:
                parts.append("the visit *location*")
            if "from date" in missing or "to date" in missing:
                parts.append("the visit *dates*")
            if "whether travel desk support is needed" in missing:
                parts.append("*travel desk support* (yes or no)"); solo = ask("Do you need travel desk support?", ["Yes", "No"])
        if d["visit"].get("travel_desk") is not False and not d["legs"] and not d["co"]:
            parts.append("*route and day* (from, to, date; any mode is fine)")
        by_mode: dict = {}
        label = {"number of passengers": "passengers", "exact landmark": "exact landmark", "one way or round trip": "one way or round trip"}
        for it in missing:
            mt = re.match(r"^.*?, leg (\d+): (\w+): (.+)$", it)
            if mt:
                by_mode.setdefault((mt.group(1), mt.group(2)), []).append(label.get(mt.group(3), mt.group(3)))
        for (n, mode), fs in by_mode.items():
            parts.append(f"*{mode} {', '.join(fs)}*" + (" (return)" if len(d["legs"]) > 1 and n == str(len(d["legs"])) else ""))
        urgent = any(R.MSG_URGENT in e for e in errors)
        other = [e for e in errors if R.MSG_URGENT not in e]
        if urgent:
            parts.append("the *reason it is urgent* (the flight is within 2 days), or say train only")
        if other and not parts:
            return {"fix": other[0]}
        if not parts:
            if any("chances of cancellation" in x for x in missing):
                return {"show_summary": True, "buttons": ["Submit, low 10%", "Submit, medium 40%", "Submit, high 70%"],
                        "line": "Chance of cancellation? Tap to submit, or type any change."}
            return {"show_summary": True, "buttons": ["Yes, submit", "Change something"]}
        if len(parts) == 1 and solo:
            return solo
        if len(parts) == 1 and urgent and not other:
            return ask("This flight is within 2 days. What's the *reason it's urgent*? Or choose train only.", ["Train only"])
        return ask("Please send " + (", ".join(parts[:-1]) + " and " + parts[-1] if len(parts) > 1 else parts[0]) + "?")

    @tool("draft_review", "Show the request in progress: a summary, what is still missing, any rule it breaks (with the exact "
          "message to give the person), and heads-ups. Call it before asking for confirmation.")
    def draft_review(self, ctx: Ctx):
        st = self._st(ctx)
        return self._review(ctx, self._draft(ctx, st))

    # ── submit ──
    @tool("draft_submit", "Submit the request in progress. Only after the person has seen the summary and said yes. "
          "Returns the visit and ticket codes and who will approve.")
    def draft_submit(self, ctx: Ctx):
        st = self._st(ctx)
        d = self._draft(ctx, st)
        rv = self._review(ctx, d)
        if rv["missing"]:
            raise Err("Still missing: " + "; ".join(rv["missing"]))
        if rv["errors"]:
            raise Err("Can't submit yet: " + "; ".join(rv["errors"]))
        trav, raiser = self.emp(d["traveller_id"]), self.emp(d["raised_by"])
        if (d["legs"] or d["co"]) and raiser["id"] == trav["id"] and not self._profile(trav["id"]).get("name_as_id"):
            self.profile_save(ctx, name_as_id=trav["name"])
        v = d["visit"]
        ex = d["extras"]
        today_s = D.now()
        with self.db.tx():
            if d.get("for_visit_id"):
                visit = self.db.one("SELECT * FROM td_visits WHERE id=:i", i=d["for_visit_id"])
                new_visit = False
            else:
                approver, cover = self.approver_of(trav)
                vid = self.db.x(
                    "INSERT INTO td_visits (traveller_id, raised_by_id, visit_type, client, location, from_date, to_date, purpose, travel_desk, "
                    "status, approver_id, covered_for, created_at, updated_at) VALUES (:t,:r,:vt,:c,:l,:f,:e,:p,:td,'pending',:a,:cv,:n,:n)",
                    t=trav["id"], r=raiser["id"], vt=v["visit_type"], c=v.get("client"), l=v["location"], f=R.iso(v["from_date"]),
                    e=R.iso(v["to_date"]), p=v["purpose"], td=1 if v.get("travel_desk") else 0, a=approver["id"] if approver else None,
                    cv=cover, n=today_s)
                visit = self.db.one("SELECT * FROM td_visits WHERE id=:i", i=vid)
                new_visit = True
            group_id = self.db.x("INSERT INTO td_groups (raised_by_id, created_at) VALUES (:r,:n)", r=raiser["id"], n=today_s) if d["co"] else None
            tickets = []
            if d["legs"] or d["co"] or v.get("travel_desk"):
                tickets.append(self._make_ticket(visit, trav, d["legs"], ex, group_id, visit["status"], today_s))
            for c in d["co"]:
                p = self.emp(c["id"])
                cv = self._covering_visit(p["id"], d, c["legs"])
                tickets.append(self._make_ticket(cv, p, c["legs"], ex, group_id, cv["status"], today_s))
            self.event(raiser["id"], "raised", R.code("V", visit["id"]), tickets=[t["id"] for t in tickets], on_behalf=trav["id"] != raiser["id"])
        # who hears what
        vline, dates = self.visit_line(visit), self.dates_of(visit)
        primary = tickets[0] if tickets else None
        travel = self.travel_line(primary["id"]) if primary else "No travel added yet"
        if new_visit:
            self.open_approval(ctx, "visit", visit, ticket=primary, summary={"by": raiser["id"]},
                               typ=("Urgent flight (within 2 days)" if rv["urgent"] else ("New visit with travel" if v.get("travel_desk") else "New visit")),
                               note=self._urgent_note(primary))
        elif visit["status"] == "approved":
            for t in tickets:
                self._release_to_desk(ctx, t)
        for t in tickets:
            tr = self.emp(t["traveller_id"])
            if tr["id"] != raiser["id"]:
                self.notify(ctx, N.raised_for_you(tr, raiser, self.visit_line(self.db.one("SELECT * FROM td_visits WHERE id=:i", i=t["visit_id"])),
                                                  dates, self.travel_line(t["id"])))
        if trav["id"] != raiser["id"] and not any(t["traveller_id"] == trav["id"] for t in tickets):
            self.notify(ctx, N.raised_for_you(trav, raiser, vline, dates, travel))       # a visit alone, raised for them: still told
        if primary and rv["urgent"] and new_visit:
            self.to_desk(ctx, "Urgent flight awaiting visit approval", primary, f"{vline} | {travel}")
        st.pop("draft", None)
        self.start_trip_history(ctx.phone, st, keep_last_user=False)      # this trip is done; the next one starts a fresh conversation
        self.save_session(ctx.phone, st)
        approver = self.emp(visit["approver_id"]) if visit.get("approver_id") and not str(visit["approver_id"]).startswith("staff-") else None
        prof = self._profile(trav["id"])
        used = {}
        for l in d["legs"]:
            for m in l["modes"]:
                for key, pk in (("seat", "flight_seat" if m["mode"] == "flight" else "bus_seat"), ("meal", "flight_meal"), ("berth", "train_berth")):
                    if m.get(key) and key not in m.get("prefilled", []) and not prof.get(pk):
                        used[pk] = m[key]
        out = {"submitted": True, "request": R.code("V", visit["id"]),
               "waiting_for": (approver or {}).get("name") or "an approver (none could be found in the reporting chain; the desk has been told)",
               "visit_status": visit["status"]}
        if used and d["raised_by"] == trav["id"]:
            out["offer_to_save_as_defaults"] = used          # the PRD's "save these choices to my profile": ask once, after the submit
        if "desk" in ctx.roles:
            out["desk_tickets"] = [R.code("TD", t["id"]) for t in tickets]
        return out

    def _urgent_note(self, ticket: dict | None) -> str:
        if not ticket:
            return "None"
        for l in self.legs_of(ticket["id"]):
            for m in l["modes"]:
                if R.is_urgent(m):
                    return f"Reason for urgency: {m.get('urgency_reason', '-')}"
        return "None"

    def _make_ticket(self, visit: dict, trav: dict, legs: list, ex: dict, group_id, vstatus: str, now: str) -> dict:
        urgent = 1 if any(R.is_urgent(m) for l in legs for m in l["modes"]) else 0
        status = "with_desk" if (vstatus == "approved" and legs) else ("awaiting_visit_approval" if legs else "empty")
        tid = self.db.x(
            "INSERT INTO td_tickets (visit_id, group_id, traveller_id, status, urgent, purpose_of_travel, chances_cancel, remarks, files, created_at, updated_at) "
            "VALUES (:v,:g,:t,:s,:u,:p,:c,:r,:f,:n,:n)", v=visit["id"], g=group_id, t=trav["id"], s=status, u=urgent,
            p=ex.get("purpose_of_travel") or visit.get("purpose"), c=ex.get("chances_cancel"), r=ex.get("remarks"),
            f=D.dumps(ex.get("files") or []), n=now)
        for l in legs:
            self.db.x("INSERT INTO td_legs (ticket_id, leg_type, status, modes, snapshot, created_at, updated_at) VALUES (:t,:lt,:s,:m,:m,:n,:n)",
                      t=tid, lt=l["leg_type"], s="approved" if vstatus == "approved" else "pending_approval", m=D.dumps(l["modes"]), n=now)
        return self.db.one("SELECT * FROM td_tickets WHERE id=:i", i=tid)
