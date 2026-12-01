"""What people send the Travel Desk that isn't text: the file is fetched from WhatsApp, kept on aterp (store.upload_media) and
understood: a voice note written out word for word in the language spoken, a photo or PDF described in a line. If fetching or
reading fails, a placeholder ("[Voice note]") stands in, so nothing is lost. Files over 25 MB are not kept."""
from __future__ import annotations

from typing import Optional

from . import model, store
from . import wa as whatsapp

KINDS = ("audio", "image", "document", "video", "sticker")
LABEL = {"audio": "Voice note", "image": "Photo", "document": "Document", "video": "Video", "sticker": "Sticker"}
MEDIA_MAX = 25 * 1024 * 1024
READ_MAX = 18 * 1024 * 1024
LOOKABLE_DOCS = ("application/pdf",)

_LISTEN = ("You write out WhatsApp voice notes that people send. Write exactly what is said, in the language and script it is "
           "spoken in: Hindi in Devanagari, English in English, Hinglish mixed the way it is spoken. No translation, no summary, "
           "no notes of your own. If nothing is said, write nothing.")
_LOOK = ("You help a WhatsApp assistant understand what a person just sent, so it can reply naturally. Say what's in it in 1 to 3 "
         "short sentences, focused on what matters for replying in this chat: what it is, and any readable text that matters "
         "(amounts, dates, names, numbers, addresses, booking or reference numbers) quoted exactly. Concrete and factual: say what "
         "is shown, never conclude more. No preamble, no \"this image shows\": just the content.")


def media_of(msg: dict) -> Optional[dict]:
    m = (msg or {}).get("media") or {}
    return m if m.get("id") and m.get("kind") in KINDS else None


def placeholder(msg: dict) -> str:
    m = media_of(msg) or {}
    label = LABEL.get(m.get("kind"), "Attachment")
    name = m.get("filename") or ""
    cap = (m.get("caption") or "").strip()
    return f"[{label}{': ' + name if name else ''}] {cap}".strip()


def look_prompt(kind: str, caption: str, recent: list) -> str:
    lines = [f"{'Travel Desk' if r.get('role') == 'assistant' else 'Person'}: {str(r.get('text') or '').strip()[:300]}"
             for r in (recent or [])[-6:] if str(r.get("text") or "").strip()]
    chat = "\n".join(lines) or "(no earlier messages)"
    what = {"image": "a photo", "video": "a video", "document": "a document"}.get(kind, "a file")
    cap = f' with the caption: "{caption}"' if caption else ""
    return f"Recent chat:\n{chat}\n\nThe person just sent {what}{cap}. What's in it?"


async def understand(wa: whatsapp.WAClient, msg: dict, hint: str = "", recent: list = None) -> dict:
    """{url, kind, text, read}: the file kept and what it says. `url` None when it could not be kept; `text` falls back to the
    placeholder. `hint` (optional) helps with names; `recent` is the last lines of the chat (for a photo)."""
    m = media_of(msg)
    out = {"url": None, "kind": (m or {}).get("kind"), "text": placeholder(msg), "read": ""}
    if not m:
        return out
    phone = whatsapp.normalize_phone(msg.get("phone") or "")
    try:
        raw, mime = await wa.download_media(m["id"])
    except Exception as e:
        print(f"[MEDIA] {m['kind']} from {phone} not fetched: {e}", flush=True)
        return out
    mime = (m.get("mime") or mime or "application/octet-stream")
    plain = mime.split(";")[0].strip()
    if len(raw) <= MEDIA_MAX:
        try:
            out["url"] = await store.upload_media(raw, mime, "media-travel-desk")
        except Exception as e:
            print(f"[MEDIA] {m['kind']} from {phone} not kept: {e}", flush=True)
    else:
        print(f"[MEDIA] {m['kind']} from {phone} is {len(raw)} bytes, not kept", flush=True)
    cap = (m.get("caption") or "").strip()
    try:
        if m["kind"] == "audio" and len(raw) <= READ_MAX:
            said = await model.read_file(_LISTEN + ((" " + hint.strip()) if hint.strip() else ""), "Write out this voice note.", raw, plain, "listen")
            out["read"] = said
            out["text"] = f"🎤 {said}" if said else "[Voice note - no words in it]"
        elif len(raw) <= READ_MAX and (m["kind"] in ("image", "video") or (m["kind"] == "document" and plain in LOOKABLE_DOCS)):
            recent = [r for r in (recent or []) if not str(r.get("text") or "").startswith(f"[{LABEL[m['kind']]}")]
            seen = await model.read_file(_LOOK, look_prompt(m["kind"], cap, recent), raw, plain, "look")
            out["read"] = seen
            name = m.get("filename") or ""
            head = LABEL[m["kind"]] + (f" {name}" if name and m["kind"] == "document" else "")
            out["text"] = (f"{cap}\n" if cap else "") + (f"[{head}: {seen}]" if seen else f"[{head}]")
    except Exception as e:
        print(f"[MEDIA] couldn't read the {m['kind']} from {phone}: {e} - kept as a file", flush=True)
    return out
