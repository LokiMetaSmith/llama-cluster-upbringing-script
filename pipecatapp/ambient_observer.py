"""Ambient 'Learn by Watching' observer and repetitive-task tool-opportunity detector."""

from __future__ import annotations

import json
import os
import re
import subprocess
import time
from collections import Counter
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional

from pipecatapp.federation_profile import (
    FederationMachineProfile,
    is_gaming_active,
    load_machine_profile,
)
from pipecatapp.security import _redact_cached

_SENSITIVE_PATH_PARTS = (".ssh", ".gnupg", ".pki", "auth.json", ".env")
_SENSITIVE_SUBSTRINGS = ("secret", "token", "password", "private_key", ".key", ".pem")
_SHELL_PREFIX_RE = re.compile(r"^:\s*\d+:\d+;")


def _is_sensitive_path(path: str) -> bool:
    lower = path.lower()
    if any(part in lower for part in _SENSITIVE_PATH_PARTS):
        return True
    name = os.path.basename(lower)
    return any(tok in name for tok in _SENSITIVE_SUBSTRINGS)


def redact_text(text: str) -> str:
    """Applies the cluster secret/PII redaction filter."""
    if not text:
        return ""
    return _redact_cached(text[:4000])


@dataclass
class ToolSynthesisProposal:
    """Structured proposal to synthesize a reusable script/MCP tool from watched behavior."""

    proposal_id: str
    name: str
    description: str
    tier: str  # "sandboxed_readonly" | "core_privileged"
    evidence_count: int
    trigger_pattern: str
    source: str
    sample_commands: List[str] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


class AmbientObserver:
    """Passively observes git, agent sessions, filesystem, shell workflows, and focus state."""

    def __init__(self, profile: Optional[FederationMachineProfile] = None):
        self.profile = profile or load_machine_profile()

    def detect_presence_and_focus(self, idle_seconds: Optional[float] = None) -> Dict[str, Any]:
        """Detects workstation state: gaming, deep_focus, active, or idle."""
        if is_gaming_active(self.profile):
            return {"state": "gaming", "suppress_notifications": True, "yield_gpu": True}

        if idle_seconds is not None and idle_seconds >= 600:
            return {"state": "idle", "suppress_notifications": False, "yield_gpu": False}

        try:
            res = subprocess.run(["ps", "-eo", "comm="], capture_output=True, text=True, timeout=2)
            procs = {line.strip().lower() for line in res.stdout.splitlines() if line.strip()}
            if any(p in procs for p in ("nvim", "vim", "code", "zed", "cursor", "pi")):
                return {"state": "deep_focus", "suppress_notifications": True, "yield_gpu": False}
        except Exception:
            pass
        return {"state": "active", "suppress_notifications": False, "yield_gpu": False}

    def scan_git_activity(self, projects_dir: Optional[str] = None, max_repos: int = 12) -> Dict[str, Any]:
        """Scans git repos for active work and post-agent human hand-edits (implicit preferences)."""
        root = os.path.abspath(os.path.expanduser(projects_dir or "~/Projects"))
        if not os.path.isdir(root):
            return {"active_repos": [], "recent_commits": [], "implicit_preferences": []}

        active_repos: List[str] = []
        recent_commits: List[Dict[str, str]] = []
        preferences: List[Dict[str, str]] = []

        candidates = [
            os.path.join(root, entry)
            for entry in sorted(os.listdir(root))
            if os.path.isdir(os.path.join(root, entry, ".git"))
        ][:max_repos]

        for repo in candidates:
            repo_name = os.path.basename(repo)
            try:
                log_res = subprocess.run(
                    ["git", "-C", repo, "log", "-n", "6", "--pretty=format:%H|%an|%s"],
                    capture_output=True,
                    text=True,
                    timeout=3,
                )
                if log_res.returncode != 0:
                    continue
                commits = []
                for line in log_res.stdout.splitlines():
                    parts = line.split("|", 2)
                    if len(parts) == 3:
                        commits.append(
                            {
                                "repo": repo_name,
                                "sha": parts[0][:8],
                                "author": redact_text(parts[1]),
                                "subject": redact_text(parts[2]),
                            }
                        )
                if commits:
                    active_repos.append(repo_name)
                    recent_commits.extend(commits[:3])

                # Check uncommitted human edits on top of recent agent/automated commits
                stat_res = subprocess.run(
                    ["git", "-C", repo, "diff", "--stat"],
                    capture_output=True,
                    text=True,
                    timeout=3,
                )
                if stat_res.returncode == 0 and stat_res.stdout.strip():
                    last_subj = commits[0]["subject"].lower() if commits else ""
                    if any(k in last_subj for k in ("agent", "feat(", "fix(", "chore(")):
                        preferences.append(
                            {
                                "repo": repo_name,
                                "signal": "post_commit_hand_edit",
                                "summary": redact_text(stat_res.stdout.strip().splitlines()[-1]),
                            }
                        )
            except Exception:
                continue

        return {
            "active_repos": active_repos,
            "recent_commits": recent_commits[:15],
            "implicit_preferences": preferences,
        }

    def scan_agent_sessions(
        self,
        pi_sessions_dir: Optional[str] = None,
        antigravity_brain_dir: Optional[str] = None,
        max_files: int = 20,
    ) -> Dict[str, Any]:
        """Scans recent agent transcripts for tool errors/retries and missing capabilities."""
        dirs = [
            os.path.abspath(os.path.expanduser(pi_sessions_dir or "~/.pi/agent/sessions")),
            os.path.abspath(os.path.expanduser(antigravity_brain_dir or "~/.gemini/antigravity-cli/brain")),
        ]
        error_Counter: Counter[str] = Counter()
        samples: List[str] = []
        scanned_files = 0

        for base in dirs:
            if not os.path.isdir(base):
                continue
            jsonl_files: List[tuple[float, str]] = []
            for cur_root, _, files in os.walk(base):
                for fname in files:
                    if not fname.endswith(".jsonl"):
                        continue
                    fpath = os.path.join(cur_root, fname)
                    if _is_sensitive_path(fpath):
                        continue
                    try:
                        jsonl_files.append((os.path.getmtime(fpath), fpath))
                    except OSError:
                        continue
            jsonl_files.sort(reverse=True)

            for _, fpath in jsonl_files[:max_files]:
                scanned_files += 1
                try:
                    with open(fpath, "r", encoding="utf-8", errors="ignore") as handle:
                        for idx, line in enumerate(handle):
                            if idx > 400:
                                break
                            low = line.lower()
                            if any(tok in low for tok in ("command not found", "traceback", "connection refused", "acl not found", "permission denied")):
                                key = "missing_cli_tool" if "command not found" in low else (
                                    "acl_or_auth_error" if "acl not found" in low or "permission denied" in low else "runtime_error"
                                )
                                error_Counter[key] += 1
                                if len(samples) < 6:
                                    samples.append(redact_text(line.strip()[:200]))
                except OSError:
                    continue

        return {
            "scanned_files": scanned_files,
            "friction_counts": dict(error_Counter),
            "sample_events": samples,
        }

    def scan_filesystem_activity(
        self,
        watched_dirs: Optional[List[str]] = None,
        recent_hours: int = 24,
        max_per_dir: int = 200,
    ) -> Dict[str, Any]:
        """Detects recently touched files and active topic/project directories."""
        dirs = watched_dirs or [
            p.path for p in self.profile.folders.values() if p.sync_mode.value != "off"
        ]
        cutoff = time.time() - (recent_hours * 3600)
        recent_files: List[Dict[str, Any]] = []
        ext_counts: Counter[str] = Counter()

        for d in dirs:
            expanded = os.path.abspath(os.path.expanduser(d))
            if not os.path.isdir(expanded):
                continue
            count = 0
            for cur_root, dirnames, filenames in os.walk(expanded):
                dirnames[:] = [x for x in dirnames if not x.startswith(".") and x not in ("node_modules", ".venv", "__pycache__")]
                for fname in filenames:
                    if fname.startswith("."):
                        continue
                    fpath = os.path.join(cur_root, fname)
                    if _is_sensitive_path(fpath):
                        continue
                    count += 1
                    if count > max_per_dir:
                        break
                    try:
                        st = os.stat(fpath)
                        if st.st_mtime >= cutoff:
                            ext = Path(fname).suffix.lower() or "no_ext"
                            ext_counts[ext] += 1
                            if len(recent_files) < 25:
                                recent_files.append({"path": fpath, "size_bytes": st.st_size, "mtime": st.st_mtime})
                    except OSError:
                        continue
                if count > max_per_dir:
                    break

        return {
            "recent_file_count": len(recent_files),
            "top_extensions": dict(ext_counts.most_common(8)),
            "recent_files": recent_files[:10],
        }

    def scan_shell_workflows(
        self,
        history_path: Optional[str] = None,
        max_lines: int = 500,
    ) -> Dict[str, Any]:
        """Extracts repetitive redacted command sequences from shell history."""
        candidates = [
            history_path,
            os.path.expanduser("~/.bash_history"),
            os.path.expanduser("~/.zsh_history"),
        ]
        target = next((p for p in candidates if p and os.path.isfile(os.path.expanduser(p))), None)
        if not target:
            return {"commands_analyzed": 0, "repeated_sequences": []}

        lines: List[str] = []
        try:
            with open(os.path.expanduser(target), "r", encoding="utf-8", errors="ignore") as handle:
                raw_lines = handle.readlines()[-max_lines:]
            for raw in raw_lines:
                cleaned = _SHELL_PREFIX_RE.sub("", raw.strip())
                if not cleaned or any(tok in cleaned.lower() for tok in _SENSITIVE_SUBSTRINGS):
                    continue
                redacted = redact_text(cleaned)
                # Normalize arguments slightly while keeping the primary verb + subcommand
                tokens = redacted.split()
                if tokens:
                    lines.append(" ".join(tokens[:3]))
        except OSError:
            return {"commands_analyzed": 0, "repeated_sequences": []}

        ngrams: Counter[str] = Counter()
        for i in range(len(lines) - 1):
            seq = f"{lines[i]} -> {lines[i + 1]}"
            ngrams[seq] += 1
        single_cmds = Counter(lines)

        repeated = [
            {"pattern": pat, "count": cnt}
            for pat, cnt in ngrams.most_common(10)
            if cnt >= 2
        ]
        return {
            "commands_analyzed": len(lines),
            "top_commands": [{"command": c, "count": n} for c, n in single_cmds.most_common(8)],
            "repeated_sequences": repeated,
        }

    def detect_tool_opportunities(
        self,
        shell_data: Optional[Dict[str, Any]] = None,
        session_data: Optional[Dict[str, Any]] = None,
        min_occurrences: int = 3,
    ) -> List[ToolSynthesisProposal]:
        """Identifies repetitive operations and friction patterns worth turning into dedicated tools."""
        sh = shell_data if shell_data is not None else self.scan_shell_workflows()
        sess = session_data if session_data is not None else self.scan_agent_sessions()
        proposals: List[ToolSynthesisProposal] = []

        for idx, item in enumerate(sh.get("repeated_sequences", [])):
            cnt = int(item.get("count", 0))
            if cnt < min_occurrences:
                continue
            pat = str(item.get("pattern", ""))
            slug = re.sub(r"[^a-z0-9]+", "_", pat.lower()).strip("_")[:36] or f"workflow_{idx}"
            proposals.append(
                ToolSynthesisProposal(
                    proposal_id=f"prop-sh-{slug}",
                    name=f"auto_{slug}",
                    description=f"Automate repeated shell workflow observed {cnt} times: {pat}",
                    tier="sandboxed_readonly",
                    evidence_count=cnt,
                    trigger_pattern=pat,
                    source="shell_history",
                    sample_commands=[pat],
                )
            )

        for err_kind, cnt in (sess.get("friction_counts") or {}).items():
            if int(cnt) >= min_occurrences:
                tier = "core_privileged" if err_kind in ("missing_cli_tool", "acl_or_auth_error") else "sandboxed_readonly"
                proposals.append(
                    ToolSynthesisProposal(
                        proposal_id=f"prop-sess-{err_kind}",
                        name=f"remediate_{err_kind}",
                        description=f"Resolve recurring agent friction '{err_kind}' observed {cnt} times in transcripts.",
                        tier=tier,
                        evidence_count=int(cnt),
                        trigger_pattern=err_kind,
                        source="agent_sessions",
                    )
                )

        return proposals

    def run_observation_cycle(self) -> Dict[str, Any]:
        """Runs one full passive observation cycle across all signals."""
        focus = self.detect_presence_and_focus()
        git_info = self.scan_git_activity()
        sessions = self.scan_agent_sessions()
        fs_info = self.scan_filesystem_activity()
        shell_info = self.scan_shell_workflows()
        proposals = self.detect_tool_opportunities(shell_data=shell_info, session_data=sessions)
        return {
            "timestamp": time.time(),
            "machine_id": self.profile.machine_id,
            "focus": focus,
            "git": git_info,
            "agent_sessions": sessions,
            "filesystem": fs_info,
            "shell": shell_info,
            "tool_proposals": [p.to_dict() for p in proposals],
        }
