"""Hardware-agnostic Async Rolling Compaction Proxy (OpenAI-compatible).

Routes interactive requests to a primary backend (e.g., GPU llama-server) and
continuously folds older conversation slices in the background against a
secondary compactor backend (XDNA2 NPU FastFlowLM/OGA, CPU-pinned llama-server,
or remote API) without blocking generation or thrashing the primary KV cache.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
import hashlib
import json
import os
import time
from typing import Any, Dict, List

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, StreamingResponse
import httpx

try:
    from .context_store import CONTEXT_STORE_ENABLED, ContextStore, inject_recalls
except ImportError:  # pragma: no cover - standalone uvicorn main:app mode
    from context_store import CONTEXT_STORE_ENABLED, ContextStore, inject_recalls

# Primary interactive backend (e.g., GPU llama-server)
PRIMARY_BASE_URL = os.getenv("PRIMARY_BASE_URL", "http://127.0.0.1:8080").rstrip("/")
PRIMARY_API_KEY = os.getenv("PRIMARY_API_KEY", "")

# Background compactor backend (NPU, CPU llama-server, secondary GPU, or remote API)
COMPACTOR_BASE_URL = os.getenv("COMPACTOR_BASE_URL", "http://127.0.0.1:52625").rstrip("/")
COMPACTOR_API_KEY = os.getenv("COMPACTOR_API_KEY", "")
COMPACTOR_MODEL = os.getenv("COMPACTOR_MODEL", "qwen3.5:2b")
COMPACTOR_ENABLED = os.getenv("COMPACTOR_ENABLED", "true").strip().lower() == "true"

# Rolling compaction thresholds (char-based estimates: ~4 chars/token)
TAIL_TURNS = int(os.getenv("TAIL_TURNS", "4"))
FOLD_CHUNK_MIN_CHARS = int(os.getenv("FOLD_CHUNK_MIN_CHARS", "6000"))
SWAP_WATERMARK_CHARS = int(os.getenv("SWAP_WATERMARK_CHARS", "32000"))
COMPACTOR_CONCURRENCY = int(os.getenv("COMPACTOR_CONCURRENCY", "1"))
COMPACTOR_DELAY_S = float(os.getenv("COMPACTOR_DELAY_S", "0.25"))
COMPACTOR_TIMEOUT_S = float(os.getenv("COMPACTOR_TIMEOUT_S", "120.0"))
COMPACTOR_MAX_TOKENS = int(os.getenv("COMPACTOR_MAX_TOKENS", "768"))

COMPACT_PROMPT = """Update the structured STATE below using ONLY the NEW_TURNS.
Preserve exact file paths, symbol names, error codes, commands run + pass/fail results, and active constraints.
Separate modified files from read-only inspected files. Never flip negations or drop unresolved constraints.
Output ONLY the updated STATE using these exact sections:

ACTIVE_CONSTRAINTS:
COMPLETED_EDITS:
VERIFIED_CHECKS:
KEY_PATHS:
OPEN_ISSUES:

[STATE]
{state}

[NEW_TURNS]
{turns}
"""


@dataclass
class SessionState:
    active_summary: str = ""
    pending_summary: str = ""
    folded_count: int = 0          # Non-system messages folded into pending_summary
    active_folded_count: int = 0   # Non-system messages dropped in live primary prompt
    compacting: bool = False
    last_touch: float = field(default_factory=time.time)
    fold_count: int = 0


app = FastAPI(title="Hybrid Async Compacting Proxy")
sessions: Dict[str, SessionState] = {}
compactor_sem = asyncio.Semaphore(max(1, COMPACTOR_CONCURRENCY))
context_store = ContextStore() if CONTEXT_STORE_ENABLED else None


def _auth_headers(api_key: str) -> Dict[str, str]:
    return {"Authorization": f"Bearer {api_key}"} if api_key else {}


def _session_key(body: Dict[str, Any], req: Request) -> str:
    if sid := req.headers.get("x-session-id"):
        return sid
    msgs = body.get("messages", [])
    seed = next((str(m.get("content", "")) for m in msgs if m.get("role") == "system"), "default")
    return hashlib.sha256(seed.encode("utf-8")).hexdigest()[:16]


def _format_turns(msgs: List[Dict[str, Any]]) -> str:
    lines: List[str] = []
    for m in msgs:
        role = str(m.get("role", "user")).upper()
        content = m.get("content", "")
        if isinstance(content, list):
            content = " ".join(p.get("text", "") for p in content if isinstance(p, dict))
        if m.get("tool_calls"):
            calls = json.dumps(m["tool_calls"], ensure_ascii=False)
            content = f"{content}\n[TOOL_CALLS]: {calls}".strip()
        lines.append(f"{role}: {content}")
    return "\n\n".join(lines)


def _char_len(msgs: List[Dict[str, Any]]) -> int:
    total = 0
    for m in msgs:
        total += len(str(m.get("content", "")))
        if m.get("tool_calls"):
            total += len(json.dumps(m["tool_calls"]))
    return total


def _safe_fold_end(convo_msgs: List[Dict[str, Any]], tail_turns: int) -> int:
    """Keep the last tail_turns verbatim without splitting a tool_call from its tool result."""
    fold_end = max(0, len(convo_msgs) - tail_turns)
    while fold_end > 0 and convo_msgs[fold_end].get("role") == "tool":
        fold_end -= 1
    return fold_end


def _rewrite_messages(
    messages: List[Dict[str, Any]],
    st: SessionState,
    swap_watermark_chars: int = SWAP_WATERMARK_CHARS,
) -> List[Dict[str, Any]]:
    """Inject active_summary and drop swapped middle turns while keeping system + tail."""
    system_msgs = [m for m in messages if m.get("role") == "system"]
    convo_msgs = [m for m in messages if m.get("role") != "system"]

    unswapped_chars = _char_len(convo_msgs[st.active_folded_count : st.folded_count])
    if st.pending_summary and unswapped_chars >= swap_watermark_chars:
        st.active_summary = st.pending_summary
        st.active_folded_count = st.folded_count

    if not st.active_summary or st.active_folded_count == 0:
        return messages

    summary_msg = {
        "role": "system",
        "content": f"[ROLLING COMPACTED CONTEXT]\n{st.active_summary}",
    }
    remaining = convo_msgs[st.active_folded_count :]
    return [*system_msgs, summary_msg, *remaining]


async def _background_fold(sid: str, messages: List[Dict[str, Any]]) -> None:
    """Incrementally fold the oldest uncompacted slice on the compactor backend."""
    if not COMPACTOR_ENABLED:
        return

    st = sessions.get(sid)
    if st is None or st.compacting:
        return

    convo_msgs = [m for m in messages if m.get("role") != "system"]
    fold_end = _safe_fold_end(convo_msgs, TAIL_TURNS)
    if fold_end <= st.folded_count:
        return

    chunk = convo_msgs[st.folded_count : fold_end]
    if _char_len(chunk) < FOLD_CHUNK_MIN_CHARS:
        return

    st.compacting = True
    try:
        if COMPACTOR_DELAY_S > 0:
            await asyncio.sleep(COMPACTOR_DELAY_S)

        async with compactor_sem:
            base_state = st.pending_summary or st.active_summary or "(empty)"
            prompt = COMPACT_PROMPT.format(state=base_state, turns=_format_turns(chunk))
            payload = {
                "model": COMPACTOR_MODEL,
                "messages": [{"role": "user", "content": prompt}],
                "temperature": 0.1,
                "max_tokens": COMPACTOR_MAX_TOKENS,
                "stream": False,
            }
            async with httpx.AsyncClient(timeout=COMPACTOR_TIMEOUT_S) as client:
                resp = await client.post(
                    f"{COMPACTOR_BASE_URL}/v1/chat/completions",
                    headers=_auth_headers(COMPACTOR_API_KEY),
                    json=payload,
                )
                resp.raise_for_status()
                updated = resp.json()["choices"][0]["message"]["content"].strip()

        if updated:
            if context_store is not None:
                try:
                    await context_store.index_chunk(
                        sid, st.folded_count, fold_end, _format_turns(chunk)
                    )
                except Exception as idx_exc:
                    print(f"[context-store] index skipped: {idx_exc}")
            st.pending_summary = updated
            st.folded_count = fold_end
            st.fold_count += 1
    except Exception as exc:
        print(f"[compactor] session={sid} skipped: {exc}")
    finally:
        st.compacting = False


@app.get("/v1/models")
async def list_models():
    """Proxy /v1/models from the primary backend so OpenAI clients can discover models."""
    async with httpx.AsyncClient(timeout=10.0) as client:
        resp = await client.get(
            f"{PRIMARY_BASE_URL}/v1/models",
            headers=_auth_headers(PRIMARY_API_KEY),
        )
        return JSONResponse(status_code=resp.status_code, content=resp.json())


@app.post("/v1/chat/completions")
async def chat_completions(req: Request):
    body = await req.json()
    sid = _session_key(body, req)
    st = sessions.setdefault(sid, SessionState())
    st.last_touch = time.time()

    original_messages = body.get("messages", [])
    body["messages"] = _rewrite_messages(original_messages, st)
    if context_store is not None and st.active_folded_count > 0:
        last_user_text = next(
            (str(m.get("content", "")) for m in reversed(original_messages) if m.get("role") == "user"),
            "",
        )
        if last_user_text:
            try:
                recalled = await context_store.recall(
                    session_id=sid,
                    query=last_user_text,
                    max_end_msg=st.active_folded_count,
                )
                body["messages"] = inject_recalls(body["messages"], recalled)
            except Exception as rec_exc:
                print(f"[context-store] recall skipped: {rec_exc}")
    is_stream = bool(body.get("stream", False))
    headers = _auth_headers(PRIMARY_API_KEY)

    if is_stream:
        async def stream_and_fold():
            collected_text: List[str] = []
            async with httpx.AsyncClient(timeout=None) as client:
                async with client.stream(
                    "POST", f"{PRIMARY_BASE_URL}/v1/chat/completions", headers=headers, json=body
                ) as resp:
                    async for line in resp.aiter_lines():
                        if not line:
                            continue
                        yield f"{line}\n\n"
                        if line.startswith("data: ") and line != "data: [DONE]":
                            try:
                                delta = json.loads(line[6:])["choices"][0].get("delta", {})
                                if content := delta.get("content"):
                                    collected_text.append(content)
                            except Exception:
                                pass

            full_history = [*original_messages, {"role": "assistant", "content": "".join(collected_text)}]
            asyncio.create_task(_background_fold(sid, full_history))

        return StreamingResponse(stream_and_fold(), media_type="text/event-stream")

    async with httpx.AsyncClient(timeout=None) as client:
        resp = await client.post(
            f"{PRIMARY_BASE_URL}/v1/chat/completions", headers=headers, json=body
        )
        data = resp.json()

    try:
        assistant_msg = data["choices"][0]["message"]
        asyncio.create_task(_background_fold(sid, [*original_messages, assistant_msg]))
    except Exception:
        pass

    return JSONResponse(status_code=resp.status_code, content=data)


@app.get("/health")
async def health():
    return {
        "status": "ok",
        "sessions": len(sessions),
        "primary": PRIMARY_BASE_URL,
        "compactor": COMPACTOR_BASE_URL if COMPACTOR_ENABLED else "disabled",
        "compactor_model": COMPACTOR_MODEL,
        "total_folds": sum(s.fold_count for s in sessions.values()),
        "context_store": {
            "enabled": context_store is not None,
            "vector_enabled": bool(context_store and context_store.vector_enabled),
            "indexed_chunks": context_store.count_chunks() if context_store else 0,
        },
    }
