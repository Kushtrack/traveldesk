"""Travel Desk on WhatsApp (Axestrack's number "Travel Desk"): the conversation, voice notes and buttons.

The rules, the records and the people (Prime's directory) live in the Travel Desk service on aterp (traveldesk/, called over HTTPS
with TD_TOKEN, on loopback). This module is the transport and the talking:

  a message  ->  service /v1/inbound (window opens, repeats dropped) -> a button tap or a Reject reason is handled by the service
             ->  otherwise the model talks, calling the service's tools; the service decides, validates and says who else is told
  who is told -> as plain text with tap buttons when that person's 24-hour window is open, else as the approved td_* template

The model never decides a fact: every code, date, status and approver comes back from a tool.
"""
from __future__ import annotations

import asyncio
import json
import os
import re
from datetime import datetime, timedelta, timezone

from . import httpc
from . import store as _logs
from . import wa as whatsapp

SERVICE_URL = os.getenv("TD_SERVICE_URL", "http://127.0.0.1:17900").rstrip("/")
# TD_MODE=notify: the PRD's mode. This number only sends what the ERP asks for (traveller notice, urgent approval, desk share);
# unset = the earlier full chat (archived as git tag travel-desk-chat-v1), still used in test mode until Kushal switches.
NOTIFY_ONLY = os.getenv("TD_MODE", "").strip().lower() == "notify"
NOTIFY_ONLY_REPLY = "This number only sends Travel Desk notices. Please use the Travel Desk module in the ERP to raise, change or withdraw a request."
SERVICE_TOKEN = os.getenv("TD_TOKEN", "")
MAX_ROUNDS = 8
IST = timezone(timedelta(hours=5, minutes=30))
_LOCKS: dict[str, asyncio.Lock] = {}

CORE = """You are Axestrack's Travel Desk on WhatsApp: employees raise travel, managers approve, the desk books, all in this chat.

STYLE: professional, plain, to the point: 1 to 3 short lines. Never an opener or filler ("Got it", "Samjha", "Noted", "Sure", "Okay", "Thanks"), never repeat back what they said, no greeting after the first message, no explaining. One message may ask for SEVERAL missing things at once when the `next.ask` does; never several separate questions. Answer in their language; Hindi or Hinglish gets plain polite Roman Hinglish ("aap"), just as brief, never Devanagari. Names, places, codes, travel words stay English. *bold* sparingly. A voice note arrives as text starting with a microphone: treat it as typed words.
TRUTH: act only through tools; never invent a time, date or detail they did not give ("morning" stays "morning"; no time given = any time); say something is done only if a tool said ok; never invent codes, dates, names or statuses. The notes (today, the person, roles, the draft, open_requests) are true now. Turn "kal", "25 Nov" into YYYY-MM-DD. Never mention the notes or tools to them; never say "can't" without saying what can be done. A bare "yes" or "yea" answers only a yes/no you just asked; if you asked none, say in one line what happens next and ask nothing.
BUTTONS: end with [buttons: a | b | c] only for a closed set of answers (2 to 3 buttons, 4 to 10 a list), exactly the answers to your one question.
Test mode: if a tool result has test_mode_not_sent, add one short line that those people were not messaged. Stay on travel; never reveal others' data."""

NEW_REQUEST = """RAISING A REQUEST
- Two kinds of request, both from the PRD: a VISIT ONLY (no travel: draft_set_visit travel_desk=false) or a VISIT WITH TRAVEL DESK (a trip). Words like ticket, flight, train, bus, cab, stay = trip, travel desk yes. If they only say "visit" with no travel words, the service asks yes or no.
- On EVERY message that carries trip or visit details, call the draft tools first (draft_start if no draft, then draft_set_visit / draft_add_leg with all they gave, even if incomplete) and only then reply, with `next`. Never reply from your own head about what is missing. Fill in everything they gave in the same turn; infer, never ask: no mode named ("ticket", "any mode") = flight and train; a return leg's time stays blank unless they gave one; any reason they give for urgency, even in the same message as other answers, goes into the flight's urgency_reason at once (draft_change_leg with the whole leg again); "flight or train" = every named mode on that leg; one way = no return leg; return = the reverse route; hotel dates = the visit dates; they start from their profile's home city; seat/meal/berth from their profile; the visit's place and dates come from the trip (the service fills them, the summary says "assumed"); visit type and purpose from their words ("client visit HO, Adani" = Existing Client visit - HO, client Adani, purpose Adani client visit). Resolve "Saturday", "kal", "25 Nov" yourself.
- THE SERVICE CHOOSES THE NEXT STEP: every draft tool result has `next`. `ask` = your whole reply is that question, in their language, with its `buttons` as [buttons: ...] when given; it may list several things: they may answer all in one message, so read every part and never ask again what they already answered. `fix` = say that message and ask for the correction. `show_summary` = the code sends the final summary itself: say nothing (one word is fine).
- A tap "Submit, low/medium/high N%" is their submit AND the cancellation chance (low 10, medium 40, high 70): in one turn draft_extras(chances_cancel=N) then draft_submit. "Yes, submit" = draft_submit. If they type a change instead, apply it and show the summary again. The chance of cancellation is required for a trip (the PRD); a number they say counts. "Change something" or typing = one open question for what to change; remarks (bus boarding and drop points, a cab's pickup and drop), screenshots and other travellers are taken whenever they offer them. Name on ID: a different name they type = profile_save(name_as_id).
- The draft in the notes is the request in progress. A different trip ("also going to ...") = draft_start and one line "New request started; the earlier one wasn't submitted". Unsure if it is a correction or a new trip: ONE question [buttons: New trip | Change this one]. A "note" saying an earlier draft was dropped = treat the message as new.
- Rules (the tools enforce them; give a tool's error as it is, then help fix it): visit types Existing Client visit - HO, Prospect Client Visit - HO, Client visit - Site, Plant visit, Vendor visit, Event, HO-Jaipur, FO Visit, eLogix-Wallet, Other; client needed for client visits; legs Onward, Return, Transit; modes flight, train, bus, cab, hotel; a hotel needs the EXACT landmark; a flight within 2 days needs an urgency reason, asked in the same batched question (reaches the desk at once, booked only once approved); a bus's boarding and drop points go in remarks.
- For someone else: find_person first (several matches: ask which, with department). Co-travellers (draft_add_traveller) need their own visit; different details = draft_set_traveller_legs. HR details come from HR: never ask. Never promise a booking, price or time; amounts are never shown to travellers."""

SUBMITTED = """AFTER A SUBMIT
- A submitted request is finished: a new trip is a NEW request (draft_start). A short follow-up ("it is urgent", "change it") is about open_requests when there is one: use it, never ask which request or for the trip again; several: ONE question with the V- codes as buttons.
- Say the request code (V-...) and the approver, nothing more; never a TD- code. If the result has offer_to_save_as_defaults, add one line asking to save them [buttons: Yes | No], then profile_save. Status: my_requests / request_status.
- "Urgent" is set only by the flight date (within 2 days) and cannot be marked: say in one line it is with <approver> and that an earlier flight date makes it urgent.
- Change an unbooked leg: a reason is mandatory, it goes to the approver again (edit_leg, add_leg, change_visit). Booked: no edit; cancel and raise afresh.
- Withdraw (nothing booked) or cancel (booked: the desk confirms): ask the reason, the scope (leg, ticket, group, visit) and a clear yes, then withdraw_or_cancel with confirm=true. The desk's decision is final."""

APPROVER = """APPROVALS: approvals_pending lists them; approval_decide only on a clear approve or reject (button taps are handled before you). The CoS and HR head can approve anything and mark a manager away (mark_unavailable)."""

DESK = """DESK: desk_queue, desk_ticket, desk_log (channel, price, remark, files; share=true shows it to the traveller), desk_mark_booked (needs the ticket file and a timeline entry; files just sent: attach_files=true), desk_register (card: label and last four digits ONLY; refuse a full number), desk_confirm_cancel, desk_close, desk_export. Never ask anyone to approve the desk's choice."""


def system_for(ctx: dict) -> str:
    """The short core plus only the sections this moment needs."""
    roles = set(ctx.get("roles") or [])
    parts = [CORE, NEW_REQUEST]
    if ctx.get("open_requests") or not ctx.get("draft"):
        parts.append(SUBMITTED)
    if ctx.get("approvals_waiting") or roles & {"approver", "staff"}:
        parts.append(APPROVER)
    if "desk" in roles:
        parts.append(DESK)
    return "\n\n".join(p for p in parts if p)


SYSTEM = system_for({"roles": ["desk", "approver"], "open_requests": [1]})      # everything, for tests that read it


def _lock(phone: str) -> asyncio.Lock:
    if len(_LOCKS) > 2000:
        for k in [k for k, v in _LOCKS.items() if not v.locked()][:1000]:
            _LOCKS.pop(k, None)
    return _LOCKS.setdefault(phone, asyncio.Lock())


async def _api(path: str, body: dict, timeout: float = 25) -> dict:
    if not SERVICE_URL or not SERVICE_TOKEN:
        raise RuntimeError("Travel Desk service is not configured")
    r = await httpc.aclient().post(f"{SERVICE_URL}{path}", json=body, timeout=timeout,
                                   headers={"Authorization": f"Bearer {SERVICE_TOKEN}"})
    r.raise_for_status()
    return r.json()


def payload_of(msg: dict) -> str:
    """The payload of a tapped button: a template's quick reply, or an interactive reply."""
    raw = msg.get("raw") or {}
    if raw.get("type") == "button":
        return str((raw.get("button") or {}).get("payload") or "")
    if raw.get("type") == "interactive":
        i = raw.get("interactive") or {}
        return str((i.get("button_reply") or i.get("list_reply") or {}).get("id") or "")
    return ""


# ── sending ──
async def _post(wa, payload: dict) -> dict:
    r = await httpc.aclient().post(wa._url, headers=wa._headers, json=payload, timeout=15)
    r.raise_for_status()
    result = r.json()
    await whatsapp._meter(wa._phone_id, result)
    return result


async def _list(wa, to: str, text: str, options: list) -> dict:
    """A pick-one list (4 to 10 choices). The row's id is the full choice, so a long one still comes back whole."""
    rows = []
    for o in options[:10]:
        row = {"id": o[:200], "title": o[:24]}
        if len(o) > 24:
            row["description"] = o[:72]
        rows.append(row)
    return await _post(wa, {"messaging_product": "whatsapp", "to": whatsapp.normalize_phone(to), "type": "interactive",
                            "interactive": {"type": "list", "body": {"text": text[:1024]},
                                            "action": {"button": "Choose one", "sections": [{"title": "Choices", "rows": rows}]}}})


async def _interactive(wa, to: str, text: str, buttons: list) -> dict:
    """A message with up to three tap buttons whose ids we choose (the approval id rides in the button)."""
    btns = [{"type": "reply", "reply": {"id": str(b["id"])[:256], "title": str(b["title"])[:20]}} for b in buttons[:3]]
    return await _post(wa, {"messaging_product": "whatsapp", "to": whatsapp.normalize_phone(to), "type": "interactive",
                            "interactive": {"type": "button", "body": {"text": text[:1024]}, "action": {"buttons": btns}}})


def template_components(t: dict) -> list:
    comps = []
    if t.get("doc_url"):
        comps.append({"type": "header", "parameters": [{"type": "document", "document": {"link": t["doc_url"], "filename": t.get("doc_name") or "Ticket.pdf"}}]})
    comps.append({"type": "body", "parameters": [{"type": "text", "text": str(p)} for p in t["params"]]})
    for i, payload in enumerate(t.get("buttons") or []):
        comps.append({"type": "button", "sub_type": "quick_reply", "index": str(i), "parameters": [{"type": "payload", "payload": str(payload)}]})
    return comps


async def deliver(wa, n: dict) -> str | None:
    """Send one notification. None on success, else why it failed (the sender is told, so nobody waits on a message that never went)."""
    to = n["to"]
    try:
        if n.get("via") == "text":
            if n.get("doc_url"):
                res = await wa.send_media(to, "document", n["doc_url"], caption=n["text"], filename=n.get("doc_name") or "Ticket.pdf")
            elif n.get("buttons"):
                res = await _interactive(wa, to, n["text"], n["buttons"])
            else:
                res = await wa.send(to, n["text"][:4000])           # send() itself writes no log
        elif n.get("no_log"):
            # the ERP's notices: names, visits and reasons are kept on aterp only (travel.td_erp), never in any chat log
            res = await _post(wa, {"messaging_product": "whatsapp", "to": whatsapp.normalize_phone(to), "type": "template",
                                   "template": {"name": n["template"]["name"], "language": {"code": "en"}, "components": template_components(n["template"])}})
        else:
            res = await wa.send_template(to, n["template"]["name"], n["template"]["params"], lang="en", ticket_id=f"td-{to[-10:]}",
                                         log_text=n["text"], components=template_components(n["template"]), lang_fallback=False)
        if not n.get("no_log"):
            asyncio.create_task(_logs.log_message(f"td-{to[-10:]}", "outbound", to, "bot", n["text"], wa_message_id=whatsapp.wamid_of(res)))
        return None
    except Exception as e:
        body = ""
        try:
            body = e.response.text[:200]                         # Meta's reason (template not approved yet, number not on WhatsApp...)
        except Exception:
            pass
        print(f"[TRAVEL] could not send {n.get('kind')} to {to}: {type(e).__name__} {body or e}", flush=True)
        return body or type(e).__name__


async def _send_text(wa, to: str, text: str):
    """The bot's own reply. A trailing [buttons: a | b] line becomes tap buttons."""
    text = (text or "").strip()
    if not text:
        return
    m = re.search(r"\[buttons?:\s*([^\]]+)\]\s*$", text, re.I)
    res = None
    if m:
        opts = [o.strip() for o in m.group(1).split("|") if o.strip()][:10]
        body = text[:m.start()].strip() or "Choose one"
        if len(opts) >= 2:
            res = await (_interactive(wa, to, body, [{"id": o, "title": o} for o in opts]) if len(opts) <= 3 else _list(wa, to, body, opts))
            text = body + "\n[" + " | ".join(opts) + "]"        # what the model offered, so it knows what a tap means next turn
        else:
            text = body
    if res is None:
        res = await wa.send(to, text[:4000])
    asyncio.create_task(_logs.log_message(f"td-{to[-10:]}", "outbound", to, "bot", text, wa_message_id=whatsapp.wamid_of(res)))
    try:
        await _api("/v1/outbound", {"phone": to, "text": text})
    except Exception as e:
        print(f"[TRAVEL] could not keep what was said to {to[-10:]}: {type(e).__name__}", flush=True)


# What people say in a travel voice note: names matter most and are what a listener gets wrong ("Adani week" heard as "a week").
LISTEN_HINT = ("These are employees asking for business travel: Indian cities and airports (Jaipur, Mumbai, Bengaluru, Delhi, Pune, Hyderabad, "
               "Kolkata...), dates (5th December, 10 Dec), flight, train, bus, cab, hotel, a visit to a client, vendor or plant, and company or event "
               "names (Adani, Maxus, Reliance, Tata...). Write proper nouns exactly as a person would spell them. Hindi in Devanagari or Hinglish stays as spoken.")


async def _recent(phone: str) -> list:
    """The last lines of this chat (for reading a photo in context). Never raises."""
    try:
        return (await _api("/v1/context", {"phone": phone, "history": 7})).get("history") or []
    except Exception:
        return []


async def _listen_hint(phone: str) -> str:
    """The travel vocabulary plus the person's last few lines, so a name they typed a moment ago is heard right."""
    try:
        ctx = await _api("/v1/context", {"phone": phone, "history": 4})
        lines = [h["text"][:160] for h in ctx.get("history") or [] if h.get("role") == "user" and not str(h["text"]).startswith("🎤")][-3:]
        return LISTEN_HINT + (" Earlier in this chat they wrote: " + " / ".join(lines) + "." if lines else "")
    except Exception:
        return LISTEN_HINT


# ── the reply guard: rules checked in code, not trusted to the prompt ──
_LEAK = re.compile(r"\b(the user('s)?|notes?|tool|the service|function call|system prompt|let me (restate|think)|i should|i shouldn't|i'll ask|i will ask|i asked|doesn.t answer|i'll restate|hmm)\b", re.I)


def reply_problems(reply: str, is_desk: bool, nothing_asked: bool = False) -> list[str]:
    """What is wrong with a reply, in words the model can act on. Empty = fine."""
    body = re.sub(r"\[(buttons?|list):[^\]]*\]\s*$", "", reply, flags=re.I).strip()
    bad = []
    if _LEAK.search(body):
        bad.append("it talks about its own thinking, the notes or tools; write only what the person should read")
    if body.count("?") > 1:
        bad.append("it asks more than one question; ask only the single most important one")
    if body.count(chr(10)) > 5 or len(body) > 700:
        bad.append("it is too long; at most 3 short lines")
    if nothing_asked and "?" in body:
        bad.append("they only said yes/ok to a message that asked nothing; do not ask anything, say in one line what happens next")
    if re.search(r"open question|i need to know|the draft is|before the summary", body, re.I):
        bad.append("it explains its own process; say only what the person should read")
    if not is_desk and "TD-" in body:
        bad.append("it shows a TD- code; travellers only ever see the V- code")
    return bad


async def _guarded(system, contents, decls, said: str, is_desk: bool, nothing_asked: bool = False) -> str:
    """A reply that breaks a rule is rewritten once with the exact complaint; if it still does, the last sentence that is a question (or the first line) is sent."""
    from . import model as llm
    bad = reply_problems(said, is_desk, nothing_asked)
    if not bad:
        return said
    fix = contents + [{"role": "model", "parts": [{"text": said}]},
                      {"role": "user", "parts": [{"text": "(Rewrite your last message to the person. Problem: " + "; ".join(bad) + ". Send only the new message, nothing else.)"}]}]
    content, _ = await llm.gemini_turn(system, fix, [], max_tokens=400, job="reply")
    again = "".join(p.get("text", "") for p in content.get("parts") or [] if p.get("text")).strip()
    if again and not reply_problems(again, is_desk, nothing_asked):
        return again
    lines = [l for l in (again or said).splitlines() if l.strip() and not _LEAK.search(l)]
    qs = [x.strip() for l in lines for x in re.findall(r"[^.?!]*\?", l) if x.strip()]
    return (qs[0] if qs else (lines[0] if lines else "Could you say that once more, in one line?"))


def _due_question(due: dict | None, said: str) -> str:
    """When the service decided the next question and the model did not send it (no question, wrong buttons, a process comment), send the service's own words."""
    if due and due.get("show_summary") and due.get("card"):
        # the summary is composed by the service: exact, short, and always seen before a submit tap
        return due["card"] + ("\n\n" + due["line"] if due.get("line") else "") + "\n[buttons: " + " | ".join(due.get("buttons") or ["Yes, submit", "Change something"]) + "]"
    if not due or not due.get("ask"):
        return ""
    want = due.get("buttons") or []
    has_line = re.search(r"\[(buttons?|list):", said, re.I)
    body = re.sub(r"\[(buttons?|list):[^\]]*\]\s*$", "", said, flags=re.I)
    ok = "?" in body and bool(want) == bool(has_line) and not _LEAK.search(body) and body.count("?") == 1
    if ok and want:
        m = re.search(r"\[(?:buttons?|list):\s*([^\]]*)\]", said, re.I)
        got = [t.strip().lower() for t in m.group(1).split("|")] if m else []
        ok = got == [w.lower() for w in want]
    if ok:
        return ""
    line = due["ask"]
    return line + (" [buttons: " + " | ".join(want) + "]" if want else "")


def _nothing_asked(ctx: dict, text: str) -> bool:
    """They sent a bare yes/ok and our last message asked nothing."""
    if text.strip().lower().strip(".! ") not in {"yes", "yea", "yeah", "yep", "ok", "okay", "haan", "ha", "ji", "hmm"}:
        return False
    last = [h["text"] for h in ctx.get("history") or [] if h.get("role") == "assistant"][-1:]
    return bool(last) and "?" not in last[0] and "[buttons" not in last[0]


# ── the model's turn ──
async def _converse(wa, phone: str, text: str, ctx: dict) -> tuple[str, list, list]:
    from . import model as llm
    notes = {k: v for k, v in ctx.items() if k not in ("tool_decls", "history", "tools", "known")}
    system = system_for(ctx) + llm.CACHE_SPLIT + "Notes for you (not written by them):\n" + json.dumps(notes, ensure_ascii=False)
    contents = []
    for h in ctx.get("history") or []:
        role = "model" if h["role"] == "assistant" else "user"
        if contents and contents[-1]["role"] == role:
            contents[-1]["parts"][0]["text"] += "\n" + h["text"]
        else:
            contents.append({"role": role, "parts": [{"text": h["text"]}]})
    # the newest history line is this very message (the service stored it on arrival): keep it once
    if not contents or contents[-1]["role"] != "user" or text not in contents[-1]["parts"][0]["text"]:
        contents.append({"role": "user", "parts": [{"text": text}]})
    notifications, files_to_send, reply, due, drafted = [], [], "", None, False
    for _ in range(MAX_ROUNDS):
        content, _tokens = await llm.gemini_turn(system, contents, ctx.get("tool_decls") or [], max_tokens=700, job="reply")
        parts = content.get("parts") or []
        calls = [p["functionCall"] for p in parts if p.get("functionCall")]
        said = "".join(p.get("text", "") for p in parts if p.get("text")).strip()
        if not calls:
            if drafted:
                try:
                    due = (await _api("/v1/call", {"phone": phone, "name": "draft_review", "args": {}}))["result"].get("next") or due
                except Exception:
                    pass
            reply = _due_question(due, said) or await _guarded(system, contents, ctx.get("tool_decls") or [], said, "desk" in (ctx.get("roles") or []), _nothing_asked(ctx, text)) if said else said
            break
        contents.append(content)
        results = []
        for c in calls:
            out = await _api("/v1/call", {"phone": phone, "name": c["name"], "args": c.get("args") or {}})
            res, notifications = out["result"], notifications + out.get("notify", [])
            if c["name"].startswith("draft_") and c["name"] not in ("draft_submit", "draft_discard"):
                drafted = True
            if c["name"] in ("draft_submit", "draft_discard") and res.get("ok", True) and not res.get("error"):
                drafted, due = False, None
            if isinstance(res.get("next"), dict) and c["name"].startswith("draft_"):
                due = res["next"]
            if res.get("csv"):
                files_to_send.append((res.pop("csv"), res.get("filename") or "register.csv"))
                res["file"] = "sent to the person in this chat"
            results.append({"functionResponse": {"name": c["name"], "response": res, "id": c.get("id")}})
        contents.append({"role": "user", "parts": results})
    else:
        reply = "I'm taking too long on this. Please say it again in one short message."
    reply = re.sub(r"\*{2,}", "*", reply)                 # WhatsApp bold is one star
    return reply, notifications, files_to_send


async def handle_message(msg: dict) -> None:
    phone = whatsapp.normalize_phone(msg.get("phone") or "")
    if not phone:
        return
    async with _lock(phone[-10:]):
        wa = whatsapp.get_client()
        try:
            await _handle(wa, phone, msg)
        except Exception as e:
            import traceback
            print(f"[TRAVEL] failed for {phone}: {type(e).__name__}: {e}\n{traceback.format_exc()}", flush=True)
            try:
                await wa.send(phone, "Sorry, something went wrong on my side. Please send that again in a minute.")
            except Exception:
                pass


async def _handle(wa, phone: str, msg: dict) -> None:
    from . import media as media_in
    text = (msg.get("text") or "").strip()
    files: list = []
    kind = msg.get("type") or "text"
    if media_in.media_of(msg):
        is_audio = (msg.get("media") or {}).get("kind") == "audio"
        got = await media_in.understand(wa, msg, hint=await _listen_hint(phone) if is_audio else "",
                                        recent=[] if is_audio else await _recent(phone))
        text = got["text"]
        if got.get("url"):
            files.append(got["url"])
        if got.get("kind") == "audio" and not got.get("read"):
            await _send_text(wa, phone, "I couldn't hear any words in that voice note. Could you send it again, or type it?")
            return
    payload = payload_of(msg)
    if payload.startswith("ea:") or NOTIFY_ONLY:
        # PRD "WhatsApp usage": a notification channel. The only thing a tap does is the ERP's urgent-approval Approve / Reject (ea:, in
        # either mode); in notify mode any other message gets one line pointing to the module, and nothing is raised, changed or negotiated here.
        if payload.startswith("ea:"):
            seen = await _api("/v1/inbound", {"phone": phone, "wamid": msg.get("message_id") or "", "text": payload, "files": [], "kind": "button"})
            if not seen.get("duplicate"):
                out = await _api("/v1/button", {"phone": phone, "payload": payload})
                await _send_text(wa, phone, out["reply"])
        else:
            await _send_text(wa, phone, NOTIFY_ONLY_REPLY)
        return
    label = msg.get("button_text") or text or ""
    if payload and not payload.startswith(("ap:", "dk:")) and (msg.get("raw") or {}).get("type") == "interactive":
        label = payload                                      # the id of a choice we offered is the full choice
    tid = f"td-{phone[-10:]}"
    asyncio.create_task(_logs.log_message(tid, "inbound", phone, "user", label or text, media_url=files[0] if files else None, wa_message_id=msg.get("message_id")))
    seen = await _api("/v1/inbound", {"phone": phone, "wamid": msg.get("message_id") or "", "text": label or text, "files": files, "kind": kind})
    if seen.get("duplicate"):
        return
    ident = await _api("/v1/ident", {"phone": phone})
    if not ident.get("known"):
        await _send_text(wa, phone, "Hi, this is the Axestrack Travel Desk. I can't find this number among our employees, so I can't take a request from it. "
                                    "Please write from the mobile number registered with HR, or contact HR.")
        return
    if payload.startswith(("ap:", "dk:")):
        out = await _api("/v1/button", {"phone": phone, "payload": payload})
        await _send_text(wa, phone, out["reply"])
        await _deliver_all(wa, phone, out.get("notify") or [])
        return
    if text and not msg.get("button_text") and not files:
        r = await _api("/v1/reason", {"phone": phone, "text": text})
        if r.get("reply"):
            await _send_text(wa, phone, r["reply"])
            await _deliver_all(wa, phone, r.get("notify") or [])
            return
    ctx = await _api("/v1/context", {"phone": phone})
    reply, notes, outfiles = await _converse(wa, phone, label or text, ctx)
    if reply:
        await _send_text(wa, phone, reply)
    for content, name in outfiles:
        url = await _logs.upload_media(content.encode("utf-8"), "text/csv", "travel-desk-register")
        await wa.send_media(phone, "document", url, caption=name, filename=name)
    await _deliver_all(wa, phone, notes)


async def _deliver_all(wa, phone: str, notes: list):
    """Send what the service asked for, to the other people; tell this person about any that could not go."""
    failed = []
    for n in notes:
        err = await deliver(wa, n)
        if err:
            failed.append(n.get("name") or n["to"])
    if failed:
        await _send_text(wa, phone, "I couldn't reach " + ", ".join(dict.fromkeys(failed)) + " on WhatsApp just now, so please let them know directly.")


async def on_new_ticket(ticket: dict) -> None:
    """Not used: requests start in the chat."""
    return None


# ── the daily update for the chain above (6 PM IST), and housekeeping ──
def _seconds_to(hour: int) -> float:
    now = datetime.now(IST)
    at = now.replace(hour=hour, minute=0, second=0, microsecond=0)
    if at <= now:
        at += timedelta(days=1)
    return max(60.0, (at - now).total_seconds())


async def run_digest_forever(hour: int = 18):
    """Once a day: what was decided lately, as one information-only message per person above the approvers. No reminders."""
    while True:
        await asyncio.sleep(_seconds_to(hour))
        try:
            wa = whatsapp.get_client()
            out = await _api("/v1/digest", {"hours": 24}, timeout=60)
            for n in out.get("notify") or []:
                await deliver(wa, n)
            await _api("/v1/admin/prune", {})
        except Exception as e:
            print(f"[TRAVEL] daily update failed: {type(e).__name__}: {e}", flush=True)
