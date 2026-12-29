"""Lightweight real-document indexing and search for Mission Control Instant Docs.

Indexes genuine Markdown documentation from the repository and synced runtime
docs directory using a pure-Python Okapi BM25 ranker with optional semantic
reranking via the Ternlight 7MB ternary embedding microservice when available.
Designed for Level 1 startup budgets (no eager heavy ML imports).
"""

from __future__ import annotations

import math
import os
import re
import time
from collections import Counter
from typing import Any, Dict, List, Optional, Sequence, Tuple

MAX_DOC_BYTES = 512 * 1024
INDEX_REFRESH_TTL_SECONDS = 30.0
HEALTH_CACHE_TTL_SECONDS = 30.0
DEFAULT_CHUNK_MAX_CHARS = 1200

_HEADING_RE = re.compile(r"^(#{1,4})\s+(.+?)\s*$")
_TOKEN_RE = re.compile(r"[a-z0-9][a-z0-9._:/-]*")
_SPLIT_SUBTOKEN_RE = re.compile(r"[._:/-]+")
_QUERY_STOPWORDS = frozenset({
    "a", "an", "and", "are", "as", "at", "be", "by", "can", "do", "does",
    "for", "from", "how", "i", "in", "is", "it", "me", "of", "on", "or",
    "that", "the", "this", "to", "what", "when", "where", "which", "who",
    "why", "will", "with",
})


def _default_dirs() -> Tuple[str, str]:
    pipecatapp_dir = os.path.dirname(os.path.abspath(__file__))
    repo_root = os.path.dirname(pipecatapp_dir)
    return pipecatapp_dir, repo_root


def _is_within_root(path: str, root: str) -> bool:
    real_root = os.path.realpath(root)
    real_path = os.path.realpath(path)
    try:
        return os.path.commonpath([real_root, real_path]) == real_root
    except ValueError:
        return False


def _collect_markdown_under(
    directory: str,
    prefix: str,
    seen_realpaths: set[str],
    seen_sources: set[str],
    results: List[Tuple[str, str]],
) -> None:
    if not os.path.isdir(directory):
        return
    real_dir = os.path.realpath(directory)
    for walk_root, dirnames, filenames in os.walk(real_dir):
        dirnames.sort()
        for fname in sorted(filenames):
            if not fname.lower().endswith(".md"):
                continue
            full_path = os.path.join(walk_root, fname)
            if not _is_within_root(full_path, real_dir):
                continue
            real_path = os.path.realpath(full_path)
            if real_path in seen_realpaths:
                continue
            try:
                size = os.path.getsize(real_path)
            except OSError:
                continue
            if size <= 0 or size > MAX_DOC_BYTES:
                continue
            rel = os.path.relpath(real_path, real_dir).replace(os.sep, "/")
            # Preserve root-level filenames synced into docs/ (AGENTS.md, README.md)
            if prefix == "docs" and "/" not in rel and rel in {"AGENTS.md", "README.md"}:
                source = rel
            elif prefix:
                source = f"{prefix}/{rel}"
            else:
                source = rel
            if source in seen_sources:
                continue
            seen_realpaths.add(real_path)
            seen_sources.add(source)
            results.append((source, real_path))


def _collect_single_file(
    file_path: str,
    source: str,
    allowed_root: str,
    seen_realpaths: set[str],
    seen_sources: set[str],
    results: List[Tuple[str, str]],
) -> None:
    if not os.path.isfile(file_path) or not _is_within_root(file_path, allowed_root):
        return
    real_path = os.path.realpath(file_path)
    if real_path in seen_realpaths or source in seen_sources:
        return
    try:
        size = os.path.getsize(real_path)
    except OSError:
        return
    if size <= 0 or size > MAX_DOC_BYTES:
        return
    seen_realpaths.add(real_path)
    seen_sources.add(source)
    results.append((source, real_path))


def discover_doc_files(extra_roots: Optional[Sequence[str]] = None) -> List[Tuple[str, str]]:
    """Discovers real Markdown documentation files returning (display_source, path) tuples."""
    results: List[Tuple[str, str]] = []
    seen_realpaths: set[str] = set()
    seen_sources: set[str] = set()

    if extra_roots is not None:
        for root in extra_roots:
            if not root:
                continue
            abs_root = os.path.abspath(root)
            if os.path.isfile(abs_root) and abs_root.lower().endswith(".md"):
                _collect_single_file(
                    abs_root,
                    os.path.basename(abs_root),
                    os.path.dirname(abs_root),
                    seen_realpaths,
                    seen_sources,
                    results,
                )
            elif os.path.isdir(abs_root):
                _collect_markdown_under(
                    abs_root, "", seen_realpaths, seen_sources, results
                )
        return results

    pipecatapp_dir, repo_root = _default_dirs()
    env_docs_dir = os.getenv("PIPECAT_DOCS_DIR", "").strip()
    if env_docs_dir:
        _collect_markdown_under(
            env_docs_dir, "docs", seen_realpaths, seen_sources, results
        )

    # Synced runtime docs folder inside container (/opt/pipecatapp/docs)
    _collect_markdown_under(
        os.path.join(pipecatapp_dir, "docs"),
        "docs",
        seen_realpaths,
        seen_sources,
        results,
    )

    # Repository documentation when running from repo checkout
    _collect_markdown_under(
        os.path.join(repo_root, "docs"),
        "docs",
        seen_realpaths,
        seen_sources,
        results,
    )
    _collect_single_file(
        os.path.join(repo_root, "AGENTS.md"),
        "AGENTS.md",
        repo_root,
        seen_realpaths,
        seen_sources,
        results,
    )
    _collect_single_file(
        os.path.join(repo_root, "README.md"),
        "README.md",
        repo_root,
        seen_realpaths,
        seen_sources,
        results,
    )

    # Local pipecatapp markdown docs (.liminal, README, TODO)
    _collect_markdown_under(
        os.path.join(pipecatapp_dir, ".liminal"),
        ".liminal",
        seen_realpaths,
        seen_sources,
        results,
    )
    for local_name in ("README.md", "TODO.md"):
        _collect_single_file(
            os.path.join(pipecatapp_dir, local_name),
            f"pipecatapp/{local_name}",
            pipecatapp_dir,
            seen_realpaths,
            seen_sources,
            results,
        )

    return results


def _split_long_section(text: str, max_chars: int) -> List[str]:
    stripped = text.strip()
    if len(stripped) <= max_chars:
        return [stripped] if stripped else []

    paragraphs = [p.strip() for p in re.split(r"\n\s*\n", stripped) if p.strip()]
    chunks: List[str] = []
    current: List[str] = []
    current_len = 0

    for para in paragraphs:
        para_len = len(para)
        if current and current_len + para_len + 2 > max_chars:
            chunks.append("\n\n".join(current))
            current = []
            current_len = 0
        if para_len > max_chars:
            if current:
                chunks.append("\n\n".join(current))
                current = []
                current_len = 0
            for start in range(0, para_len, max_chars):
                part = para[start : start + max_chars].strip()
                if part:
                    chunks.append(part)
        else:
            current.append(para)
            current_len += para_len + 2

    if current:
        chunks.append("\n\n".join(current))
    return chunks


def chunk_markdown(
    text: str, source: str, max_chars: int = DEFAULT_CHUNK_MAX_CHARS
) -> List[Dict[str, Any]]:
    """Splits Markdown into section chunks while tracking headings and line starts."""
    lines = text.splitlines()
    raw_sections: List[Tuple[str, int, List[str]]] = []
    current_heading = os.path.splitext(os.path.basename(source))[0]
    current_line_start = 1
    buffer: List[str] = []

    for idx, line in enumerate(lines, start=1):
        match = _HEADING_RE.match(line)
        if match:
            if buffer:
                raw_sections.append((current_heading, current_line_start, buffer))
            current_heading = match.group(2).strip()
            current_line_start = idx
            buffer = [line]
        else:
            buffer.append(line)

    if buffer:
        raw_sections.append((current_heading, current_line_start, buffer))

    chunks: List[Dict[str, Any]] = []
    chunk_idx = 0
    for heading, line_start, sec_lines in raw_sections:
        body = "\n".join(sec_lines).strip()
        if len(re.sub(r"\s+", "", body)) < 20:
            continue
        for part in _split_long_section(body, max_chars=max_chars):
            if len(re.sub(r"\s+", "", part)) < 20:
                continue
            chunk_idx += 1
            chunks.append(
                {
                    "id": f"{source}#{chunk_idx}",
                    "source": source,
                    "heading": heading,
                    "line_start": line_start,
                    "content": part,
                }
            )
    return chunks


def tokenize(text: str) -> List[str]:
    """Tokenizes text into lowercase terms plus compound sub-tokens."""
    tokens: List[str] = []
    for raw in _TOKEN_RE.findall(text.lower()):
        cleaned = raw.strip("._:/-")
        if not cleaned:
            continue
        tokens.append(cleaned)
        parts = [p for p in _SPLIT_SUBTOKEN_RE.split(cleaned) if p]
        if len(parts) > 1:
            tokens.extend(parts)
    return tokens


def build_snippet(content: str, query_tokens: Sequence[str], max_len: int = 320) -> str:
    """Extracts a clean excerpt centered around the earliest matching query token."""
    compact = re.sub(r"\s+", " ", content).strip()
    if len(compact) <= max_len:
        return compact

    lower = compact.lower()
    hit_pos = -1
    for tok in query_tokens:
        if len(tok) < 2:
            continue
        pos = lower.find(tok)
        if pos != -1 and (hit_pos == -1 or pos < hit_pos):
            hit_pos = pos

    if hit_pos == -1 or hit_pos < max_len // 2:
        return compact[: max_len - 3].rstrip() + "..."

    start = max(0, hit_pos - max_len // 3)
    end = min(len(compact), start + max_len)
    if end - start < max_len and start > 0:
        start = max(0, end - max_len)
    prefix = "..." if start > 0 else ""
    suffix = "..." if end < len(compact) else ""
    return f"{prefix}{compact[start:end].strip()}{suffix}"


class DocsSearchIndex:
    """In-memory Okapi BM25 index over real cluster Markdown documentation."""

    def __init__(self, extra_roots: Optional[Sequence[str]] = None) -> None:
        self._extra_roots = list(extra_roots) if extra_roots is not None else None
        self._chunks: List[Dict[str, Any]] = []
        self._body_tfs: List[Counter[str]] = []
        self._heading_tokens: List[set[str]] = []
        self._doc_lens: List[int] = []
        self._avgdl: float = 1.0
        self._df: Counter[str] = Counter()
        self._sources: List[str] = []
        self._max_mtime: float = 0.0
        self._last_checked_at: float = 0.0

    def _compute_files_mtime(self, files: Sequence[Tuple[str, str]]) -> float:
        max_mtime = 0.0
        for _, path in files:
            try:
                mt = os.path.getmtime(path)
                if mt > max_mtime:
                    max_mtime = mt
            except OSError:
                continue
        return max_mtime

    def _rebuild(self, files: Sequence[Tuple[str, str]], max_mtime: float) -> None:
        chunks: List[Dict[str, Any]] = []
        body_tfs: List[Counter[str]] = []
        heading_tokens: List[set[str]] = []
        doc_lens: List[int] = []
        df: Counter[str] = Counter()
        sources: List[str] = []

        for source, path in files:
            try:
                with open(path, "r", encoding="utf-8", errors="replace") as fh:
                    text = fh.read()
            except OSError:
                continue
            file_chunks = chunk_markdown(text, source=source)
            if file_chunks:
                sources.append(source)
            for chunk in file_chunks:
                b_tokens = tokenize(chunk["content"])
                if not b_tokens:
                    continue
                h_tokens = set(tokenize(f"{chunk['source']} {chunk['heading']}"))
                tf = Counter(b_tokens)
                chunks.append(chunk)
                body_tfs.append(tf)
                heading_tokens.append(h_tokens)
                doc_lens.append(len(b_tokens))
                for tok in set(b_tokens) | h_tokens:
                    df[tok] += 1

        self._chunks = chunks
        self._body_tfs = body_tfs
        self._heading_tokens = heading_tokens
        self._doc_lens = doc_lens
        self._avgdl = (sum(doc_lens) / len(doc_lens)) if doc_lens else 1.0
        self._df = df
        self._sources = sources
        self._max_mtime = max_mtime

    def ensure_loaded(self, force: bool = False) -> None:
        now = time.monotonic()
        if not force and self._chunks and (now - self._last_checked_at) < INDEX_REFRESH_TTL_SECONDS:
            return
        files = discover_doc_files(self._extra_roots)
        max_mtime = self._compute_files_mtime(files)
        file_sources = [s for s, _ in files]
        if force or not self._chunks or max_mtime > self._max_mtime or set(file_sources) != set(self._sources):
            self._rebuild(files, max_mtime)
        self._last_checked_at = now

    @property
    def chunks(self) -> List[Dict[str, Any]]:
        self.ensure_loaded()
        return self._chunks

    @property
    def sources(self) -> List[str]:
        self.ensure_loaded()
        return list(self._sources)

    def get_samples(self, limit: int = 50) -> List[Dict[str, Any]]:
        self.ensure_loaded()
        safe_limit = max(1, min(limit, 200))
        return [dict(c) for c in self._chunks[:safe_limit]]

    def _score_bm25_raw(self, query: str) -> List[Tuple[float, Dict[str, Any]]]:
        self.ensure_loaded()
        n_docs = len(self._chunks)
        if n_docs == 0:
            return []

        q_tokens = tokenize(query)
        if not q_tokens:
            return []

        unique_q = list(dict.fromkeys(q_tokens))
        filtered_q = [t for t in unique_q if t not in _QUERY_STOPWORDS]
        if filtered_q:
            unique_q = filtered_q
        phrase = re.sub(r"\s+", " ", query.strip().lower())
        k1 = 1.5
        b = 0.75
        avgdl = self._avgdl or 1.0

        scored: List[Tuple[float, Dict[str, Any]]] = []
        for idx, chunk in enumerate(self._chunks):
            tf = self._body_tfs[idx]
            h_toks = self._heading_tokens[idx]
            dl = self._doc_lens[idx]
            raw = 0.0

            for term in unique_q:
                freq = tf.get(term, 0)
                heading_hit = term in h_toks
                if freq == 0 and not heading_hit:
                    continue
                df_val = self._df.get(term, 0)
                idf = math.log(1.0 + (n_docs - df_val + 0.5) / (df_val + 0.5))
                if freq > 0:
                    denom = freq + k1 * (1.0 - b + b * (dl / avgdl))
                    raw += idf * ((freq * (k1 + 1.0)) / denom)
                if heading_hit:
                    raw += idf * 2.0

            if raw <= 0.0:
                continue

            if len(phrase) >= 4:
                haystack = f"{chunk['heading']} {chunk['content']}".lower()
                if phrase in re.sub(r"\s+", " ", haystack):
                    raw += 1.5

            scored.append((raw, chunk))

        scored.sort(key=lambda item: item[0], reverse=True)
        return scored

    def search_bm25(self, query: str, top_k: int = 5) -> List[Dict[str, Any]]:
        safe_k = max(1, min(top_k, 20))
        q_tokens = tokenize(query)
        scored = self._score_bm25_raw(query)
        if not scored:
            return []

        top_raw = scored[0][0]
        results: List[Dict[str, Any]] = []
        for raw, chunk in scored[:safe_k]:
            # Blend saturation with relative-to-top so results stay intuitive in [0, 1]
            rel_norm = raw / top_raw if top_raw > 0 else 0.0
            sat_norm = raw / (raw + 3.0)
            score = round(0.5 * rel_norm + 0.5 * sat_norm, 3)
            results.append(
                {
                    "id": chunk["id"],
                    "source": chunk["source"],
                    "heading": chunk["heading"],
                    "line_start": chunk["line_start"],
                    "score": score,
                    "snippet": build_snippet(chunk["content"], q_tokens),
                    "content": chunk["content"],
                }
            )
        return results


_DEFAULT_INDEX: Optional[DocsSearchIndex] = None
_TERN_HEALTH_CACHE: Dict[str, Any] = {"checked_at": 0.0, "url": None, "online": False}


def get_docs_index() -> DocsSearchIndex:
    global _DEFAULT_INDEX
    if _DEFAULT_INDEX is None:
        _DEFAULT_INDEX = DocsSearchIndex()
    return _DEFAULT_INDEX


def reset_docs_caches() -> None:
    """Resets in-memory index and Ternlight health cache (useful for tests)."""
    global _DEFAULT_INDEX
    _DEFAULT_INDEX = None
    _TERN_HEALTH_CACHE["checked_at"] = 0.0
    _TERN_HEALTH_CACHE["url"] = None
    _TERN_HEALTH_CACHE["online"] = False


async def resolve_ternlight_url() -> Optional[str]:
    """Resolves the Ternlight service URL from env or local Consul health API."""
    env_url = os.getenv("TERNLIGHT_SERVICE_URL", "").strip()
    if env_url:
        return env_url.rstrip("/")

    consul_addr = os.getenv("CONSUL_HTTP_ADDR", "http://127.0.0.1:8500").strip()
    if not consul_addr:
        return None
    if not consul_addr.startswith(("http://", "https://")):
        consul_addr = f"http://{consul_addr}"

    try:
        import httpx

        async with httpx.AsyncClient(timeout=0.8) as client:
            resp = await client.get(
                f"{consul_addr.rstrip('/')}/v1/health/service/ternlight-service",
                params={"passing": "true"},
            )
            if resp.status_code != 200:
                return None
            entries = resp.json()
            if not isinstance(entries, list) or not entries:
                return None
            entry = entries[0]
            service_info = entry.get("Service") or {}
            node_info = entry.get("Node") or {}
            addr = service_info.get("Address") or node_info.get("Address")
            port = service_info.get("Port") or 8000
            if addr:
                return f"http://{addr}:{port}"
    except Exception:
        return None
    return None


async def check_ternlight_service(force: bool = False) -> Tuple[bool, Optional[str]]:
    """Checks whether the Ternlight embedding microservice is genuinely healthy."""
    now = time.monotonic()
    if not force and (now - float(_TERN_HEALTH_CACHE["checked_at"])) < HEALTH_CACHE_TTL_SECONDS:
        return bool(_TERN_HEALTH_CACHE["online"]), _TERN_HEALTH_CACHE["url"]

    url = await resolve_ternlight_url()
    online = False
    if url:
        try:
            import httpx

            async with httpx.AsyncClient(timeout=1.5) as client:
                resp = await client.get(f"{url}/health")
                if resp.status_code == 200:
                    payload = resp.json()
                    if isinstance(payload, dict) and payload.get("engine") == "ternlight":
                        online = True
        except Exception:
            online = False

    _TERN_HEALTH_CACHE["checked_at"] = now
    _TERN_HEALTH_CACHE["url"] = url
    _TERN_HEALTH_CACHE["online"] = online
    return online, url


def _normalize_ternlight_results(
    raw_results: Any,
    candidates: Sequence[Dict[str, Any]],
    query_tokens: Sequence[str],
    top_k: int,
) -> List[Dict[str, Any]]:
    if not isinstance(raw_results, list):
        return []

    by_id = {c["id"]: c for c in candidates}
    by_content = {c["content"]: c for c in candidates}
    normalized: List[Dict[str, Any]] = []
    seen_ids: set[str] = set()

    for rank, item in enumerate(raw_results):
        if len(normalized) >= top_k:
            break
        matched_chunk: Optional[Dict[str, Any]] = None
        score: Optional[float] = None

        if isinstance(item, str):
            matched_chunk = by_content.get(item)
            if matched_chunk is None:
                matched_chunk = {
                    "id": f"ternlight#{rank + 1}",
                    "source": "cluster-docs",
                    "heading": "Match",
                    "line_start": 1,
                    "content": item,
                }
        elif isinstance(item, dict):
            doc_id = item.get("id")
            if isinstance(doc_id, str) and doc_id in by_id:
                matched_chunk = by_id[doc_id]
            elif isinstance(item.get("index"), int) and 0 <= int(item["index"]) < len(candidates):
                matched_chunk = candidates[int(item["index"])]
            else:
                text_val = item.get("content") or item.get("text") or item.get("document")
                if isinstance(text_val, str):
                    matched_chunk = by_content.get(text_val) or {
                        "id": str(doc_id or f"ternlight#{rank + 1}"),
                        "source": str(item.get("source") or "cluster-docs"),
                        "heading": str(item.get("heading") or "Match"),
                        "line_start": int(item.get("line_start") or 1),
                        "content": text_val,
                    }
            raw_score = item.get("score") if item.get("score") is not None else item.get("similarity")
            if isinstance(raw_score, (int, float)):
                score = round(float(raw_score), 3)

        if matched_chunk is None:
            continue
        cid = str(matched_chunk["id"])
        if cid in seen_ids:
            continue
        seen_ids.add(cid)

        if score is None:
            score = round(max(0.1, 1.0 - (rank * 0.1)), 3)

        normalized.append(
            {
                "id": cid,
                "source": matched_chunk["source"],
                "heading": matched_chunk["heading"],
                "line_start": matched_chunk["line_start"],
                "score": score,
                "snippet": build_snippet(matched_chunk["content"], query_tokens),
                "content": matched_chunk["content"],
            }
        )
    return normalized


async def get_docs_status(index: Optional[DocsSearchIndex] = None) -> Dict[str, Any]:
    """Returns real documentation index statistics and active search engine state."""
    idx = index or get_docs_index()
    idx.ensure_loaded()
    online, url = await check_ternlight_service()
    return {
        "indexed_files": len(idx.sources),
        "indexed_sections": len(idx.chunks),
        "sources": idx.sources,
        "ternlight_service_online": online,
        "ternlight_service_url": url if online else None,
        "engine": "ternlight" if online else "bm25-local",
    }


def get_doc_samples(
    limit: int = 50, index: Optional[DocsSearchIndex] = None
) -> List[Dict[str, Any]]:
    """Returns real chunked Markdown documentation sections."""
    idx = index or get_docs_index()
    return idx.get_samples(limit=limit)


async def search_docs(
    query: str,
    top_k: int = 5,
    index: Optional[DocsSearchIndex] = None,
) -> Dict[str, Any]:
    """Searches real cluster documentation via Ternlight when online or local BM25."""
    t0 = time.monotonic()
    idx = index or get_docs_index()
    idx.ensure_loaded()
    safe_k = max(1, min(int(top_k), 20))
    clean_query = query.strip()
    q_tokens = tokenize(clean_query)

    online, url = await check_ternlight_service()
    engine = "bm25-local"
    results: List[Dict[str, Any]] = []

    if online and url and idx.chunks:
        candidates = idx.search_bm25(clean_query, top_k=20)
        if candidates:
            cand_chunks: List[Dict[str, Any]] = [
                {
                    "id": c["id"],
                    "source": c["source"],
                    "heading": c["heading"],
                    "line_start": c["line_start"],
                    "content": c["content"],
                }
                for c in candidates
            ]
        else:
            cand_chunks = idx.chunks[:40]

        payload = {
            "query": clean_query,
            "documents": [
                {
                    "id": c["id"],
                    "source": c["source"],
                    "heading": c["heading"],
                    "content": c["content"],
                }
                for c in cand_chunks
            ],
            "topK": safe_k,
        }
        headers: Dict[str, str] = {"Content-Type": "application/json"}
        api_key = os.getenv("TERNLIGHT_API_KEY", "").strip()
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"

        try:
            import httpx

            async with httpx.AsyncClient(timeout=4.0) as client:
                resp = await client.post(f"{url}/similar", json=payload, headers=headers)
                if resp.status_code == 200:
                    data = resp.json()
                    parsed = _normalize_ternlight_results(
                        data.get("results"), cand_chunks, q_tokens, safe_k
                    )
                    if parsed:
                        results = parsed
                        engine = "ternlight"
        except Exception:
            results = []

    if engine != "ternlight":
        results = idx.search_bm25(clean_query, top_k=safe_k)

    took_ms = round((time.monotonic() - t0) * 1000.0, 2)
    return {
        "query": clean_query,
        "engine": engine,
        "ternlight_service_online": online,
        "indexed_files": len(idx.sources),
        "indexed_sections": len(idx.chunks),
        "took_ms": took_ms,
        "results": results,
    }
