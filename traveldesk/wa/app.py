"""The Travel Desk number's own WhatsApp process on aterp (127.0.0.1:17901), next to the service (17900).

    GET/POST /webhook   Meta's webhook for the Travel Desk number only (override on that number); signature checked
    POST /td/deliver    the service's door for finished messages (ERP notices, approvals, shares; who-else-is-told); loopback only
    GET /files/<name>   files people sent and register CSVs, by their unguessable name
    GET /health

nginx (meeting.xswift.biz) exposes only /travel-desk/wa/webhook and /travel-desk/wa/files/. Settings: TD_TOKEN, TD_WA_*,
ANTHROPIC_API_KEY, GOOGLE_API_KEY, TD_MEDIA_DIR, TD_MEDIA_BASE, TD_MODE (notify = the PRD's notices-only mode), TD_DIGEST=1."""
from __future__ import annotations

import asyncio
import hmac
import os
import time

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse

from . import flow, store
from . import wa as whatsapp

MAX_NOTES = 20
app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
_SEEN: dict[str, float] = {}
_TASKS: set = set()


def _first_time(wamid: str) -> bool:
    """Meta repeats a webhook it thinks we missed: one handling per message id (the service drops repeats too)."""
    now = time.time()
    if len(_SEEN) > 5000:
        for k in [k for k, t in _SEEN.items() if now - t > 3600]:
            _SEEN.pop(k, None)
    if not wamid or wamid in _SEEN:
        return not wamid
    _SEEN[wamid] = now
    return True


@app.on_event("startup")
async def _start():
    whatsapp.get_client()
    if os.getenv("TD_DIGEST") == "1":
        t = asyncio.create_task(flow.run_digest_forever())
        _TASKS.add(t)


@app.get("/health")
async def health():
    return {"ok": True}


@app.get("/webhook")
async def verify(request: Request):
    q = request.query_params
    want = os.getenv("TD_WA_VERIFY_TOKEN", "")
    if q.get("hub.mode") == "subscribe" and want and hmac.compare_digest(q.get("hub.verify_token", ""), want):
        return PlainTextResponse(q.get("hub.challenge", ""))
    raise HTTPException(status_code=403, detail="forbidden")


@app.post("/webhook")
async def webhook(request: Request):
    raw = await request.body()
    if not whatsapp.verify_signature(raw, request.headers.get("x-hub-signature-256", "")):
        raise HTTPException(status_code=403, detail="bad signature")
    try:
        body = await request.json()
    except Exception:
        return {"ok": True}
    mine = os.getenv("TD_WA_PHONE_NUMBER_ID", "")
    for msg in whatsapp.parse_incoming(body):
        if msg.get("phone_number_id") != mine or not _first_time(msg.get("message_id") or ""):
            continue
        t = asyncio.create_task(flow.handle_message(msg))
        _TASKS.add(t)
        t.add_done_callback(_TASKS.discard)
    return {"ok": True}


@app.post("/td/deliver")
async def td_deliver(request: Request):
    want = os.getenv("TD_TOKEN", "")
    got = request.headers.get("authorization", "")
    if not want or not hmac.compare_digest(got.encode(), f"Bearer {want}".encode()):
        raise HTTPException(status_code=401, detail="unauthorized")
    body = await request.json()
    notes = body.get("notes") or []
    if not isinstance(notes, list) or len(notes) > MAX_NOTES:
        raise HTTPException(status_code=400, detail="bad notes")
    wa = whatsapp.get_client()
    results = []
    for n in notes:
        if not isinstance(n, dict) or not n.get("to") or not (n.get("text") or n.get("template")):
            results.append({"to": str((n or {}).get("to", "")), "error": "bad note"})
            continue
        tpl = (n.get("template") or {}).get("name")
        if tpl and not str(tpl).startswith("td_"):
            results.append({"to": n["to"], "error": "template not allowed"})
            continue
        results.append({"to": n["to"], "error": await flow.deliver(wa, n)})
    return {"results": results}


@app.get("/files/{name}")
async def files(name: str):
    p = store.file_path(name)
    if not p:
        return JSONResponse({"error": "not found"}, status_code=404)
    return FileResponse(p)
