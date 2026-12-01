"""WhatsApp Cloud API for the Travel Desk number: send text / template / media / interactive, download what people send,
check Meta's signature, and read Meta's webhook into messages.

Settings: TD_WA_TOKEN (the WhatsApp Business account's system-user token), TD_WA_PHONE_NUMBER_ID, TD_WA_WABA_ID,
TD_WA_APP_SECRET (signature), TD_WA_VERIFY_TOKEN (webhook verification)."""
from __future__ import annotations

import hashlib
import hmac
import os
import re
from typing import Optional

from . import httpc

GRAPH_BASE = "https://graph.facebook.com/v19.0"
_ATTACHMENTS = {"image": "image/jpeg", "document": "application/pdf", "audio": "audio/ogg",
                "video": "video/mp4", "sticker": "image/webp"}
_EXCEL_FLOAT = re.compile(r"^\+?\d[\d \-]*\.0+$")


def wamid_of(send_result: dict) -> Optional[str]:
    try:
        return ((send_result or {}).get("messages") or [{}])[0].get("id") or None
    except Exception:
        return None


def normalize_phone(phone: str) -> str:
    if not phone:
        return phone
    s = str(phone).strip()
    if _EXCEL_FLOAT.match(s):
        s = s[:s.rindex(".")]
    digits = "".join(c for c in s if c.isdigit())
    if not s.startswith("+"):
        if digits.startswith("00"):
            return "+" + digits[2:]
        if len(digits) == 11 and digits.startswith("0"):
            digits = digits[1:]
    if len(digits) == 10:
        return "+91" + digits
    if len(digits) == 12 and digits.startswith("91"):
        return "+" + digits
    return "+" + digits


async def _meter(phone_id: str, result: dict) -> None:
    """Kept for the flow's shape: sends are logged by the caller (logs/wa.log), nothing else is metered here."""
    return None


class WAClient:
    def __init__(self, access_token: str, phone_number_id: str, waba_id: str = ""):
        self._token = access_token
        self._phone_id = phone_number_id
        self._waba_id = waba_id
        self._url = f"{GRAPH_BASE}/{phone_number_id}/messages"
        self._headers = {"Authorization": f"Bearer {access_token}", "Content-Type": "application/json"}

    async def _post(self, payload: dict, timeout: float = 15) -> dict:
        resp = await httpc.aclient().post(self._url, headers=self._headers, json=payload, timeout=timeout)
        resp.raise_for_status()
        return resp.json()

    async def send(self, to: str, text: str) -> dict:
        return await self._post({"messaging_product": "whatsapp", "to": normalize_phone(to), "type": "text", "text": {"body": text}})

    async def send_template(self, to: str, template_name: str, params: list, lang: str = "en", ticket_id: str = "",
                            log_text: str = None, components: list = None, lang_fallback: bool = False) -> dict:
        comps = components if components is not None else (
            [{"type": "body", "parameters": [{"type": "text", "text": str(p)} for p in params]}] if params else [])
        return await self._post({"messaging_product": "whatsapp", "to": normalize_phone(to), "type": "template",
                                 "template": {"name": template_name, "language": {"code": lang or "en"}, "components": comps}})

    async def send_media(self, to: str, kind: str, url: str, caption: str = "", filename: str = "") -> dict:
        obj = {"link": url}
        if caption and kind in ("image", "video", "document"):
            obj["caption"] = caption[:1024]
        if filename and kind == "document":
            obj["filename"] = filename[:240]
        return await self._post({"messaging_product": "whatsapp", "to": normalize_phone(to), "type": kind, kind: obj})

    async def download_media(self, media_id: str) -> tuple[bytes, str]:
        client = httpc.aclient()
        meta = await client.get(f"{GRAPH_BASE}/{media_id}", headers={"Authorization": f"Bearer {self._token}"}, timeout=10)
        meta.raise_for_status()
        data = meta.json()
        got = await client.get(data["url"], headers={"Authorization": f"Bearer {self._token}"}, timeout=30)
        got.raise_for_status()
        return got.content, data.get("mime_type", "application/octet-stream")


_client: Optional[WAClient] = None


def get_client() -> WAClient:
    global _client
    if _client is None:
        _client = WAClient(os.environ["TD_WA_TOKEN"], os.environ["TD_WA_PHONE_NUMBER_ID"], os.getenv("TD_WA_WABA_ID", ""))
    return _client


def set_client(c: WAClient) -> None:
    global _client
    _client = c


def verify_signature(raw_body: bytes, signature_header: str) -> bool:
    secret = os.getenv("TD_WA_APP_SECRET", "")
    if not secret or not signature_header or not signature_header.startswith("sha256="):
        return False
    expected = "sha256=" + hmac.new(secret.encode(), raw_body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, signature_header)


def parse_incoming(body: dict) -> list[dict]:
    """Meta's webhook as messages, in the shape the flow reads (phone, type, text, media, button_text, message_id, raw)."""
    out = []
    for entry in body.get("entry", []) or []:
        for change in entry.get("changes", []) or []:
            value = change.get("value", {}) or {}
            pnid = (value.get("metadata") or {}).get("phone_number_id")
            for msg in value.get("messages", []) or []:
                mtype = msg.get("type")
                text, button_text = None, None
                if mtype == "text":
                    text = (msg.get("text") or {}).get("body")
                elif mtype in ("image", "document", "video"):
                    text = (msg.get(mtype) or {}).get("caption", "")
                elif mtype == "location":
                    loc = msg.get("location") or {}
                    text = f"LOCATION:{loc.get('latitude')},{loc.get('longitude')}"
                elif mtype == "button":
                    btn = msg.get("button") or {}
                    button_text = btn.get("text") or btn.get("payload") or ""
                    text = button_text
                elif mtype == "interactive":
                    inter = msg.get("interactive") or {}
                    reply = inter.get("button_reply") or inter.get("list_reply") or {}
                    button_text = reply.get("title") or reply.get("id") or ""
                    text = button_text
                part = msg.get(mtype) if mtype in _ATTACHMENTS else None
                media = None
                if isinstance(part, dict) and part.get("id"):
                    media = {"id": part["id"], "kind": mtype, "mime": part.get("mime_type") or _ATTACHMENTS[mtype],
                             "caption": part.get("caption") or "", "filename": part.get("filename") or ""}
                out.append({"phone": normalize_phone(msg.get("from")), "type": mtype, "text": text, "media": media,
                            "button_text": button_text, "message_id": msg.get("id"), "phone_number_id": pnid, "raw": msg})
    return out
