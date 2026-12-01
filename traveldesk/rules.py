"""The Travel Desk PRD (v1.1, 17 Nov 2026) as plain functions: field rules, the exact messages, urgency, windows.
Nothing here touches a database or a phone, so every rule is tested alone."""
from __future__ import annotations

import re
from datetime import date, datetime, timedelta, timezone

IST = timezone(timedelta(hours=5, minutes=30))

VISIT_TYPES = ["Existing Client visit - HO", "Prospect Client Visit - HO", "Client visit - Site", "Plant visit",
               "Vendor visit", "Event", "HO-Jaipur", "FO Visit", "eLogix-Wallet", "Other"]
CLIENT_TYPES = {"Existing Client visit - HO", "Prospect Client Visit - HO", "Client visit - Site"}
LEG_TYPES = ("onward", "return", "transit")
MODES = ("flight", "train", "bus", "cab", "hotel")
BERTHS = ("Lower", "Upper", "Side lower", "Side upper")
BUS_SEATS = ("Lower single", "Upper single", "Lower side", "Upper side")
URGENT_DAYS = 2

MSG_WINDOW = "Outside the visit window. Extend the visit first"
MSG_RETURN = "Return cannot be before onward"
MSG_SAME = "Select different places"
MSG_URGENT = "Required: this flight is within 2 days"
MSG_LANDMARK = "Give the exact landmark"
MSG_CHECKOUT = "Check-out must be after check-in"
MSG_NOVISIT = "This user has no visit request. Kindly raise that first to submit"
MSG_DUPLICATE = "Edit the existing leg"

_ROAD = re.compile(r"\b(highway|expressway|bypass|ring road|nh[- ]?\d+|sh[- ]?\d+|state road)\b", re.I)


def today() -> date:
    return datetime.now(IST).date()


def d(s) -> date | None:
    if isinstance(s, date):
        return s
    try:
        return date.fromisoformat(str(s)[:10])
    except (TypeError, ValueError):
        return None


def iso(x) -> str | None:
    x = d(x)
    return x.isoformat() if x else None


def fmt(s) -> str:
    x = d(s)
    return f"{x.day} {x.strftime('%b')}" if x else str(s or "")


def fmt_range(a, b) -> str:
    if d(a) and d(b) and d(a) == d(b):
        return fmt(a)
    return f"{fmt(a)} to {fmt(b)}"


def window(visit: dict) -> tuple[date | None, date | None]:
    a, b = d(visit.get("from_date") or visit.get("from")), d(visit.get("to_date") or visit.get("to"))
    return (a - timedelta(days=1) if a else None, b + timedelta(days=1) if b else None)


def visit_missing(v: dict) -> list[str]:
    """What the visit form still needs (client is mandatory for client visits)."""
    out = []
    if not v.get("visit_type"):
        out.append("visit type")
    elif v["visit_type"] in CLIENT_TYPES and not str(v.get("client") or "").strip():
        out.append("client")
    for k, label in (("location", "location"), ("from_date", "from date"), ("to_date", "to date"), ("purpose", "purpose of visit")):
        if not str(v.get(k) or "").strip():
            out.append(label)
    if v.get("travel_desk") is None:
        out.append("whether travel desk support is needed")
    return out


def visit_errors(v: dict) -> list[str]:
    errs = []
    if v.get("visit_type") and v["visit_type"] not in VISIT_TYPES:
        errs.append("Visit type must be one of: " + ", ".join(VISIT_TYPES))
    a, b = d(v.get("from_date")), d(v.get("to_date"))
    if v.get("from_date") and not a:
        errs.append("The from date isn't a date I can read")
    if v.get("to_date") and not b:
        errs.append("The to date isn't a date I can read")
    if a and b and b < a:
        errs.append("The to date cannot be before the from date")
    return errs


def days_between(a, b) -> int | None:
    a, b = d(a), d(b)
    return (a - b).days if a and b else None


def is_urgent(mode: dict, on: date | None = None) -> bool:
    """A flight within 2 days of today."""
    if mode.get("mode") != "flight":
        return False
    dd = d(mode.get("date"))
    return bool(dd and (dd - (on or today())).days <= URGENT_DAYS)


def mode_date(m: dict) -> date | None:
    k = {"hotel": "check_in", "cab": "date"}.get(m.get("mode"), "date")
    return d(m.get(k))


def clean_mode(m: dict) -> dict:
    """Keep only the fields the PRD gives each mode; trim text; dates to ISO."""
    mode = str(m.get("mode") or "").strip().lower()
    keep = {"flight": ["from", "to", "date", "time", "seat", "meal", "urgency_reason"],
            "train": ["from", "to", "date", "time", "berth"],
            "bus": ["from", "to", "date", "time", "seat"],
            "cab": ["location", "trip", "date", "time", "passengers"],
            "hotel": ["city", "landmark", "check_in", "check_out"]}.get(mode, [])
    out = {"mode": mode}
    for k in keep:
        v = m.get(k)
        if v in (None, ""):
            continue
        if k in ("date", "check_in", "check_out"):
            v = iso(v) or str(v)
        elif k == "passengers":
            try:
                v = int(v)
            except (TypeError, ValueError):
                pass
        elif k == "trip":
            v = "Round trip" if "round" in str(v).lower() else "One way"
        else:
            v = str(v).strip()
        out[k] = v
    return out


def mode_missing(m: dict, leg_type: str = "onward") -> list[str]:
    mode = m.get("mode")
    need = {"flight": ["from", "to", "date"], "train": ["from", "to", "date"], "bus": ["from", "to", "date"],
            "cab": ["location", "trip", "date", "time", "passengers"], "hotel": ["city", "landmark", "check_in"]}.get(mode)
    if need is None:
        return [f"a mode (one of {', '.join(MODES)})"]
    label = {"from": "from", "to": "to", "date": "date", "location": "location", "trip": "one way or round trip",
             "passengers": "number of passengers", "time": "pickup time", "city": "city", "landmark": "exact landmark", "check_in": "check-in"}
    return [f"{mode}: {label[k]}" for k in need if m.get(k) in (None, "")]


def mode_errors(m: dict, leg_type: str, visit: dict, on: date | None = None, onward_date: date | None = None) -> tuple[list[str], list[str]]:
    """(errors that block, heads-ups) for one mode of one leg, against the visit it belongs to."""
    on = on or today()
    errs, warns = [], []
    mode = m.get("mode")
    dd = mode_date(m)
    lo, hi = window(visit)
    if mode in ("flight", "train", "bus") and str(m.get("from") or "").strip().lower() == str(m.get("to") or "").strip().lower() \
            and m.get("from"):
        errs.append(MSG_SAME)
    if dd:
        if dd < on:
            errs.append(f"{fmt(dd)} has already passed")
        if lo and hi and not (lo <= dd <= hi):
            errs.append(MSG_WINDOW)
        elif lo and hi and dd in (lo, hi):
            warns.append(f"{fmt(dd)} is the day {'before' if dd == lo else 'after'} the visit")
        if leg_type == "return" and onward_date and dd < onward_date:
            errs.append(MSG_RETURN)
    if is_urgent(m, on) and not str(m.get("urgency_reason") or "").strip():
        errs.append(MSG_URGENT)
    if mode == "hotel":
        lm = str(m.get("landmark") or "")
        if not lm.strip() or _ROAD.search(lm):
            errs.append(MSG_LANDMARK)
        ci, co = d(m.get("check_in")), d(m.get("check_out"))
        if ci and co and co <= ci:
            errs.append(MSG_CHECKOUT)
        if co and hi and co > hi:
            errs.append(MSG_WINDOW)
    if mode == "train" and m.get("berth") and m["berth"] not in BERTHS:
        errs.append("Berth must be one of: " + ", ".join(BERTHS))
    if mode == "bus" and m.get("seat") and m["seat"] not in BUS_SEATS:
        errs.append("Seat must be one of: " + ", ".join(BUS_SEATS))
    return errs, warns


def line(m: dict) -> str:
    """One mode in one short line: "Flight DEL to JAI on 20 Nov, 07:00"."""
    mode = m.get("mode")
    if mode in ("flight", "train", "bus"):
        s = f"{mode.capitalize()} {m.get('from', '?')} to {m.get('to', '?')} on {fmt(m.get('date'))}"
        return s + (f", {m['time']}" if m.get("time") else ", any time")          # the PRD's "preferred time": never silently skipped
    if mode == "cab":
        s = f"Cab {m.get('location', '?')} ({m.get('trip', 'One way')}) on {fmt(m.get('date'))}"
        if m.get("time"):
            s += f", {m['time']}"
        return s + (f", {m['passengers']} passenger(s)" if m.get("passengers") else "")
    if mode == "hotel":
        return f"Hotel {m.get('city', '?')} near {m.get('landmark', '?')}, {fmt(m.get('check_in'))} to {fmt(m.get('check_out'))}"
    return str(mode or "")


def leg_line(leg: dict) -> str:
    return f"{leg['leg_type'].capitalize()}: " + "; ".join(line(m) for m in leg["modes"])


def one_line(s) -> str:
    """WhatsApp refuses new lines and long gaps inside a template variable."""
    return re.sub(r"\s*[\r\n\t]+\s*|\s{4,}", " | ", str(s or "")).strip() or "-"


def code(prefix: str, n) -> str:
    return f"{prefix}-{1000 + int(n)}"


def unode(c: str, prefix: str) -> int | None:
    m = re.fullmatch(rf"\s*{prefix}[- ]?(\d+)\s*", str(c or ""), re.I)
    return int(m.group(1)) - 1000 if m and int(m.group(1)) >= 1000 else None
