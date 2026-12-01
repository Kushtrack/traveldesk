"""The messages the bot sends to people who are not in the chat: one builder per approved template (td_*).

Each returns {to, to_id, kind, template: {name, params, buttons}, text, buttons}. The caller (the WhatsApp flow)
sends the TEMPLATE when the person's 24-hour window is closed and the TEXT (with tap buttons) when it is open.
Template variables are one line each (rules.one_line); the text carries the same facts as the template.
"""
from __future__ import annotations

from .rules import one_line


def _v(s, n: int = 220) -> str:
    return one_line(s)[:n]


def _to(emp: dict) -> dict:
    return {"to": "91" + emp["mobile"], "to_id": emp["id"], "name": emp["name"]}


def approval(approver: dict, traveller: dict, raiser: dict, visit_line: str, dates: str, travel: str, typ: str,
             note: str, approval_id: int, covering_for: str | None = None) -> dict:
    """td_approval: one template for a new visit, an urgent flight, a change, and a cover for an absent approver."""
    by = "Self" if raiser["id"] == traveller["id"] else raiser["name"]
    note = note or "None"
    if covering_for:
        note = f"Coming to you as {covering_for} is unavailable" + ("" if note == "None" else f". {note}")
    p = [approver["name"].split()[0], typ, traveller["name"], by, visit_line, travel, note]
    yes, no = f"ap:{approval_id}:y", f"ap:{approval_id}:n"
    text = (f"*Travel approval needed*\nHi {p[0]}, a travel request needs your approval.\nType: {typ}\n"
            f"Traveller: {traveller['name']}\nRaised by: {by}\nVisit: {visit_line} ({dates})\nTravel: {travel}\nNote: {note}")
    return {**_to(approver), "kind": "approval", "approval_id": approval_id,
            "template": {"name": "td_approval", "params": [_v(x) for x in p], "buttons": [yes, no]},
            "text": text, "buttons": [{"id": yes, "title": "Approve"}, {"id": no, "title": "Reject"}]}


def raised_for_you(traveller: dict, raiser: dict, visit_line: str, dates: str, travel: str) -> dict:
    p = [traveller["name"].split()[0], raiser["name"], visit_line, dates, travel]
    text = (f"*Travel request raised for you*\nHi {p[0]}, {raiser['name']} has raised a travel request that includes you.\n"
            f"Visit: {visit_line}\nDates: {dates}\nTravel: {travel}\nThis is for your information. If something is wrong, "
            "reply here and I will help you withdraw it.")
    return {**_to(traveller), "kind": "raised_for_you", "template": {"name": "td_raised_for_you", "params": [_v(x) for x in p], "buttons": []},
            "text": text, "buttons": []}


def visit_needed(person: dict, raiser: dict, visit_line: str, dates: str) -> dict:
    p = [person["name"].split()[0], raiser["name"], visit_line, dates]
    text = (f"*Visit needed*\nHi {p[0]}, {raiser['name']} wants to add you to a travel request for {visit_line} ({dates}), "
            "but you have no visit covering those dates.\nReply here with \"raise visit\" to create it. "
            "Once it exists, they can add you.")
    return {**_to(person), "kind": "visit_needed", "template": {"name": "td_visit_needed", "params": [_v(x) for x in p], "buttons": []},
            "text": text, "buttons": []}


def decision(person: dict, what: str, visit_line: str, dates: str, outcome: str, by: str, tail: str) -> dict:
    """td_decision: `what` = "visit and travel request" / "change to your travel request"; outcome approved/rejected."""
    p = [person["name"].split()[0], what, visit_line, dates, outcome, by, tail]
    text = (f"*Travel request update*\nHi {p[0]}, your {what} for {visit_line} ({dates}) was {outcome} by {by}.\n{tail}\n"
            "Reply here any time to check status or make changes.")
    return {**_to(person), "kind": "decision", "template": {"name": "td_decision", "params": [_v(x) for x in p], "buttons": []},
            "text": text, "buttons": []}


def update(person: dict, trip: str, message: str) -> dict:
    p = [person["name"].split()[0], trip, message]
    text = f"*Travel update*\nHi {p[0]}, an update on your travel request for {trip}:\n{message}\nReply here to check your trip status."
    return {**_to(person), "kind": "update", "template": {"name": "td_update", "params": [_v(x) for x in p], "buttons": []},
            "text": text, "buttons": []}


def ticket_doc(person: dict, trip: str, details: str, url: str, filename: str = "Ticket.pdf") -> dict:
    p = [person["name"].split()[0], trip, details]
    text = f"Hi {p[0]}, your ticket for {trip} is attached.\nDetails: {details}\nReply here to check your trip status."
    return {**_to(person), "kind": "ticket", "template": {"name": "td_ticket", "params": [_v(x) for x in p], "buttons": [], "doc_url": url,
                                                          "doc_name": filename},
            "text": text, "buttons": [], "doc_url": url, "doc_name": filename}


def desk_alert(member: dict, event: str, ticket_code: str, traveller: str, details: str, ticket_id: int) -> dict:
    p = [event, ticket_code, traveller, details]
    btn = f"dk:{ticket_id}"
    text = f"Travel desk alert: {event}\nTicket: {ticket_code}\nTraveller: {traveller}\nDetails: {details}"
    return {**_to(member), "kind": "desk_alert", "template": {"name": "td_desk_alert", "params": [_v(x, 300) for x in p], "buttons": [btn]},
            "text": text, "buttons": [{"id": btn, "title": "Open ticket"}]}


def digest(person: dict, day: str, summary: str, requests: str) -> dict:
    p = [day, summary, requests]
    text = f"Travel update for {day}\nSummary: {summary}\nRequests: {requests}\nThis is for your information. Reply here to see any request in detail."
    return {**_to(person), "kind": "digest", "template": {"name": "td_info_digest", "params": [_v(x, 400) for x in p], "buttons": []},
            "text": text, "buttons": []}
