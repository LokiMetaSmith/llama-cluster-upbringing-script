"""Virtual Multi-View POSIX FUSE filesystem backed by HouseholdVault CAS."""

from __future__ import annotations

import errno
import os
import stat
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


class HouseholdVaultViewIndex:
    """Builds and serves the virtual multi-view POSIX tree from HouseholdVault's SQLite catalog."""

    VIEW_ROOTS = ("by-category", "books-by-author", "app-library", "by-project", "by-usage")

    def __init__(self, vault: HouseholdVault):
        self.vault = vault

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

    def list_dir(self, vpath: str) -> List[str]:
        """Lists immediate child names for a virtual directory."""
        norm = "/" if not vpath or vpath == "/" else "/" + vpath.strip("/")
        if norm == "/":
            return list(self.VIEW_ROOTS)

        prefix = norm + "/"
        children = set()
        for full_path in self.build_entries():
            if full_path.startswith(prefix):
                rest = full_path[len(prefix):]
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


class HouseholdVaultFS(Operations):  # type: ignore[misc]
    """Read-only FUSE Operations adapter exposing HouseholdVaultViewIndex."""

    def __init__(self, vault: HouseholdVault):
        self.index = HouseholdVaultViewIndex(vault)

    def getattr(self, path: str, fh: Any = None) -> Dict[str, Any]:
        norm = "/" if path == "/" else "/" + path.strip("/")
        if norm == "/" or norm[1:] in self.index.VIEW_ROOTS or self.index.list_dir(norm):
            return {
                "st_mode": (stat.S_IFDIR | 0o555),
                "st_nlink": 2,
                "st_size": 0,
            }
        entry = self.index.resolve_file(norm)
        if entry:
            return {
                "st_mode": (stat.S_IFREG | 0o444),
                "st_nlink": 1,
                "st_size": int(entry["size_bytes"]),
                "st_mtime": float(entry["mtime"]),
            }
        raise FuseOSError(errno.ENOENT)

    def readdir(self, path: str, fh: Any = None) -> List[str]:
        return [".", ".."] + self.index.list_dir(path)

    def open(self, path: str, flags: int) -> int:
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
    """Mounts HouseholdVaultFS at `mountpoint` using libfuse3/mfusepy."""
    if FUSE is None:
        raise RuntimeError("FUSE python binding (mfusepy/fusepy) is not installed; use materialize_views fallback.")
    os.makedirs(mountpoint, exist_ok=True)
    vault = HouseholdVault(vault_root=vault_root) if vault_root else HouseholdVault()
    FUSE(HouseholdVaultFS(vault), mountpoint, nothreads=True, foreground=foreground, ro=True)
