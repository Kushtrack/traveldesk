"""The model calls the WhatsApp side makes: the chat's turn (Claude Haiku, Gemini when Claude is down) and reading a voice note or
a photo (Gemini, file inline). Same shapes as before: Gemini-style turns and functionDeclarations in, Gemini-style content out.
Settings: ANTHROPIC_API_KEY, GOOGLE_API_KEY. Every call prints one [TOKENS] line to logs/app.log."""
from __future__ import annotations

import base64
import json
import os
from dataclasses import dataclass

import httpx

from . import httpc


@dataclass(frozen=True)
class Job:
    model: str
    fallback: str
    max_out: int
    temperature: float | None = None


JOBS = {
    "reply":  Job("claude-haiku-5-5", "gemini-3.5-flash-lite", 500, 0.4),
    "listen": Job("gemini-2.5-flash", "gemini-3.1-flash-lite", 1500, 0),
    "look":   Job("gemini-2.5-flash", "gemini-3.1-flash-lite", 300, 0),
}
CACHE_SPLIT = "\n\n[[cache-split]]\n\n"


def _tokens(job: str, model: str, t_in: int, t_out: int) -> None:
    print(f"[TOKENS] {job} | {model} | in {t_in} | out {t_out}", flush=True)


def _unsplit(system: str) -> str:
    return (system or "").replace(CACHE_SPLIT, "\n\n")


def _retryable(status: int) -> bool:
    return status == 429 or status >= 500


def _thinking(model: str, think: int) -> dict:
    if model.startswith("gemini-2."):
        return {"thinkingBudget": max(0, think)}
    if think <= 0:
        return {"thinkingLevel": "minimal" if "lite" in model else "low"}
    return {"thinkingLevel": "low" if think <= 1024 else "medium"}


def _room(model: str, max_tokens: int, think: int) -> int:
    if model.startswith("gemini-2."):
        return max_tokens + max(0, think)
    return max_tokens + (1024 if think > 0 or "lite" not in model else 256)


async def gemini_generate(model: str, body: dict, *, max_tokens: int, think: int = 0, fallback: str = "",
                          timeout: float = 20) -> tuple[dict, str]:
    key = os.getenv("GOOGLE_API_KEY", "")
    if not key:
        raise RuntimeError("GOOGLE_API_KEY not set")
    tries = [model] + ([fallback] if fallback and fallback != model else [])
    for i, m in enumerate(tries):
        last = i == len(tries) - 1
        b = {**body, "generationConfig": {**(body.get("generationConfig") or {}), "maxOutputTokens": _room(m, max_tokens, think),
                                          "thinkingConfig": _thinking(m, think)}}
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{m}:generateContent?key={key}"
        try:
            resp = await httpc.aclient().post(url, json=b, timeout=timeout)
        except (httpx.TimeoutException, httpx.TransportError) as e:
            if last:
                raise
            print(f"[AI] {m} failed ({type(e).__name__}) - trying {tries[i + 1]}", flush=True)
            continue
        if resp.status_code != 200 and _retryable(resp.status_code) and not last:
            print(f"[AI] {m} answered {resp.status_code} - trying {tries[i + 1]}", flush=True)
            continue
        resp.raise_for_status()
        return resp.json(), m
    raise RuntimeError("unreachable")


async def _gemini_turn_on(model: str, system: str, contents: list, tools: list, max_tokens: int, mode: str,
                          temperature: float | None, fallback: str = "", job: str = "") -> tuple[dict, int]:
    body: dict = {"system_instruction": {"parts": [{"text": _unsplit(system)}]}, "contents": contents,
                  "generationConfig": {**({"temperature": temperature} if temperature is not None else {})}}
    if tools:
        body["tools"] = [{"functionDeclarations": tools}]
        body["toolConfig"] = {"functionCallingConfig": {"mode": mode}}
    data, used = await gemini_generate(model, body, max_tokens=max_tokens, fallback=fallback, timeout=20)
    content = ((data.get("candidates") or [{}])[0].get("content")) or {"role": "model", "parts": []}
    content["parts"] = [p for p in content.get("parts") or [] if not (isinstance(p, dict) and p.get("thought") is True)]
    content.setdefault("role", "model")
    u = data.get("usageMetadata", {})
    t_in, t_out = u.get("promptTokenCount") or 0, (u.get("candidatesTokenCount") or 0) + (u.get("thoughtsTokenCount") or 0)
    _tokens(job, used, t_in, t_out)
    return content, t_in + t_out


def _claude_schema(s):
    if isinstance(s, dict):
        out = {}
        for k, v in s.items():
            if k == "type" and isinstance(v, str):
                out[k] = v.lower()
            elif k == "properties" and isinstance(v, dict):
                out[k] = {pk: _claude_schema(pv) for pk, pv in v.items()}
            else:
                out[k] = _claude_schema(v) if isinstance(v, (dict, list)) else v
        return out
    if isinstance(s, list):
        return [_claude_schema(x) for x in s]
    return s


def claude_tools(decls: list) -> list:
    return [{"name": d.get("name"), "description": d.get("description") or "",
             "input_schema": _claude_schema(d.get("parameters") or {"type": "OBJECT", "properties": {}})} for d in decls or []]


def claude_messages(contents: list) -> list:
    """Gemini turns -> Anthropic messages (a functionCall becomes a tool_use; its functionResponse answers it in order)."""
    msgs: list = []
    pending: list = []
    for t in contents or []:
        role = "assistant" if t.get("role") == "model" else "user"
        blocks: list = []
        for p in t.get("parts") or []:
            if not isinstance(p, dict):
                continue
            if p.get("functionCall"):
                fc = p["functionCall"]
                tid = fc.get("id") or f"call_{len(msgs)}_{len(blocks)}"
                blocks.append({"type": "tool_use", "id": tid, "name": fc.get("name") or "tool", "input": fc.get("args") or {}})
                pending.append(tid)
            elif p.get("functionResponse"):
                fr = p["functionResponse"]
                tid = pending.pop(0) if pending else "call_unknown"
                blocks.append({"type": "tool_result", "tool_use_id": tid, "content": json.dumps(fr.get("response"), ensure_ascii=False)})
            elif p.get("text"):
                blocks.append({"type": "text", "text": p["text"]})
        if role == "user" and pending and any(b["type"] == "tool_result" for b in blocks):
            blocks += [{"type": "tool_result", "tool_use_id": tid, "content": '{"error": "not run"}'} for tid in pending]
            pending = []
        if not blocks:
            continue
        if msgs and msgs[-1]["role"] == role:
            msgs[-1]["content"] += blocks
        else:
            msgs.append({"role": role, "content": blocks})
    if msgs and msgs[0]["role"] != "user":
        msgs.insert(0, {"role": "user", "content": [{"type": "text", "text": "(The chat so far.)"}]})
    return msgs


_NOTES_HEAD = "(Notes for you from the system, not written by them:)\n"


def cache_chat(msgs: list, notes: str) -> list:
    """The chat so far is read from cache next time: what changes per reply (the notes) goes after the newest message."""
    last = next((m for m in reversed(msgs) if m["role"] == "user" and any(b["type"] == "text" for b in m["content"])), None)
    if last is None:
        if notes.strip():
            msgs.append({"role": "user", "content": [{"type": "text", "text": _NOTES_HEAD + notes.strip()}]})
        return msgs
    first = next(b for b in last["content"] if b["type"] == "text")
    first["cache_control"] = {"type": "ephemeral"}
    if notes.strip():
        last["content"].append({"type": "text", "text": _NOTES_HEAD + notes.strip()})
    return msgs


async def gemini_turn(system: str, contents: list, tools: list, max_tokens: int = 400, mode: str = "AUTO",
                      job: str = "reply") -> tuple[dict, int]:
    """One step of the chat that may ask for tools. The job's model is Claude; when Claude has no key, is down, rate-limited or
    slow, the job's Gemini fallback answers instead."""
    j = JOBS[job]
    key = os.getenv("ANTHROPIC_API_KEY", "")

    async def on_gemini(reason: str):
        print(f"[AI] {j.model} {reason} - {j.fallback} answers", flush=True)
        return await _gemini_turn_on(j.fallback, system, contents, tools, max_tokens, mode, j.temperature, job=job)

    if not j.model.startswith("claude-"):
        return await _gemini_turn_on(j.model, system, contents, tools, max_tokens, mode, j.temperature, j.fallback, job)
    if not key:
        return await on_gemini("has no key")
    stable, _, rest = (system or "").partition(CACHE_SPLIT)
    body: dict = {"model": j.model, "max_tokens": max_tokens,
                  "system": [{"type": "text", "text": stable, "cache_control": {"type": "ephemeral"}}],
                  "messages": cache_chat(claude_messages(contents), rest), "thinking": {"type": "disabled"}}
    if tools:
        body["tools"] = claude_tools(tools)
        body["tool_choice"] = {"type": "none"} if mode == "NONE" else {"type": "auto"}
    try:
        resp = await httpc.aclient().post("https://api.anthropic.com/v1/messages", json=body, timeout=20,
                                          headers={"x-api-key": key, "anthropic-version": "2023-06-01", "content-type": "application/json"})
    except (httpx.TimeoutException, httpx.TransportError) as e:
        return await on_gemini(f"failed ({type(e).__name__})")
    if resp.status_code != 200 and _retryable(resp.status_code):
        return await on_gemini(f"answered {resp.status_code}")
    resp.raise_for_status()
    data = resp.json()
    parts = []
    for b in data.get("content") or []:
        if b.get("type") == "text" and b.get("text"):
            parts.append({"text": b["text"]})
        elif b.get("type") == "tool_use":
            parts.append({"functionCall": {"name": b.get("name"), "args": b.get("input") or {}, "id": b.get("id")}})
    u = data.get("usage") or {}
    t_in = (u.get("input_tokens") or 0) + (u.get("cache_read_input_tokens") or 0) + (u.get("cache_creation_input_tokens") or 0)
    t_out = u.get("output_tokens") or 0
    _tokens(job, j.model, t_in, t_out)
    return {"role": "model", "parts": parts}, t_in + t_out


async def read_file(system: str, prompt: str, data: bytes, mime: str, job: str) -> str:
    """A voice note written out ("listen") or a photo / PDF described ("look"), the file inline."""
    j = JOBS[job]
    body = {"system_instruction": {"parts": [{"text": system}]},
            "contents": [{"role": "user", "parts": [{"text": prompt}, {"inline_data": {"mime_type": mime, "data": base64.b64encode(data).decode()}}]}],
            "generationConfig": {"temperature": 0}}
    out, used = await gemini_generate(j.model, body, max_tokens=j.max_out, fallback=j.fallback, timeout=60)
    parts = (((out.get("candidates") or [{}])[0].get("content") or {}).get("parts") or [])
    u = out.get("usageMetadata") or {}
    _tokens(job, used, u.get("promptTokenCount") or 0, (u.get("candidatesTokenCount") or 0) + (u.get("thoughtsTokenCount") or 0))
    return "".join(p.get("text") or "" for p in parts if not p.get("thought")).strip()
