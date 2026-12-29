"""Writable Multi-View POSIX FUSE filesystem backed by HouseholdVault CAS.

File contents remain immutable CAS blobs, while `mkdir`, `rmdir`, and `mv`
(`rename`) re-tag category/author/project/title metadata across all views
instantly with zero duplicate copies.
"""

from __future__ import annotations

import errno
import os
import stat
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

from pipecatapp.household_vault import HouseholdVault, _sanitize_name

try:
    from mfusepy import FUSE, FuseOSError, Operations
except ImportError:
    try:
        from fuse import FUSE, FuseOSError, Operations  # type: ignore[no-redef]
    except ImportError:
        FUSE = None  # type: ignore[assignment]
        Operations = object  # type: ignore[assignment]

        class FuseOSError(OSError):  # type: ignore[no-redef]
            pass


def parse_virtual_destination(dst_vpath: str) -> Dict[str, Optional[str]]:
    """Maps a virtual destination path to HouseholdVault metadata updates."""
    parts = [p for p in dst_vpath.strip("/").split("/") if p]
    if len(parts) < 2:
        raise ValueError(f"Invalid virtual target path: {dst_vpath}")

    root = parts[0]
    filename = parts[-1]
    new_title = Path(filename).stem
    updates: Dict[str, Optional[str]] = {"title": new_title, "category": None, "author": None, "project": None}

    if root == "by-category" and len(parts) >= 3:
        updates["category"] = parts[1]
    elif root == "books-by-author" and len(parts) >= 3:
        updates["author"] = parts[1]
        updates["category"] = "books"
    elif root == "by-project":
        if len(parts) >= 4:
            updates["project"] = parts[1]
            updates["category"] = parts[2]
        elif len(parts) == 3:
            updates["project"] = parts[1]
    elif root == "app-library":
        if len(parts) >= 4 and parts[1] == "Calibre_Import":
            updates["author"] = parts[2]
            updates["category"] = "books"
        elif len(parts) >= 3:
            updates["category"] = parts[1]
    else:
        raise ValueError(f"Unsupported view root for rename: {root}")
    return updates


class HouseholdVaultViewIndex:
    """Builds and updates the writable virtual multi-view POSIX tree."""

    VIEW_ROOTS = ("by-category", "books-by-author", "app-library", "by-project", "by-usage")

    def __init__(self, vault: HouseholdVault):
        self.vault = vault

    def _custom_dirs(self) -> List[str]:
        cur = self.vault.conn.cursor()
        return [r["vpath"] for r in cur.execute("SELECT vpath FROM custom_view_dirs").fetchall()]

    def create_dir(self, vpath: str) -> None:
        norm = "/" + vpath.strip("/")
        if norm == "/" or norm[1:].split("/")[0] not in self.VIEW_ROOTS:
            raise PermissionError(f"Cannot mkdir outside view roots: {norm}")
        cur = self.vault.conn.cursor()
        cur.execute("INSERT OR IGNORE INTO custom_view_dirs (vpath, created_at) VALUES (?, ?)", (norm, time.time()))
        self.vault.conn.commit()

    def remove_dir(self, vpath: str) -> None:
        norm = "/" + vpath.strip("/")
        cur = self.vault.conn.cursor()
        cur.execute("DELETE FROM custom_view_dirs WHERE vpath = ?", (norm,))
        self.vault.conn.commit()

    def build_entries(self) -> Dict[str, Dict[str, Any]]:
        """Returns a mapping of virtual POSIX path -> metadata dict."""
        cur = self.vault.conn.cursor()
        rows = cur.execute(
            """
            SELECT o.sha256, o.size_bytes, o.category, o.author, o.title, o.project, o.access_count,
                   o.last_accessed_at, MIN(orig.origin_path) AS sample_origin
            FROM objects o
            LEFT JOIN origins orig ON orig.sha256 = o.sha256
            GROUP BY o.sha256
            """
        ).fetchall()

        entries: Dict[str, Dict[str, Any]] = {}
        for row in rows:
            sha = row["sha256"]
            cas_obj = self.vault.object_path(sha)
            backing = cas_obj if os.path.exists(cas_obj) else (row["sample_origin"] or "")
            if not backing or not os.path.exists(backing):
                continue
            ext = Path(row["sample_origin"] or "").suffix
            base = _sanitize_name(row["title"], sha[:12])
            fname = f"{base}{ext}"

            def _add(parts: List[str]) -> None:
                vpath = "/" + "/".join(parts + [fname])
                if vpath in entries:
                    vpath = "/" + "/".join(parts + [f"{base}_{sha[:6]}{ext}"])
                entries[vpath] = {
                    "sha256": sha,
                    "backing_path": backing,
                    "size_bytes": row["size_bytes"],
                    "mtime": row["last_accessed_at"],
                }

            _add(["by-category", row["category"]])
            _add(["by-project", row["project"], row["category"]])
            usage_bucket = "hot" if row["access_count"] >= 3 else "warm"
            _add(["by-usage", usage_bucket])
            if row["category"] == "books" or row["author"] != "unknown":
                _add(["books-by-author", row["author"]])
                _add(["app-library", "Calibre_Import", row["author"]])
            else:
                _add(["app-library", row["category"]])
        return entries

    def _all_virtual_dirs(self) -> set[str]:
        dirs = {"/"}
        for r in self.VIEW_ROOTS:
            dirs.add(f"/{r}")
        for full_path in self.build_entries():
            cur = os.path.dirname(full_path)
            while cur and cur != "/":
                dirs.add(cur)
                cur = os.path.dirname(cur)
        for custom in self._custom_dirs():
            cur = custom
            while cur and cur != "/":
                dirs.add(cur)
                cur = os.path.dirname(cur)
        return dirs

    def is_dir(self, vpath: str) -> bool:
        norm = "/" if not vpath or vpath == "/" else "/" + vpath.strip("/")
        return norm in self._all_virtual_dirs()

    def list_dir(self, vpath: str) -> List[str]:
        """Lists immediate child names for a virtual directory."""
        norm = "/" if not vpath or vpath == "/" else "/" + vpath.strip("/")
        if norm == "/":
            return list(self.VIEW_ROOTS)

        prefix = norm + "/"
        children = set()
        for full_path in list(self.build_entries().keys()) + self._custom_dirs():
            if full_path.startswith(prefix):
                rest = full_path[len(prefix):]
                if rest:
                    children.add(rest.split("/", 1)[0])
        return sorted(children)

    def resolve_file(self, vpath: str) -> Optional[Dict[str, Any]]:
        """Resolves a virtual file path to its backing CAS/origin metadata."""
        norm = "/" + vpath.strip("/")
        return self.build_entries().get(norm)

    def read_file(self, vpath: str, size: int = -1, offset: int = 0, track_access: bool = True) -> bytes:
        """Reads bytes from a virtual file path and records usage telemetry."""
        entry = self.resolve_file(vpath)
        if not entry:
            raise FileNotFoundError(vpath)
        if track_access:
            self.vault.record_access(entry["sha256"])
        with open(entry["backing_path"], "rb") as handle:
            handle.seek(offset)
            return handle.read() if size < 0 else handle.read(size)

    def rename_virtual(self, old_vpath: str, new_vpath: str) -> Dict[str, Any]:
        """Moves/renames a virtual file path, updating HouseholdVault metadata across all views."""
        entry = self.resolve_file(old_vpath)
        if not entry:
            raise FileNotFoundError(old_vpath)
        updates = parse_virtual_destination(new_vpath)
        ok = self.vault.update_object_metadata(
            entry["sha256"],
            category=updates["category"],
            author=updates["author"],
            project=updates["project"],
            title=updates["title"],
        )
        return {"updated": ok, "sha256": entry["sha256"], **updates}


class HouseholdVaultFS(Operations):  # type: ignore[misc]
    """Writable-metadata FUSE Operations adapter exposing HouseholdVaultViewIndex."""

    def __init__(self, vault: HouseholdVault):
        self.index = HouseholdVaultViewIndex(vault)

    def getattr(self, path: str, fh: Any = None) -> Dict[str, Any]:
        norm = "/" if path == "/" else "/" + path.strip("/")
        if self.index.is_dir(norm):
            return {
                "st_mode": (stat.S_IFDIR | 0o755),
                "st_nlink": 2,
                "st_size": 0,
            }
        entry = self.index.resolve_file(norm)
        if entry:
            return {
                "st_mode": (stat.S_IFREG | 0o644),
                "st_nlink": 1,
                "st_size": int(entry["size_bytes"]),
                "st_mtime": float(entry["mtime"]),
            }
        raise FuseOSError(errno.ENOENT)

    def readdir(self, path: str, fh: Any = None) -> List[str]:
        return [".", ".."] + self.index.list_dir(path)

    def mkdir(self, path: str, mode: int) -> int:
        try:
            self.index.create_dir(path)
            return 0
        except PermissionError:
            raise FuseOSError(errno.EACCES)

    def rmdir(self, path: str) -> int:
        self.index.remove_dir(path)
        return 0

    def rename(self, old: str, new: str) -> int:
        try:
            self.index.rename_virtual(old, new)
            return 0
        except FileNotFoundError:
            raise FuseOSError(errno.ENOENT)
        except ValueError:
            raise FuseOSError(errno.EPERM)

    def chmod(self, path: str, mode: int) -> int:
        return 0

    def utimens(self, path: str, times: Any = None) -> int:
        return 0

    def open(self, path: str, flags: int) -> int:
        if (flags & (os.O_WRONLY | os.O_RDWR | os.O_APPEND | os.O_CREAT | os.O_TRUNC)) != 0:
            raise FuseOSError(errno.EACCES)
        entry = self.index.resolve_file(path)
        if not entry:
            raise FuseOSError(errno.ENOENT)
        self.index.vault.record_access(entry["sha256"])
        return 0

    def read(self, path: str, size: int, offset: int, fh: Any) -> bytes:
        try:
            return self.index.read_file(path, size=size, offset=offset, track_access=False)
        except FileNotFoundError:
            raise FuseOSError(errno.ENOENT)


def mount_household_fuse(
    mountpoint: str,
    vault_root: Optional[str] = None,
    foreground: bool = True,
) -> None:
    """Mounts writable-metadata HouseholdVaultFS at `mountpoint` using libfuse3/mfusepy."""
    if FUSE is None:
        raise RuntimeError("FUSE python binding (mfusepy/fusepy) is not installed; use materialize_views fallback.")
    os.makedirs(mountpoint, exist_ok=True)
    vault = HouseholdVault(vault_root=vault_root) if vault_root else HouseholdVault()
    FUSE(HouseholdVaultFS(vault), mountpoint, nothreads=True, foreground=foreground, ro=False)
