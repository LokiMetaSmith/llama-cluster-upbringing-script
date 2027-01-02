"""Lightweight SQLite FTS5 + optional sqlite-vec episodic context store.

Stores raw folded conversation chunks on disk and retrieves verbatim snippets
via Reciprocal Rank Fusion (BM25 + dense vector KNN when sqlite-vec and an
embedding endpoint are available, gracefully falling back to FTS5 BM25 alone).
"""

from __future__ import annotations

import os
import re
import sqlite3
import struct
from typing import Any, Dict, List, Optional

import httpx

try:
    import sqlite_vec  # type: ignore
except ImportError:  # pragma: no cover - optional dependency
    sqlite_vec = None  # type: ignore[assignment]

DB_PATH = os.getenv("CONTEXT_DB_PATH", "context_memory.db")
EMBED_BASE_URL = os.getenv("EMBED_BASE_URL", "").strip().rstrip("/")
EMBED_MODEL = os.getenv("EMBED_MODEL", "unsloth/bge-small-en-v1.5-GGUF:F16")
EMBED_DIM = int(os.getenv("EMBED_DIM", "384"))
EMBED_API_KEY = os.getenv("EMBED_API_KEY", "")
RECALL_TOP_K = int(os.getenv("RECALL_TOP_K", "3"))
RECALL_MAX_CHARS = int(os.getenv("RECALL_MAX_CHARS", "3000"))
RECALL_MAX_DIST = float(os.getenv("RECALL_MAX_DIST", "0.85"))
CONTEXT_STORE_ENABLED = os.getenv("CONTEXT_STORE_ENABLED", "true").strip().lower() == "true"


def _pack_f32(vec: List[float]) -> bytes:
    return struct.pack(f"{len(vec)}f", *vec)


def _auth_headers(api_key: str) -> Dict[str, str]:
    return {"Authorization": f"Bearer {api_key}"} if api_key else {}


async def embed_text(
    text: str,
    embed_base_url: str = EMBED_BASE_URL,
    embed_model: str = EMBED_MODEL,
    embed_api_key: str = EMBED_API_KEY,
) -> Optional[List[float]]:
    """Fetch an embedding vector from an OpenAI-compatible /v1/embeddings server."""
    if not embed_base_url:
        return None
    payload = {"model": embed_model, "input": text}
    async with httpx.AsyncClient(timeout=30.0) as client:
        resp = await client.post(
            f"{embed_base_url}/v1/embeddings",
            headers=_auth_headers(embed_api_key),
            json=payload,
        )
        resp.raise_for_status()
        return resp.json()["data"][0]["embedding"]


class ContextStore:
    """Thread-safe SQLite FTS5 + optional sqlite-vec store for folded chunks."""

    def __init__(
        self,
        db_path: str = DB_PATH,
        dim: int = EMBED_DIM,
        embed_base_url: str = EMBED_BASE_URL,
        embed_model: str = EMBED_MODEL,
        embed_api_key: str = EMBED_API_KEY,
    ) -> None:
        parent = os.path.dirname(os.path.abspath(db_path))
        if parent:
            os.makedirs(parent, exist_ok=True)
        self.conn = sqlite3.connect(db_path, check_same_thread=False)
        self.dim = dim
        self.embed_base_url = embed_base_url.rstrip("/")
        self.embed_model = embed_model
        self.embed_api_key = embed_api_key
        self.vector_enabled = False

        if sqlite_vec is not None:
            try:
                self.conn.enable_load_extension(True)
                sqlite_vec.load(self.conn)
                self.conn.enable_load_extension(False)
                self.vector_enabled = True
            except Exception:
                self.vector_enabled = False

        self._init_schema()

    def _init_schema(self) -> None:
        cur = self.conn.cursor()
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS chunks (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                session_id TEXT NOT NULL,
                start_msg INTEGER NOT NULL,
                end_msg INTEGER NOT NULL,
                content TEXT NOT NULL
            )
            """
        )
        cur.execute(
            """
            CREATE VIRTUAL TABLE IF NOT EXISTS chunks_fts USING fts5(
                content,
                content='chunks',
                content_rowid='id'
            )
            """
        )
        if self.vector_enabled:
            cur.execute(
                f"""
                CREATE VIRTUAL TABLE IF NOT EXISTS chunks_vec USING vec0(
                    chunk_id INTEGER PRIMARY KEY,
                    embedding FLOAT[{self.dim}]
                )
                """
            )
        self.conn.commit()

    def count_chunks(self) -> int:
        cur = self.conn.cursor()
        row = cur.execute("SELECT COUNT(*) FROM chunks").fetchone()
        return int(row[0]) if row else 0

    async def index_chunk(
        self, session_id: str, start_msg: int, end_msg: int, content: str
    ) -> None:
        """Index a raw folded chunk into FTS5 and (if configured) sqlite-vec."""
        if not content.strip():
            return

        vec: Optional[List[float]] = None
        if self.vector_enabled and self.embed_base_url:
            try:
                vec = await embed_text(
                    content,
                    embed_base_url=self.embed_base_url,
                    embed_model=self.embed_model,
                    embed_api_key=self.embed_api_key,
                )
            except Exception:
                vec = None

        cur = self.conn.cursor()
        cur.execute(
            "INSERT INTO chunks (session_id, start_msg, end_msg, content) VALUES (?, ?, ?, ?)",
            (session_id, start_msg, end_msg, content),
        )
        chunk_id = cur.lastrowid
        cur.execute(
            "INSERT INTO chunks_fts (rowid, content) VALUES (?, ?)",
            (chunk_id, content),
        )
        if self.vector_enabled and vec is not None and len(vec) == self.dim:
            cur.execute(
                "INSERT INTO chunks_vec (chunk_id, embedding) VALUES (?, ?)",
                (chunk_id, _pack_f32(vec)),
            )
        self.conn.commit()

    async def recall(
        self,
        session_id: str,
        query: str,
        max_end_msg: int,
        top_k: int = RECALL_TOP_K,
    ) -> List[str]:
        """Hybrid BM25 + Vector search over chunks strictly older than max_end_msg."""
        if not query.strip() or max_end_msg <= 0:
            return []

        cur = self.conn.cursor()
        vec_rows = []
        if self.vector_enabled and self.embed_base_url:
            try:
                vec = await embed_text(
                    query,
                    embed_base_url=self.embed_base_url,
                    embed_model=self.embed_model,
                    embed_api_key=self.embed_api_key,
                )
                if vec is not None and len(vec) == self.dim:
                    vec_rows = cur.execute(
                        """
                        SELECT c.id, c.content, v.distance
                        FROM chunks_vec v
                        JOIN chunks c ON c.id = v.chunk_id
                        WHERE v.embedding MATCH ? AND k = ?
                          AND c.session_id = ?
                          AND c.end_msg <= ?
                        ORDER BY v.distance ASC
                        """,
                        (_pack_f32(vec), top_k * 3, session_id, max_end_msg),
                    ).fetchall()
            except Exception:
                vec_rows = []

        tokens = [tok for tok in re.findall(r"[A-Za-z0-9_./:-]{3,}", query)]
        safe_terms = " OR ".join(f'"{tok.replace(chr(34), "")}"' for tok in tokens[:16])
        fts_rows = []
        if safe_terms:
            try:
                fts_rows = cur.execute(
                    """
                    SELECT c.id, c.content, bm25(chunks_fts) AS score
                    FROM chunks_fts
                    JOIN chunks c ON c.id = chunks_fts.rowid
                    WHERE chunks_fts MATCH ?
                      AND c.session_id = ?
                      AND c.end_msg <= ?
                    ORDER BY score ASC
                    LIMIT ?
                    """,
                    (safe_terms, session_id, max_end_msg, top_k * 3),
                ).fetchall()
            except sqlite3.OperationalError:
                fts_rows = []

        rrf_k = 60.0
        scores: Dict[int, float] = {}
        contents: Dict[int, str] = {}

        for rank, (cid, content, dist) in enumerate(vec_rows):
            if dist <= RECALL_MAX_DIST:
                scores[cid] = scores.get(cid, 0.0) + 1.0 / (rrf_k + rank + 1)
                contents[cid] = content

        for rank, (cid, content, _score) in enumerate(fts_rows):
            scores[cid] = scores.get(cid, 0.0) + 1.0 / (rrf_k + rank + 1)
            contents[cid] = content

        ranked = sorted(scores.items(), key=lambda x: x[1], reverse=True)[:top_k]

        results: List[str] = []
        used_chars = 0
        for cid, _score in ranked:
            text = contents[cid]
            if used_chars + len(text) > RECALL_MAX_CHARS:
                remaining = RECALL_MAX_CHARS - used_chars
                if remaining > 200:
                    results.append(text[:remaining] + "...")
                break
            results.append(text)
            used_chars += len(text)
        return results


def inject_recalls(
    messages: List[Dict[str, Any]], recalled_snippets: List[str]
) -> List[Dict[str, Any]]:
    """Append recalled snippets right before the last user turn to keep the KV prefix hot."""
    if not recalled_snippets or not messages:
        return messages

    recall_block = (
        "[RECALLED EARLIER CONTEXT — VERBATIM]\n"
        + "\n---\n".join(recalled_snippets)
    )
    return [
        *messages[:-1],
        {"role": "system", "content": recall_block},
        messages[-1],
    ]
