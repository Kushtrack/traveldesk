"""The Travel Desk service's HTTP face. Everything needs the shared token (TD_TOKEN); the WhatsApp process (traveldesk/wa, 127.0.0.1:17901) is its only caller.

Run on aterp:  uvicorn traveldesk.app:app --host 127.0.0.1 --port 17900 --workers 1
Settings (names only): TD_TOKEN, TD_DB_URL (postgres DSN for the `insights` database, schema `travel`; sqlite://file for tests),
PRIME_DIRECTORY_TOKEN (Prime's people list), TD_MIN_APPROVER_GRADE (default S-3), TD_ERP_KEY (the ERP's key for /erp/v1),
TD_SENDER_URL (the WhatsApp process's /td/deliver; TD_OLD_SENDER_URL = the way back), TD_ERP_CALLBACK_URL + TD_ERP_CALLBACK_KEY (the ERP hears an approval
decision; re-tried every minute for 24 h until it answers 2xx), TD_ERP_FILE_HOSTS (hosts a shared file may come from), TD_DB_IDLE_S (default 0: keep the DB connection)."""
from __future__ import annotations

import hmac
import os
import threading
import time

from fastapi import APIRouter, Depends, FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse

from . import db as D
from .core import Err
from .hr import Directory
from .service import Service

_SVC: Service | None = None


def build_service(dsn: str | None = None, token: str | None = None, fetch=None) -> Service:
    store = D.Db(dsn or os.getenv("TD_DB_URL", "sqlite://travel.db"))
    store.init()
    directory = Directory(store, token if token is not None else os.getenv("PRIME_DIRECTORY_TOKEN", ""), fetch=fetch)
    directory.refresh()
    return Service(store, directory)


def svc() -> Service:
    global _SVC
    if _SVC is None:
        _SVC = build_service()
        threading.Thread(target=_reaper, args=(_SVC,), daemon=True, name="td-reaper").start()
    return _SVC


def _warm():
    """Open the service (and so the one database connection) at start and keep trying: on the shared Postgres a full server can refuse the
    first attempt, and a service that is only built on the first request fails that request instead (2 Dec 2026)."""
    while True:
        try:
            svc()
            return
        except Exception:
            time.sleep(10)


def _reaper(s: Service):
    """Housekeeping: lets go of an idle connection only if TD_DB_IDLE_S says so (default: keep it), prunes old rows, and re-tries any
    approval decision the ERP has not yet acknowledged."""
    last_prune = last_cb = 0.0
    while True:
        time.sleep(10)
        try:
            s.db.reap()
            if time.time() - last_prune > 6 * 3600:          # old chat rows, seen ids and send logs go on their own (was only run by the optional digest)
                last_prune = time.time()
                s.prune()
            if time.time() - last_cb > 60:
                last_cb = time.time()
                s.erp_retry_callbacks()
        except Exception:
            pass


def auth(request: Request):
    want = os.getenv("TD_TOKEN", "")
    got = request.headers.get("authorization", "")
    if not want:
        raise HTTPException(status_code=503, detail="not configured")
    if not hmac.compare_digest(got.encode(), f"Bearer {want}".encode()):
        raise HTTPException(status_code=401, detail="unauthorized")


def erp_auth(request: Request):
    """The ERP's own key (TD_ERP_KEY), different from the WhatsApp flow's token: it opens only /erp/v1."""
    want = os.getenv("TD_ERP_KEY", "")
    if not want:
        raise HTTPException(status_code=503, detail="not configured")
    if not hmac.compare_digest(request.headers.get("authorization", "").encode(), f"Bearer {want}".encode()):
        raise HTTPException(status_code=401, detail="unauthorized")


def create_app(service_factory=svc) -> FastAPI:
    app = FastAPI(title="Travel Desk", docs_url=None, redoc_url=None, openapi_url=None)
    router = APIRouter(dependencies=[Depends(auth)])

    @app.exception_handler(Err)
    async def _err(_, e: Err):
        return JSONResponse({"ok": False, "error": str(e)}, status_code=200)

    @router.post("/v1/ident")
    def ident(r: dict):
        return service_factory().ident(str(r.get("phone") or ""))

    @router.post("/v1/context")
    def context(r: dict):
        s = service_factory()
        c = s.context(str(r.get("phone") or ""))
        if c.get("known"):
            ctx = s.ctx_for(r["phone"])
            c["tool_decls"] = s.tools_for(ctx.roles)
            c["history"] = s.history(r["phone"], int(r.get("history") or 14))
        return c

    @router.post("/v1/inbound")
    def inbound(r: dict):
        return service_factory().inbound(str(r.get("phone") or ""), str(r.get("wamid") or ""), str(r.get("text") or ""), r.get("files") or [], str(r.get("kind") or "text"))

    @router.post("/v1/call")
    def call(r: dict):
        return service_factory().call(str(r.get("phone") or ""), str(r.get("name") or ""), r.get("args") or {})

    @router.post("/v1/button")
    def button(r: dict):
        return service_factory().button(str(r.get("phone") or ""), str(r.get("payload") or ""))

    @router.post("/v1/reason")
    def reason(r: dict):
        return service_factory().maybe_reason(str(r.get("phone") or ""), str(r.get("text") or "")) or {"reply": None, "notify": []}

    @router.post("/v1/outbound")
    def outbound(r: dict):
        service_factory().add_msg(str(r.get("phone") or ""), "assistant", str(r.get("text") or ""))
        return {"ok": True}

    @router.post("/v1/digest")
    def digest(r: dict):
        return {"notify": service_factory().digest(int(r.get("hours") or 24))}

    @router.post("/v1/admin/staff")
    def staff(r: dict):
        s = service_factory()
        return {"id": s.add_staff(str(r.get("role") or ""), str(r.get("phone") or ""), str(r.get("emp_id") or ""), str(r.get("name") or ""))}

    @router.post("/v1/admin/refresh")
    def refresh(r: dict):
        return {"people": service_factory().hr.refresh(force=True)}

    @router.post("/v1/admin/prune")
    def prune(r: dict):
        service_factory().prune()
        return {"ok": True}

    app.include_router(router)

    # ── the ERP's door (public through nginx at meeting.xswift.biz/travel-desk/erp/...; its own key, nothing else is exposed) ──
    erp = APIRouter(prefix="/erp/v1", dependencies=[Depends(erp_auth)])

    def _run(fn, body):
        try:
            return fn(body)
        except Err as e:
            return JSONResponse({"ok": False, "error": str(e)}, status_code=422)

    @erp.post("/notices/traveller")
    def erp_notice(r: dict):
        return _run(service_factory().erp_notice, r)

    @erp.post("/approvals/urgent")
    def erp_approval(r: dict):
        return _run(service_factory().erp_approval, r)

    @erp.post("/shares")
    def erp_share(r: dict):
        return _run(service_factory().erp_share, r)

    @erp.get("/decisions")
    def erp_decisions(days: int = 7):
        """Every urgent-approval decision of the last `days` days (max 30) with whether we told the ERP: the ERP can reconcile against its own records."""
        days = max(1, min(int(days), 30))
        rows = service_factory().db.q("SELECT erp_ref, status, decided_at, cb_status, cb_tries FROM td_erp WHERE kind='approval' AND status IN ('approved','rejected') "
                                      "AND decided_at > :c ORDER BY id", c=D.ago(days=days))
        svc_ = service_factory()
        return {"ok": True, "decisions": [{"ref": r["erp_ref"], "decision": r["status"].upper(), "decided_at": r["decided_at"],
                                          "decided_by": svc_.erp_status(svc_.db.one("SELECT * FROM td_erp WHERE erp_ref=:r AND kind='approval'", r=r["erp_ref"]))["decided_by"],
                                          "told_erp": r["cb_status"] == "ok"} for r in rows]}

    @erp.get("/{kind}/{ref}")
    def erp_get(kind: str, ref: str):
        k = {"notices": "notice", "approvals": "approval", "shares": "share"}.get(kind)
        if not k:
            return JSONResponse({"ok": False, "error": "unknown kind"}, status_code=404)
        return _run(lambda _: {"ok": True, **service_factory().erp_lookup(k, ref)}, None)

    app.include_router(erp)

    @app.get("/health", include_in_schema=False)
    def health():
        return {"status": "ok"}

    @app.get("/health/db", include_in_schema=False)
    def health_db():
        """Loopback only (nginx exposes /erp/ and nothing else): can the service reach its database right now?"""
        try:
            service_factory().db.one("SELECT 1 AS ok")
            return {"status": "ok", "db": "ok"}
        except Exception as e:
            return JSONResponse({"status": "degraded", "db": f"{type(e).__name__}"}, status_code=503)

    @app.get("/health/callbacks", include_in_schema=False)
    def health_callbacks():
        """Loopback only. 200 when every decision people made on WhatsApp has reached the ERP (or is younger than 15 minutes); 503 + the list when not."""
        try:
            stuck = service_factory().erp_undelivered(15)
        except Exception as e:
            return JSONResponse({"status": "unknown", "error": type(e).__name__}, status_code=503)
        if stuck:
            return JSONResponse({"status": "undelivered", "count": len(stuck), "refs": [r["erp_ref"] for r in stuck][:20]}, status_code=503)
        return {"status": "ok", "undelivered": 0}

    if service_factory is svc:
        @app.on_event("startup")
        def _startup():
            threading.Thread(target=_warm, daemon=True, name="td-warm").start()

    return app


app = create_app()
