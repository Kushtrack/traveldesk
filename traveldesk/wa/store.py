"""Where the WhatsApp side keeps things: files people send (and the register CSVs the desk asks for) on aterp's disk, served back
by this process at TD_MEDIA_BASE/<name>; and a line per message sent or received in logs/wa.log (the chat itself is
kept by the service in travel.td_msgs). Settings: TD_MEDIA_DIR (default ./media), TD_MEDIA_BASE (public URL of /files)."""
from __future__ import annotations

import asyncio
import json
import os
import re
import secrets
from datetime import datetime, timedelta, timezone

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..")
IST = timezone(timedelta(hours=5, minutes=30))
_EXT = {"image/jpeg": ".jpg", "image/png": ".png", "image/webp": ".webp", "application/pdf": ".pdf", "audio/ogg": ".ogg",
        "audio/mpeg": ".mp3", "audio/mp4": ".m4a", "video/mp4": ".mp4", "text/csv": ".csv"}
NAME_OK = re.compile(r"^[a-z0-9-]{1,40}-[A-Za-z0-9_-]{16,40}\.[a-z0-9]{2,5}$")


def media_dir() -> str:
    d = os.getenv("TD_MEDIA_DIR") or os.path.join(ROOT, "media")
    os.makedirs(d, exist_ok=True)
    return d


def _write(path: str, data: bytes) -> None:
    with open(path, "wb") as f:
        f.write(data)


async def upload_media(content: bytes, mime: str, prefix: str) -> str:
    """Keep a file; return its public link. The name is unguessable (the link is the only key, as before)."""
    mime = (mime or "application/octet-stream").split(";")[0].strip()
    pre = re.sub(r"[^a-z0-9-]", "-", (prefix or "file").lower())[:40] or "file"
    name = f"{pre}-{secrets.token_urlsafe(18)}{_EXT.get(mime, '.bin')}"
    await asyncio.to_thread(_write, os.path.join(media_dir(), name), content)
    return os.getenv("TD_MEDIA_BASE", "").rstrip("/") + "/" + name


def file_path(name: str) -> str | None:
    if not NAME_OK.match(name or ""):
        return None
    p = os.path.join(media_dir(), name)
    return p if os.path.isfile(p) else None


def _append(line: str) -> None:
    os.makedirs(os.path.join(ROOT, "logs"), exist_ok=True)
    with open(os.path.join(ROOT, "logs", "wa.log"), "a", encoding="utf-8") as f:
        f.write(line + "\n")


async def log_message(thread: str, direction: str, phone: str, role: str, text: str, media_url: str = None,
                      wa_message_id: str = None, **_) -> None:
    try:
        await asyncio.to_thread(_append, json.dumps({
            "at": datetime.now(IST).isoformat(timespec="seconds"), "dir": direction, "phone": phone, "role": role,
            "text": (text or "")[:2000], "media": media_url, "wamid": wa_message_id}, ensure_ascii=False))
    except Exception as e:
        print(f"[WA] log failed: {e}", flush=True)
