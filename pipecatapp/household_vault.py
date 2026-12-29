"""Single-copy Content-Addressed Household Vault + Multi-View POSIX Projector & Gardener."""

from __future__ import annotations

import hashlib
import json
import mimetypes
import os
import re
import shutil
import sqlite3
import subprocess
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

import httpx

from pipecatapp.federation_profile import (
    FederationMachineProfile,
    OffloadStrategy,
    load_machine_profile,
)

DEFAULT_VAULT_ROOT = os.path.expanduser("~/.local/share/household-vault")
DEFAULT_VIEWS_ROOT = os.path.expanduser("~/HouseholdVault/views")

_EXT_CATEGORY_MAP = {
    ".pdf": "documents",
    ".doc": "documents",
    ".docx": "documents",
    ".odt": "documents",
    ".txt": "notes",
    ".md": "notes",
    ".org": "notes",
    ".epub": "books",
    ".mobi": "books",
    ".azw3": "books",
    ".djvu": "books",
    ".py": "code",
    ".ts": "code",
    ".js": "code",
    ".rs": "code",
    ".go": "code",
    ".yaml": "config",
    ".yml": "config",
    ".json": "config",
    ".toml": "config",
    ".png": "images",
    ".jpg": "images",
    ".jpeg": "images",
    ".webp": "images",
    ".svg": "images",
    ".mp4": "media",
    ".mkv": "media",
    ".mp3": "media",
    ".flac": "media",
    ".zip": "archives",
    ".tar": "archives",
    ".gz": "archives",
    ".xz": "archives",
    ".zst": "archives",
    ".iso": "disk-images",
    ".img": "disk-images",
    ".deb": "packages",
    ".appimage": "packages",
}

_SAFE_SEGMENT_RE = re.compile(r"[^a-zA-Z0-9._ -]+")


def _sanitize_name(value: str, fallback: str = "unknown") -> str:
    cleaned = _SAFE_SEGMENT_RE.sub("_", (value or "").strip()).strip(" ._")
    return cleaned[:80] if cleaned else fallback


def _sha256_file(path: str) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        while True:
            chunk = handle.read(1024 * 1024)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


class HouseholdVault:
    """Single-copy CAS store with SQLite metadata catalog, reversible move journal, and multi-view trees."""

    def __init__(
        self,
        vault_root: str = DEFAULT_VAULT_ROOT,
        views_root: str = DEFAULT_VIEWS_ROOT,
    ):
        self.vault_root = os.path.abspath(os.path.expanduser(vault_root))
        self.views_root = os.path.abspath(os.path.expanduser(views_root))
        self.objects_dir = os.path.join(self.vault_root, "objects")
        self.db_path = os.path.join(self.vault_root, "catalog.sqlite")
        os.makedirs(self.objects_dir, exist_ok=True)
        os.makedirs(self.views_root, exist_ok=True)
        self.conn = sqlite3.connect(self.db_path, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL;")
        self._init_schema()

    def _init_schema(self) -> None:
        cur = self.conn.cursor()
        cur.executescript(
            """
            CREATE TABLE IF NOT EXISTS objects (
                sha256 TEXT PRIMARY KEY,
                size_bytes INTEGER NOT NULL,
                mime_type TEXT NOT NULL,
                category TEXT NOT NULL,
                author TEXT NOT NULL DEFAULT 'unknown',
                title TEXT NOT NULL,
                project TEXT NOT NULL DEFAULT 'general',
                tags TEXT NOT NULL DEFAULT '[]',
                access_count INTEGER NOT NULL DEFAULT 1,
                last_accessed_at REAL NOT NULL,
                local_cache_state TEXT NOT NULL DEFAULT 'cached',
                remote_replicated INTEGER NOT NULL DEFAULT 0,
                created_at REAL NOT NULL
            );
            CREATE TABLE IF NOT EXISTS origins (
                origin_path TEXT PRIMARY KEY,
                sha256 TEXT NOT NULL,
                mtime REAL NOT NULL,
                folder_key TEXT NOT NULL DEFAULT 'manual',
                FOREIGN KEY (sha256) REFERENCES objects(sha256)
            );
            CREATE TABLE IF NOT EXISTS move_journal (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                src_path TEXT NOT NULL,
                dst_path TEXT NOT NULL,
                sha256 TEXT NOT NULL,
                strategy TEXT NOT NULL,
                reverted INTEGER NOT NULL DEFAULT 0,
                created_at REAL NOT NULL
            );
            CREATE TABLE IF NOT EXISTS offload_staging (
                origin_path TEXT PRIMARY KEY,
                sha256 TEXT NOT NULL,
                size_bytes INTEGER NOT NULL,
                category TEXT NOT NULL,
                age_days REAL NOT NULL,
                staged_at REAL NOT NULL
            );
            CREATE TABLE IF NOT EXISTS routed_destinations (
                sha256 TEXT NOT NULL,
                destination TEXT NOT NULL,
                routed_at REAL NOT NULL,
                PRIMARY KEY (sha256, destination)
            );
            CREATE VIRTUAL TABLE IF NOT EXISTS vault_fts USING fts5(
                sha256 UNINDEXED,
                title,
                author,
                project,
                content
            );
            CREATE TABLE IF NOT EXISTS custom_view_dirs (
                vpath TEXT PRIMARY KEY,
                created_at REAL NOT NULL
            );
            """
        )
        self.conn.commit()

    def close(self) -> None:
        self.conn.close()

    def object_path(self, sha256: str) -> str:
        """Returns the local CAS object path for a SHA-256 hash."""
        return os.path.join(self.objects_dir, sha256[:2], sha256)

    def classify_file_metadata(
        self,
        filepath: str,
        use_npu: bool = False,
        npu_url: str = "http://192.168.1.229:52625/v1",
        npu_model: str = "qwen3.5:2b",
    ) -> Dict[str, Any]:
        """Classifies category, author, title, project, and tags via fast rules (and optional Strix NPU)."""
        p = Path(filepath)
        ext = p.suffix.lower()
        stem = p.stem
        category = _EXT_CATEGORY_MAP.get(ext, "other")
        mime_type, _ = mimetypes.guess_type(filepath)
        mime_type = mime_type or "application/octet-stream"

        author = "unknown"
        title = stem
        if " - " in stem:
            parts = stem.split(" - ", 1)
            if len(parts[0].strip()) >= 2 and len(parts[1].strip()) >= 2:
                author = parts[0].strip()
                title = parts[1].strip()

        lower_name = p.name.lower()
        tags: List[str] = []
        if any(k in lower_name for k in ("receipt", "invoice", "bill", "tax")):
            category = "receipts"
            tags.append("paperless_candidate")
        elif any(k in lower_name for k in ("manual", "datasheet", "warranty", "schematic")):
            category = "manuals"
            tags.extend(["paperless_candidate", "homebox_candidate"])

        project = "general"
        parts_lower = [part for part in p.parts if part not in ("/", "home")]
        if "Projects" in p.parts:
            idx = p.parts.index("Projects")
            if idx + 1 < len(p.parts) - 1:
                project = p.parts[idx + 1]
        elif "mindforger-repository" in parts_lower:
            project = "mindforger"
            category = "notes"

        if use_npu and category in ("documents", "notes", "books", "other"):
            try:
                prompt = (
                    f"Filename: {p.name}\nParent: {p.parent.name}\n"
                    'Reply ONLY JSON: {"category":"books|receipts|manuals|notes|documents|other","author":"...","project":"..."}'
                )
                with httpx.Client(timeout=2.5) as client:
                    resp = client.post(
                        f"{npu_url.rstrip('/')}/chat/completions",
                        json={
                            "model": npu_model,
                            "messages": [{"role": "user", "content": prompt}],
                            "max_tokens": 96,
                        },
                    )
                    if resp.status_code == 200:
                        content = resp.json()["choices"][0]["message"]["content"]
                        parsed = json.loads(content)
                        if isinstance(parsed, dict):
                            category = str(parsed.get("category") or category)
                            author = str(parsed.get("author") or author)
                            project = str(parsed.get("project") or project)
            except Exception:
                pass

        return {
            "mime_type": mime_type,
            "category": _sanitize_name(category, "other").lower(),
            "author": _sanitize_name(author, "unknown"),
            "title": _sanitize_name(title, stem),
            "project": _sanitize_name(project, "general"),
            "tags": sorted(set(tags)),
        }

    def ingest_file(
        self,
        filepath: str,
        folder_key: str = "manual",
        copy_to_cas: bool = True,
        use_npu: bool = False,
    ) -> Dict[str, Any]:
        """Ingests a single file into the CAS object store (deduplicated by SHA-256)."""
        real_path = os.path.realpath(filepath)
        st = os.stat(real_path)
        sha256 = _sha256_file(real_path)
        obj_path = self.object_path(sha256)
        deduplicated = os.path.exists(obj_path)

        if copy_to_cas and not deduplicated:
            os.makedirs(os.path.dirname(obj_path), exist_ok=True)
            tmp_obj = f"{obj_path}.tmp.{os.getpid()}"
            shutil.copy2(real_path, tmp_obj)
            os.replace(tmp_obj, obj_path)

        meta = self.classify_file_metadata(real_path, use_npu=use_npu)
        now = time.time()
        cur = self.conn.cursor()
        cur.execute(
            """
            INSERT INTO objects (sha256, size_bytes, mime_type, category, author, title, project, tags, access_count, last_accessed_at, local_cache_state, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?, ?)
            ON CONFLICT(sha256) DO UPDATE SET
                access_count = objects.access_count + 1,
                last_accessed_at = excluded.last_accessed_at
            """,
            (
                sha256,
                st.st_size,
                meta["mime_type"],
                meta["category"],
                meta["author"],
                meta["title"],
                meta["project"],
                json.dumps(meta["tags"]),
                now,
                "cached" if os.path.exists(obj_path) else "metadata_only",
                now,
            ),
        )
        cur.execute(
            """
            INSERT INTO origins (origin_path, sha256, mtime, folder_key)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(origin_path) DO UPDATE SET
                sha256 = excluded.sha256,
                mtime = excluded.mtime,
                folder_key = excluded.folder_key
            """,
            (real_path, sha256, st.st_mtime, folder_key),
        )
        if st.st_size <= 524288 and Path(real_path).suffix.lower() in (".md", ".txt", ".org", ".py", ".yaml", ".yml", ".json", ".toml", ".rst"):
            try:
                from pipecatapp.security import _redact_cached

                with open(real_path, "r", encoding="utf-8", errors="ignore") as th:
                    raw_text = th.read(65536)
                redacted_body = _redact_cached(raw_text)
                cur.execute("DELETE FROM vault_fts WHERE sha256 = ?", (sha256,))
                cur.execute(
                    "INSERT INTO vault_fts (sha256, title, author, project, content) VALUES (?, ?, ?, ?, ?)",
                    (sha256, meta["title"], meta["author"], meta["project"], redacted_body),
                )
            except Exception:
                pass
        self.conn.commit()
        return {
            "sha256": sha256,
            "origin_path": real_path,
            "size_bytes": st.st_size,
            "deduplicated": deduplicated,
            **meta,
        }

    def scan_directory(
        self,
        directory: str,
        folder_key: str = "manual",
        exclude_globs: Optional[List[str]] = None,
        copy_to_cas: bool = True,
        max_files: int = 5000,
    ) -> Dict[str, Any]:
        """Walks a directory safely and ingests files into the single-copy CAS."""
        root_dir = os.path.realpath(os.path.expanduser(directory))
        excludes = set(
            exclude_globs
            or [".git", ".venv", "venv", "node_modules", "__pycache__", ".cache", "target", "build", "dist"]
        )
        scanned = 0
        deduped = 0
        total_bytes = 0
        for cur_root, dirnames, filenames in os.walk(root_dir):
            dirnames[:] = [d for d in dirnames if d not in excludes and not d.startswith(".")]
            for fname in filenames:
                if fname.startswith("."):
                    continue
                if scanned >= max_files:
                    break
                fpath = os.path.join(cur_root, fname)
                if os.path.islink(fpath) or not os.path.isfile(fpath):
                    continue
                res = self.ingest_file(fpath, folder_key=folder_key, copy_to_cas=copy_to_cas)
                scanned += 1
                total_bytes += res["size_bytes"]
                if res["deduplicated"]:
                    deduped += 1
            if scanned >= max_files:
                break
        return {
            "directory": root_dir,
            "scanned": scanned,
            "deduplicated": deduped,
            "total_bytes": total_bytes,
        }

    def materialize_views(self, views_root: Optional[str] = None) -> Dict[str, int]:
        """Projects multi-view POSIX symlink trees from the single CAS store without duplicating files."""
        root = os.path.abspath(os.path.expanduser(views_root or self.views_root))
        view_names = ("by-category", "books-by-author", "app-library", "by-project", "by-usage")
        for vname in view_names:
            vdir = os.path.join(root, vname)
            if os.path.exists(vdir):
                shutil.rmtree(vdir)
            os.makedirs(vdir, exist_ok=True)

        cur = self.conn.cursor()
        rows = cur.execute(
            """
            SELECT o.sha256, o.category, o.author, o.title, o.project, o.access_count,
                   MIN(orig.origin_path) AS sample_origin
            FROM objects o
            LEFT JOIN origins orig ON orig.sha256 = o.sha256
            GROUP BY o.sha256
            """
        ).fetchall()

        counts = {v: 0 for v in view_names}
        for row in rows:
            sha = row["sha256"]
            cas_obj = self.object_path(sha)
            target = cas_obj if os.path.exists(cas_obj) else (row["sample_origin"] or "")
            if not target or not os.path.exists(target):
                continue
            ext = Path(row["sample_origin"] or "").suffix
            filename = f"{_sanitize_name(row['title'], sha[:12])}{ext}"

            def _link(rel_parts: List[str], view_key: str) -> None:
                dest_dir = os.path.join(root, view_key, *rel_parts)
                os.makedirs(dest_dir, exist_ok=True)
                dest_file = os.path.join(dest_dir, filename)
                if os.path.lexists(dest_file):
                    dest_file = os.path.join(dest_dir, f"{_sanitize_name(row['title'])}_{sha[:6]}{ext}")
                os.symlink(target, dest_file)
                counts[view_key] += 1

            _link([row["category"]], "by-category")
            _link([row["project"], row["category"]], "by-project")
            usage_bucket = "hot" if row["access_count"] >= 3 else "warm"
            _link([usage_bucket], "by-usage")
            if row["category"] == "books" or row["author"] != "unknown":
                _link([row["author"]], "books-by-author")
                _link(["Calibre_Import", row["author"]], "app-library")
            else:
                _link([row["category"]], "app-library")
        return counts

    def query(self, search_text: str = "", category: Optional[str] = None, limit: int = 50) -> List[Dict[str, Any]]:
        """Searches indexed household objects by title, author, project, or origin path."""
        cur = self.conn.cursor()
        clauses = []
        params: List[Any] = []
        if category:
            clauses.append("o.category = ?")
            params.append(category)
        if search_text.strip():
            like = f"%{search_text.strip()}%"
            clauses.append("(o.title LIKE ? OR o.author LIKE ? OR o.project LIKE ? OR orig.origin_path LIKE ?)")
            params.extend([like, like, like, like])
        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        sql = f"""
            SELECT o.sha256, o.size_bytes, o.category, o.author, o.title, o.project, o.local_cache_state,
                   o.remote_replicated, GROUP_CONCAT(orig.origin_path, '|') AS origins
            FROM objects o
            LEFT JOIN origins orig ON orig.sha256 = o.sha256
            {where_sql}
            GROUP BY o.sha256
            ORDER BY o.last_accessed_at DESC
            LIMIT ?
        """
        params.append(limit)
        return [dict(r) for r in cur.execute(sql, params).fetchall()]

    def sync_objects_to_remote(self, ssh_target: str, remote_dir: str) -> Dict[str, Any]:
        """Replicates CAS objects to the cluster SeaweedFS household directory via rsync over SSH."""
        remote_objects = f"{remote_dir.rstrip('/')}/objects/"
        subprocess.run(
            ["ssh", "-o", "BatchMode=yes", ssh_target, f"mkdir -p '{remote_objects}'"],
            check=True,
            capture_output=True,
            text=True,
        )
        res = subprocess.run(
            ["rsync", "-az", f"{self.objects_dir}/", f"{ssh_target}:{remote_objects}"],
            capture_output=True,
            text=True,
            check=True,
        )
        cur = self.conn.cursor()
        cur.execute("UPDATE objects SET remote_replicated = 1 WHERE local_cache_state = 'cached'")
        self.conn.commit()
        return {"remote": f"{ssh_target}:{remote_objects}", "returncode": res.returncode}

    def offload_aged_files(
        self,
        folder_key: str,
        strategy: OffloadStrategy,
        min_age_days: int = 14,
        min_size_mb: int = 100,
        archive_dir: Optional[str] = None,
        require_remote_replicated: bool = True,
        dry_run: bool = False,
    ) -> List[Dict[str, Any]]:
        """Safely offloads aged/large files according to per-folder strategy with move_journal undo."""
        now = time.time()
        cutoff = now - (min_age_days * 86400)
        min_bytes = min_size_mb * 1024 * 1024
        arch_root = os.path.abspath(
            os.path.expanduser(archive_dir or os.path.join(os.path.dirname(self.views_root), "Archive", folder_key))
        )
        cur = self.conn.cursor()
        rows = cur.execute(
            """
            SELECT orig.origin_path, orig.mtime, o.sha256, o.size_bytes, o.category, o.remote_replicated
            FROM origins orig
            JOIN objects o ON o.sha256 = orig.sha256
            WHERE orig.folder_key = ?
            """,
            (folder_key,),
        ).fetchall()

        actions: List[Dict[str, Any]] = []
        for row in rows:
            origin = row["origin_path"]
            if not os.path.isfile(origin) or os.path.islink(origin):
                continue
            if require_remote_replicated and not row["remote_replicated"]:
                continue
            if row["mtime"] > cutoff or row["size_bytes"] < min_bytes:
                continue

            age_days = round((now - row["mtime"]) / 86400.0, 1)
            if strategy == OffloadStrategy.APPROVAL_DIGEST or dry_run:
                if not dry_run:
                    cur.execute(
                        """
                        INSERT OR REPLACE INTO offload_staging (origin_path, sha256, size_bytes, category, age_days, staged_at)
                        VALUES (?, ?, ?, ?, ?, ?)
                        """,
                        (origin, row["sha256"], row["size_bytes"], row["category"], age_days, now),
                    )
                actions.append(
                    {
                        "action": "staged",
                        "origin_path": origin,
                        "size_bytes": row["size_bytes"],
                        "category": row["category"],
                        "age_days": age_days,
                    }
                )
                continue

            dst_path = os.path.join(arch_root, row["category"], os.path.basename(origin))
            os.makedirs(os.path.dirname(dst_path), exist_ok=True)
            shutil.move(origin, dst_path)
            if strategy == OffloadStrategy.SYMLINK_STUB:
                os.symlink(dst_path, origin)

            cur.execute(
                """
                INSERT INTO move_journal (src_path, dst_path, sha256, strategy, reverted, created_at)
                VALUES (?, ?, ?, ?, 0, ?)
                """,
                (origin, dst_path, row["sha256"], strategy.value, now),
            )
            actions.append(
                {
                    "action": strategy.value,
                    "journal_id": cur.lastrowid,
                    "src_path": origin,
                    "dst_path": dst_path,
                    "size_bytes": row["size_bytes"],
                }
            )
        self.conn.commit()
        return actions

    def undo_move(self, journal_id: int) -> Dict[str, Any]:
        """Reverses a recorded move_journal entry cleanly."""
        cur = self.conn.cursor()
        row = cur.execute(
            "SELECT id, src_path, dst_path, strategy, reverted FROM move_journal WHERE id = ?",
            (journal_id,),
        ).fetchone()
        if not row:
            raise ValueError(f"Journal entry {journal_id} not found")
        if row["reverted"]:
            return {"reverted": True, "already_reverted": True, "src_path": row["src_path"]}

        src_path = row["src_path"]
        dst_path = row["dst_path"]
        if os.path.islink(src_path):
            os.unlink(src_path)
        os.makedirs(os.path.dirname(src_path), exist_ok=True)
        shutil.move(dst_path, src_path)
        cur.execute("UPDATE move_journal SET reverted = 1 WHERE id = ?", (journal_id,))
        self.conn.commit()
        return {"reverted": True, "journal_id": journal_id, "src_path": src_path}

    def record_access(self, sha256: str) -> None:
        """Increments access_count and updates last_accessed_at for a CAS object."""
        cur = self.conn.cursor()
        cur.execute(
            "UPDATE objects SET access_count = access_count + 1, last_accessed_at = ? WHERE sha256 = ?",
            (time.time(), sha256),
        )
        self.conn.commit()

    def stage_offload_candidates(
        self,
        folder_key: str = "downloads",
        min_age_days: int = 14,
        min_size_mb: int = 100,
    ) -> List[Dict[str, Any]]:
        """Stages aged/large files into offload_staging without touching or moving any local file."""
        now = time.time()
        cutoff = now - (min_age_days * 86400)
        min_bytes = min_size_mb * 1024 * 1024
        cur = self.conn.cursor()
        rows = cur.execute(
            """
            SELECT orig.origin_path, orig.mtime, o.sha256, o.size_bytes, o.category
            FROM origins orig
            JOIN objects o ON o.sha256 = orig.sha256
            WHERE orig.folder_key = ?
            """,
            (folder_key,),
        ).fetchall()

        staged: List[Dict[str, Any]] = []
        for row in rows:
            origin = row["origin_path"]
            if not os.path.isfile(origin) or os.path.islink(origin):
                continue
            if row["mtime"] > cutoff or row["size_bytes"] < min_bytes:
                continue
            age_days = round((now - row["mtime"]) / 86400.0, 1)
            cur.execute(
                """
                INSERT OR REPLACE INTO offload_staging (origin_path, sha256, size_bytes, category, age_days, staged_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (origin, row["sha256"], row["size_bytes"], row["category"], age_days, now),
            )
            staged.append(
                {
                    "origin_path": origin,
                    "sha256": row["sha256"],
                    "size_bytes": row["size_bytes"],
                    "category": row["category"],
                    "age_days": age_days,
                }
            )
        self.conn.commit()
        staged.sort(key=lambda x: x["size_bytes"], reverse=True)
        return staged

    def list_staged_offloads(self, limit: int = 50) -> List[Dict[str, Any]]:
        """Lists staged offload candidates ordered by reclaimable size descending."""
        cur = self.conn.cursor()
        rows = cur.execute(
            "SELECT origin_path, sha256, size_bytes, category, age_days, staged_at FROM offload_staging ORDER BY size_bytes DESC LIMIT ?",
            (limit,),
        ).fetchall()
        return [dict(r) for r in rows]

    def apply_staged_offload(
        self,
        origin_path: Optional[str] = None,
        strategy: OffloadStrategy = OffloadStrategy.SYMLINK_STUB,
        ssh_target: Optional[str] = None,
        remote_dir: Optional[str] = None,
        archive_dir: Optional[str] = None,
        max_count: int = 10,
    ) -> List[Dict[str, Any]]:
        """Ingests, replicates, SHA-256 verifies on SeaweedFS, and applies reversible offload."""
        if strategy == OffloadStrategy.APPROVAL_DIGEST:
            return []
        cur = self.conn.cursor()
        if origin_path:
            rows = cur.execute(
                "SELECT origin_path, sha256, size_bytes, category FROM offload_staging WHERE origin_path = ?",
                (os.path.realpath(origin_path),),
            ).fetchall()
        else:
            rows = cur.execute(
                "SELECT origin_path, sha256, size_bytes, category FROM offload_staging ORDER BY size_bytes DESC LIMIT ?",
                (max_count,),
            ).fetchall()

        arch_root = os.path.abspath(os.path.expanduser(archive_dir or os.path.join(os.path.dirname(self.views_root), "Archive", "downloads")))
        results: List[Dict[str, Any]] = []
        now = time.time()

        for row in rows:
            src = row["origin_path"]
            if not os.path.isfile(src) or os.path.islink(src):
                continue
            ing = self.ingest_file(src, folder_key="downloads", copy_to_cas=True)
            sha = ing["sha256"]
            cas_obj = self.object_path(sha)

            if ssh_target and remote_dir:
                remote_obj = f"{remote_dir.rstrip('/')}/objects/{sha[:2]}/{sha}"
                subprocess.run(["ssh", "-o", "BatchMode=yes", ssh_target, f"mkdir -p '{os.path.dirname(remote_obj)}'"], check=True, capture_output=True, text=True)
                subprocess.run(["rsync", "-az", cas_obj, f"{ssh_target}:{remote_obj}"], check=True, capture_output=True, text=True)
                chk = subprocess.run(["ssh", "-o", "BatchMode=yes", ssh_target, f"sha256sum '{remote_obj}'"], check=True, capture_output=True, text=True)
                if sha not in chk.stdout:
                    raise RuntimeError(f"Remote SHA-256 verification failed for {remote_obj}")
                cur.execute("UPDATE objects SET remote_replicated = 1 WHERE sha256 = ?", (sha,))

            dst = os.path.join(arch_root, row["category"], os.path.basename(src))
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            shutil.move(src, dst)
            if strategy == OffloadStrategy.SYMLINK_STUB:
                os.symlink(dst, src)

            cur.execute(
                "INSERT INTO move_journal (src_path, dst_path, sha256, strategy, reverted, created_at) VALUES (?, ?, ?, ?, 0, ?)",
                (src, dst, sha, strategy.value, now),
            )
            jid = cur.lastrowid
            cur.execute("DELETE FROM offload_staging WHERE origin_path = ?", (src,))
            results.append({"journal_id": jid, "src_path": src, "dst_path": dst, "sha256": sha, "strategy": strategy.value})

        self.conn.commit()
        return results

    def search_content(self, query: str, limit: int = 15) -> List[Dict[str, Any]]:
        """Full-text search across indexed notes, docs, and code using SQLite FTS5."""
        tokens = [re.sub(r'[^a-zA-Z0-9_-]+', '', t) for t in (query or "").split()]
        tokens = [t for t in tokens if t]
        if not tokens:
            return []
        fts_query = " AND ".join(f'"{t}"' for t in tokens)
        cur = self.conn.cursor()
        rows = cur.execute(
            """
            SELECT vault_fts.sha256, vault_fts.title, vault_fts.author, vault_fts.project,
                   snippet(vault_fts, 4, '[', ']', '...', 16) AS snippet,
                   o.category,
                   (SELECT MIN(orig.origin_path) FROM origins orig WHERE orig.sha256 = vault_fts.sha256) AS origin_path
            FROM vault_fts
            JOIN objects o ON o.sha256 = vault_fts.sha256
            WHERE vault_fts MATCH ?
            LIMIT ?
            """,
            (fts_query, limit),
        ).fetchall()
        return [dict(r) for r in rows]

    def route_paperless_candidates(
        self,
        ssh_target: Optional[str] = None,
        consume_dir: str = "/mnt/seaweedfs/paperless_consume",
        local_consume_dir: Optional[str] = None,
        dry_run: bool = False,
    ) -> List[Dict[str, Any]]:
        """Idempotently routes receipt/manual/invoice files to Paperless consume."""
        cur = self.conn.cursor()
        rows = cur.execute(
            """
            SELECT o.sha256, o.title, o.tags, MIN(orig.origin_path) AS origin_path
            FROM objects o
            JOIN origins orig ON orig.sha256 = o.sha256
            WHERE o.tags LIKE '%paperless_candidate%'
              AND o.sha256 NOT IN (SELECT sha256 FROM routed_destinations WHERE destination = 'paperless')
            GROUP BY o.sha256
            """
        ).fetchall()

        routed: List[Dict[str, Any]] = []
        now = time.time()
        for row in rows:
            src = row["origin_path"]
            if not src or not os.path.isfile(src):
                continue
            if not dry_run:
                if local_consume_dir:
                    os.makedirs(local_consume_dir, exist_ok=True)
                    shutil.copy2(src, os.path.join(local_consume_dir, os.path.basename(src)))
                elif ssh_target:
                    subprocess.run(["rsync", "-az", src, f"{ssh_target}:{consume_dir.rstrip('/')}/"], check=True, capture_output=True, text=True)
                cur.execute(
                    "INSERT OR IGNORE INTO routed_destinations (sha256, destination, routed_at) VALUES (?, 'paperless', ?)",
                    (row["sha256"], now),
                )
            routed.append({"sha256": row["sha256"], "origin_path": src, "dry_run": dry_run})
        if not dry_run:
            self.conn.commit()
        return routed

    def update_object_metadata(
        self,
        sha256: str,
        category: Optional[str] = None,
        author: Optional[str] = None,
        project: Optional[str] = None,
        title: Optional[str] = None,
    ) -> bool:
        """Updates metadata for a single CAS object across objects and vault_fts."""
        fields: List[str] = []
        vals: List[Any] = []
        if category is not None:
            fields.append("category = ?")
            vals.append(_sanitize_name(category, "other").lower())
        if author is not None:
            fields.append("author = ?")
            vals.append(_sanitize_name(author, "unknown"))
        if project is not None:
            fields.append("project = ?")
            vals.append(_sanitize_name(project, "general"))
        if title is not None:
            fields.append("title = ?")
            vals.append(_sanitize_name(title, sha256[:12]))
        if not fields:
            return False
        cur = self.conn.cursor()
        vals.append(sha256)
        cur.execute(f"UPDATE objects SET {', '.join(fields)} WHERE sha256 = ?", vals)
        if cur.rowcount:
            row = cur.execute("SELECT title, author, project FROM objects WHERE sha256 = ?", (sha256,)).fetchone()
            if row:
                cur.execute(
                    "UPDATE vault_fts SET title = ?, author = ?, project = ? WHERE sha256 = ?",
                    (row["title"], row["author"], row["project"], sha256),
                )
        self.conn.commit()
        return cur.rowcount > 0

    def export_catalog_snapshot(self, machine_id: str, max_objects: int = 1000) -> Dict[str, Any]:
        """Exports a compact JSON snapshot of this machine's catalog for cluster sharing."""
        cur = self.conn.cursor()
        objs = cur.execute(
            """
            SELECT o.sha256, o.size_bytes, o.mime_type, o.category, o.author, o.title, o.project,
                   o.remote_replicated, o.last_accessed_at,
                   (SELECT MIN(orig.origin_path) FROM origins orig WHERE orig.sha256 = o.sha256) AS origin_path
            FROM objects o
            ORDER BY o.last_accessed_at DESC
            LIMIT ?
            """,
            (max_objects,),
        ).fetchall()
        fts_rows = cur.execute(
            "SELECT sha256, substr(content, 1, 240) AS snippet FROM vault_fts LIMIT ?",
            (max_objects,),
        ).fetchall()
        fts_map = {r["sha256"]: r["snippet"] for r in fts_rows}
        obj_list = []
        for r in objs:
            d = dict(r)
            if r["sha256"] in fts_map:
                d["snippet"] = fts_map[r["sha256"]]
            obj_list.append(d)
        recent_moves = [
            dict(r)
            for r in cur.execute(
                "SELECT id, src_path, dst_path, sha256, strategy, reverted, created_at FROM move_journal ORDER BY id DESC LIMIT 20"
            ).fetchall()
        ]
        return {
            "machine_id": machine_id,
            "exported_at": datetime.now(timezone.utc).isoformat(),
            "summary": self.get_summary(),
            "objects": obj_list,
            "staged_offloads": self.list_staged_offloads(limit=100),
            "recent_moves": recent_moves,
        }

    def get_summary(self) -> Dict[str, Any]:
        """Returns compact statistics across CAS objects, categories, and staged offloads."""
        cur = self.conn.cursor()
        totals = cur.execute(
            "SELECT COUNT(*) AS objects, COALESCE(SUM(size_bytes), 0) AS unique_bytes, "
            "COALESCE(SUM(CASE WHEN remote_replicated = 1 THEN 1 ELSE 0 END), 0) AS replicated_objects "
            "FROM objects"
        ).fetchone()
        origin_count = cur.execute("SELECT COUNT(*) AS c FROM origins").fetchone()["c"]
        staged = cur.execute(
            "SELECT COUNT(*) AS c, COALESCE(SUM(size_bytes), 0) AS bytes FROM offload_staging"
        ).fetchone()
        cats = cur.execute(
            "SELECT category, COUNT(*) AS count, COALESCE(SUM(size_bytes), 0) AS bytes "
            "FROM objects GROUP BY category ORDER BY count DESC"
        ).fetchall()
        return {
            "vault_root": self.vault_root,
            "views_root": self.views_root,
            "unique_objects": totals["objects"],
            "origin_paths": origin_count,
            "unique_bytes": totals["unique_bytes"],
            "replicated_objects": totals["replicated_objects"],
            "staged_offloads": staged["c"],
            "staged_offload_bytes": staged["bytes"],
            "categories": [dict(r) for r in cats],
        }


class ClusterVaultRegistry:
    """Cluster-side registry merging HouseholdVault snapshots and offload intents across machines."""

    def __init__(self, state_dir: Optional[str] = None):
        base = state_dir or os.getenv("HOUSEHOLD_CATALOG_DIR") or os.path.join(
            os.path.dirname(os.path.abspath(__file__)), "household_catalog"
        )
        self.state_dir = os.path.abspath(os.path.expanduser(base))
        self.intents_path = os.path.join(self.state_dir, "offload_intents.json")
        os.makedirs(self.state_dir, exist_ok=True)

    def _snapshot_path(self, machine_id: str) -> str:
        safe_id = _sanitize_name(machine_id, "unknown")
        return os.path.join(self.state_dir, f"{safe_id}.json")

    def upsert_machine_snapshot(self, snapshot: Dict[str, Any]) -> Dict[str, Any]:
        machine_id = str(snapshot.get("machine_id") or "").strip()
        if not machine_id:
            raise ValueError("machine_id is required")
        path = self._snapshot_path(machine_id)
        tmp = f"{path}.tmp"
        with open(tmp, "w", encoding="utf-8") as handle:
            json.dump(snapshot, handle)
        os.replace(tmp, path)
        return {"ok": True, "machine_id": machine_id, "objects": len(snapshot.get("objects") or [])}

    def list_snapshots(self) -> List[Dict[str, Any]]:
        snaps: List[Dict[str, Any]] = []
        if not os.path.isdir(self.state_dir):
            return snaps
        for fname in sorted(os.listdir(self.state_dir)):
            if not fname.endswith(".json") or fname == "offload_intents.json":
                continue
            try:
                with open(os.path.join(self.state_dir, fname), "r", encoding="utf-8") as handle:
                    data = json.load(handle)
                if isinstance(data, dict) and data.get("machine_id"):
                    snaps.append(data)
            except Exception:
                continue
        return snaps

    def get_merged_summary(self) -> Dict[str, Any]:
        snaps = self.list_snapshots()
        seen_sha: Dict[str, Dict[str, Any]] = {}
        origin_count = 0
        staged_all: List[Dict[str, Any]] = []
        recent_moves: List[Dict[str, Any]] = []
        machines: List[str] = []

        for s in snaps:
            mid = str(s.get("machine_id"))
            machines.append(mid)
            origin_count += int((s.get("summary") or {}).get("origin_paths", 0))
            for obj in s.get("objects") or []:
                sha = obj.get("sha256")
                if sha and sha not in seen_sha:
                    seen_sha[sha] = obj
            for st in s.get("staged_offloads") or []:
                item = dict(st)
                item["machine_id"] = mid
                staged_all.append(item)
            for mv in s.get("recent_moves") or []:
                item = dict(mv)
                item["machine_id"] = mid
                recent_moves.append(item)

        cat_counts: Dict[str, Dict[str, Any]] = {}
        total_bytes = 0
        replicated = 0
        for obj in seen_sha.values():
            sz = int(obj.get("size_bytes") or 0)
            total_bytes += sz
            if obj.get("remote_replicated"):
                replicated += 1
            cat = str(obj.get("category") or "other")
            entry = cat_counts.setdefault(cat, {"category": cat, "count": 0, "bytes": 0})
            entry["count"] += 1
            entry["bytes"] += sz

        staged_all.sort(key=lambda x: int(x.get("size_bytes") or 0), reverse=True)
        return {
            "machines": machines,
            "unique_objects": len(seen_sha),
            "origin_paths": origin_count,
            "unique_bytes": total_bytes,
            "replicated_objects": replicated,
            "staged_offloads": len(staged_all),
            "staged_offload_bytes": sum(int(x.get("size_bytes") or 0) for x in staged_all),
            "staged_items": staged_all[:30],
            "recent_moves": recent_moves[:15],
            "categories": sorted(cat_counts.values(), key=lambda x: x["count"], reverse=True),
        }

    def search_merged_catalog(self, query: str = "", category: Optional[str] = None, limit: int = 40) -> List[Dict[str, Any]]:
        q = (query or "").strip().lower()
        results: List[Dict[str, Any]] = []
        for s in self.list_snapshots():
            mid = s.get("machine_id")
            for obj in s.get("objects") or []:
                if category and obj.get("category") != category:
                    continue
                hay = " ".join(
                    str(obj.get(k) or "") for k in ("title", "author", "project", "category", "origin_path", "snippet")
                ).lower()
                if not q or all(tok in hay for tok in q.split()):
                    item = dict(obj)
                    item["machine_id"] = mid
                    results.append(item)
                    if len(results) >= limit:
                        return results
        return results

    def _load_intents(self) -> List[Dict[str, Any]]:
        if not os.path.isfile(self.intents_path):
            return []
        try:
            with open(self.intents_path, "r", encoding="utf-8") as handle:
                data = json.load(handle)
            return data if isinstance(data, list) else []
        except Exception:
            return []

    def _save_intents(self, intents: List[Dict[str, Any]]) -> None:
        tmp = f"{self.intents_path}.tmp"
        with open(tmp, "w", encoding="utf-8") as handle:
            json.dump(intents, handle, indent=2)
        os.replace(tmp, self.intents_path)

    def queue_offload_intent(
        self,
        machine_id: str,
        origin_path: str = "",
        action: str = "offload",
        strategy: str = "symlink_stub",
        journal_id: Optional[int] = None,
    ) -> Dict[str, Any]:
        intents = self._load_intents()
        item = {
            "intent_id": f"off-{int(time.time() * 1000)}",
            "machine_id": machine_id,
            "action": action,
            "origin_path": origin_path,
            "strategy": strategy,
            "journal_id": journal_id,
            "created_at": datetime.now(timezone.utc).isoformat(),
        }
        intents.append(item)
        self._save_intents(intents)
        return item

    def pop_pending_intents(self, machine_id: str, consume: bool = True) -> List[Dict[str, Any]]:
        intents = self._load_intents()
        matched = [i for i in intents if i.get("machine_id") == machine_id]
        if consume and matched:
            remaining = [i for i in intents if i.get("machine_id") != machine_id]
            self._save_intents(remaining)
        return matched


def sync_profile_folders(
    profile: Optional[FederationMachineProfile] = None,
    vault: Optional[HouseholdVault] = None,
    dry_run: bool = False,
) -> Dict[str, Any]:
    """Runs a non-destructive scan + multi-view materialization over configured folders."""
    prof = profile or load_machine_profile()
    v = vault or HouseholdVault()
    scan_results = {}
    for key, policy in prof.folders.items():
        if policy.sync_mode.value == "off" or not os.path.isdir(policy.path):
            continue
        scan_results[key] = v.scan_directory(
            policy.path,
            folder_key=key,
            exclude_globs=policy.exclude_globs,
            copy_to_cas=(not dry_run),
        )
    views = v.materialize_views()
    return {"scans": scan_results, "views": views, "summary": v.get_summary()}
