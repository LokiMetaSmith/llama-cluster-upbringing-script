"""ClusterNodeFactory, Nomad/Consul failure extraction, and self-improve telemetry."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import os
import re
from typing import Any, Dict, List, Optional, Tuple


DEFAULT_WORKTREE_BASE_DIR = "/var/lib/agent-factory"
_LOOP_JOB_NAMES = ("self-improve-loop", "meta-reflect")
_FAILURE_EVENT_TYPES = {
    "Driver Failure",
    "Setup Failure",
    "Killing",
    "Terminated",
    "Restarting",
    "Not Restarting",
    "Unplaced",
    "Alloc Unplaced",
}


def _ns_to_iso(ns: Any) -> Optional[str]:
    """Convert Nomad nanosecond epoch timestamp to ISO-8601 UTC string."""
    if not isinstance(ns, (int, float)) or isinstance(ns, bool) or ns <= 0:
        return None
    try:
        dt = datetime.fromtimestamp(float(ns) / 1_000_000_000.0, tz=timezone.utc)
        return dt.isoformat()
    except (OverflowError, OSError, ValueError):
        return None


def _parse_iso(ts: Any) -> Optional[datetime]:
    """Parse an ISO-8601 timestamp string into a UTC-aware datetime."""
    if not isinstance(ts, str) or not ts.strip():
        return None
    text = ts.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    text = re.sub(r"\.(\d{6})\d+", r".\1", text)
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _truncate(text: str, limit: int = 240) -> str:
    clean = " ".join(text.split())
    if len(clean) <= limit:
        return clean
    return clean[: limit - 3] + "..."


def _read_json_file(path: str) -> Optional[Dict[str, Any]]:
    if not os.path.isfile(path):
        return None
    try:
        with open(path, "r", encoding="utf-8") as handle:
            data = json.load(handle)
        return data if isinstance(data, dict) else None
    except (OSError, json.JSONDecodeError, ValueError):
        return None


def _read_jsonl_records(path: str, limit: int = 200) -> List[Dict[str, Any]]:
    if not os.path.isfile(path):
        return []
    records: List[Dict[str, Any]] = []
    try:
        with open(path, "r", encoding="utf-8") as handle:
            for line in handle:
                stripped = line.strip()
                if not stripped:
                    continue
                try:
                    item = json.loads(stripped)
                except json.JSONDecodeError:
                    continue
                if isinstance(item, dict):
                    records.append(item)
    except OSError:
        return []
    if limit > 0 and len(records) > limit:
        return records[-limit:]
    return records


def _count_json_files(directory: str) -> int:
    if not os.path.isdir(directory):
        return 0
    try:
        return sum(
            1
            for name in os.listdir(directory)
            if name.endswith(".json") and os.path.isfile(os.path.join(directory, name))
        )
    except OSError:
        return 0


def _parse_int(value: Any) -> Optional[int]:
    if value is None or isinstance(value, bool):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def extract_nomad_failure(alloc: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """Extract when and how a Nomad allocation failed or became unplaced/restarting."""
    if not isinstance(alloc, dict):
        return None

    client_status = str(alloc.get("ClientStatus") or "").lower()
    task_states = alloc.get("TaskStates") or {}
    if not isinstance(task_states, dict):
        task_states = {}

    failed_task: Optional[str] = None
    max_restarts = 0
    exit_code: Optional[int] = None
    best_event_ns: Optional[int] = None
    best_when: Optional[str] = None
    reasons: List[str] = []

    for task_name, state in task_states.items():
        if not isinstance(state, dict):
            continue
        restarts = _parse_int(state.get("Restarts")) or 0
        max_restarts = max(max_restarts, restarts)
        task_failed = bool(state.get("Failed"))
        task_state_str = str(state.get("State") or "").lower()

        events = state.get("Events") or []
        if not isinstance(events, list):
            events = []
        latest_event_type = (
            str(events[-1].get("Type") or "")
            if events and isinstance(events[-1], dict)
            else ""
        )

        task_exit: Optional[int] = None
        task_oom = False
        task_msg = ""
        task_ns: Optional[int] = None

        for ev in reversed(events):
            if not isinstance(ev, dict):
                continue
            raw_details = ev.get("Details")
            details: Dict[str, Any] = raw_details if isinstance(raw_details, dict) else {}
            ev_type = str(ev.get("Type") or "")
            if task_exit is None:
                task_exit = _parse_int(details.get("exit_code") or details.get("Exit Code"))
            if str(details.get("oom_killed", "")).lower() == "true":
                task_oom = True
            msg = str(
                ev.get("DisplayMessage")
                or ev.get("Message")
                or ev.get("DriverError")
                or ev.get("SetupError")
                or details.get("error")
                or ""
            ).strip()
            if (
                ev_type in _FAILURE_EVENT_TYPES
                or task_failed
                or (task_exit is not None and task_exit != 0)
            ):
                if msg and not task_msg:
                    task_msg = msg
                if task_ns is None:
                    task_ns = _parse_int(ev.get("Time"))
                if task_msg and task_ns is not None:
                    break

        clean_prestart_dead = (
            client_status == "running"
            and task_state_str == "dead"
            and not task_failed
            and not task_oom
            and (task_exit is None or task_exit == 0)
        )
        started_at_dt = _parse_iso(state.get("StartedAt"))
        running_stably = (
            started_at_dt is not None
            and (datetime.now(timezone.utc) - started_at_dt).total_seconds() >= 60
        )
        recovered_running = (
            client_status == "running"
            and task_state_str == "running"
            and not task_failed
            and (restarts <= 5 or running_stably)
            and latest_event_type in ("", "Started")
        )
        is_task_unhealthy = (
            not recovered_running
            and not clean_prestart_dead
            and (
                task_failed
                or (task_exit is not None and task_exit != 0)
                or task_oom
                or (restarts > 0 and client_status != "complete")
                or (client_status in ("failed", "lost") and task_state_str != "running")
            )
        )
        if is_task_unhealthy:
            if failed_task is None:
                failed_task = str(task_name)
                exit_code = task_exit
            if task_ns is not None and (best_event_ns is None or task_ns > best_event_ns):
                best_event_ns = task_ns
                best_when = _ns_to_iso(task_ns)
            if not best_when and state.get("FinishedAt"):
                parsed_fin = _parse_iso(state.get("FinishedAt"))
                if parsed_fin:
                    best_when = parsed_fin.isoformat()

            parts: List[str] = [f"task={task_name}"]
            if task_oom:
                parts.append("oom_killed=true")
            if task_exit is not None:
                parts.append(f"exit_code={task_exit}")
            if restarts > 0:
                parts.append(f"restarts={restarts}")
            if task_msg:
                parts.append(task_msg)
            reasons.append(" ".join(parts))

    if client_status not in ("failed", "lost", "pending") and not reasons:
        return None

    if client_status == "complete" and not reasons:
        return None

    if not reasons:
        desc = str(alloc.get("ClientDescription") or "").strip()
        if not desc and client_status == "pending":
            desc = "Allocation pending placement or resources exhausted"
        elif not desc:
            desc = f"Nomad allocation status: {client_status or 'unknown'}"
        reasons.append(desc)

    if not best_when:
        best_when = _ns_to_iso(alloc.get("ModifyTime")) or _ns_to_iso(alloc.get("CreateTime"))

    return {
        "when": best_when,
        "how": _truncate("; ".join(reasons)),
        "task": failed_task,
        "exit_code": exit_code,
        "restarts": max_restarts,
        "alloc_id": str(alloc.get("ID") or "")[:8],
        "client_status": client_status or "unknown",
        "source": "nomad",
    }


def extract_consul_failure(checks: List[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """Extract failure details from Consul health checks for a service.

    Consul often retains orphaned critical ``_nomad-task-*`` check entries for
    stopped historical allocations alongside a healthy live allocation. When at
    least one ``ServiceID`` instance has an active passing non-serf check and no
    unhealthy checks on that instance, report healthy (``None``).
    """
    if not checks:
        return None

    by_instance: Dict[str, List[Dict[str, Any]]] = {}
    for chk in checks:
        if not isinstance(chk, dict):
            continue
        sid = str(chk.get("ServiceID") or chk.get("ServiceName") or "_default")
        by_instance.setdefault(sid, []).append(chk)

    for inst_checks in by_instance.values():
        has_service_passing = any(
            str(c.get("Status") or "").lower() == "passing"
            and str(c.get("CheckID") or "") != "serfHealth"
            for c in inst_checks
        )
        has_inst_unhealthy = any(
            str(c.get("Status") or "").lower() in ("critical", "warning")
            for c in inst_checks
        )
        if has_service_passing and not has_inst_unhealthy:
            return None

    worst_rank = 0
    worst_check: Optional[Dict[str, Any]] = None
    for chk in checks:
        if not isinstance(chk, dict):
            continue
        status = str(chk.get("Status") or "").lower()
        rank = 2 if status == "critical" else (1 if status == "warning" else 0)
        if rank > worst_rank:
            worst_rank = rank
            worst_check = chk

    if worst_check is None:
        return None

    check_name = str(worst_check.get("Name") or worst_check.get("CheckID") or "health-check")
    check_status = str(worst_check.get("Status") or "critical").lower()
    output = str(worst_check.get("Output") or worst_check.get("Notes") or "").strip()
    if not output:
        output = f"Consul check '{check_name}' is {check_status}"

    return {
        "when": None,
        "how": _truncate(f"[{check_name}] {output}"),
        "task": None,
        "exit_code": None,
        "restarts": 0,
        "alloc_id": None,
        "client_status": check_status,
        "check_id": str(worst_check.get("CheckID") or check_name),
        "check_status": check_status,
        "source": "consul",
    }


def _summarize_loop_job(
    loop_id: str,
    nomad_jobs: List[Dict[str, Any]],
    nomad_allocs: List[Dict[str, Any]],
    history_records: Optional[List[Dict[str, Any]]] = None,
    audit_records: Optional[List[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    parent_job = next(
        (j for j in nomad_jobs if isinstance(j, dict) and j.get("ID") == loop_id),
        None,
    )
    prefix = f"{loop_id}/"
    matching_allocs = [
        a
        for a in nomad_allocs
        if isinstance(a, dict)
        and (
            str(a.get("JobID") or "") == loop_id
            or str(a.get("JobID") or "").startswith(prefix)
        )
    ]
    matching_allocs.sort(
        key=lambda a: _parse_int(a.get("ModifyTime")) or _parse_int(a.get("CreateTime")) or 0,
        reverse=True,
    )

    latest_alloc = matching_allocs[0] if matching_allocs else None
    tasks_summary: Dict[str, Dict[str, Any]] = {}
    failure: Optional[Dict[str, Any]] = None
    latest_alloc_status = "unknown"
    latest_alloc_time: Optional[str] = None
    latest_alloc_id: Optional[str] = None

    if latest_alloc is not None:
        latest_alloc_id = str(latest_alloc.get("ID") or "")[:8]
        latest_alloc_status = str(latest_alloc.get("ClientStatus") or "unknown").lower()
        latest_alloc_time = _ns_to_iso(latest_alloc.get("ModifyTime")) or _ns_to_iso(
            latest_alloc.get("CreateTime")
        )
        failure = extract_nomad_failure(latest_alloc)

        raw_tasks = latest_alloc.get("TaskStates") or {}
        if isinstance(raw_tasks, dict):
            for tname, tstate in raw_tasks.items():
                if not isinstance(tstate, dict):
                    continue
                t_exit: Optional[int] = None
                for ev in reversed(tstate.get("Events") or []):
                    if isinstance(ev, dict) and isinstance(ev.get("Details"), dict):
                        t_exit = _parse_int(
                            ev["Details"].get("exit_code") or ev["Details"].get("Exit Code")
                        )
                        if t_exit is not None:
                            break
                tasks_summary[str(tname)] = {
                    "state": str(tstate.get("State") or "unknown").lower(),
                    "failed": bool(tstate.get("Failed")),
                    "restarts": _parse_int(tstate.get("Restarts")) or 0,
                    "exit_code": t_exit,
                    "finished_at": tstate.get("FinishedAt"),
                }
    elif loop_id == "self-improve-loop" and history_records:
        rec = history_records[-1]
        rec_status = str(rec.get("status") or "complete")
        rec_ts = rec.get("timestamp")
        latest_alloc_id = str(rec.get("session_id") or "history")[:8]
        latest_alloc_status = rec_status
        latest_alloc_time = str(rec_ts) if rec_ts is not None else None
        tasks_summary = {
            "pi-loop": {
                "state": "complete",
                "failed": rec_status in ("pi_failed", "oracle_failed"),
                "restarts": 0,
                "exit_code": rec.get("pi_returncode", 0),
                "finished_at": rec_ts,
            }
        }
    elif loop_id == "meta-reflect" and audit_records:
        meta_rec = next(
            (
                a
                for a in reversed(audit_records)
                if isinstance(a, dict) and str(a.get("file") or "").startswith("meta-reflect")
            ),
            audit_records[-1],
        )
        if isinstance(meta_rec, dict):
            meta_ts = meta_rec.get("timestamp")
            passed = meta_rec.get("passed")
            latest_alloc_id = "audit"
            latest_alloc_status = "complete"
            latest_alloc_time = str(meta_ts) if meta_ts is not None else None
            tasks_summary = {
                "meta-reflect": {
                    "state": "complete",
                    "failed": passed is False,
                    "restarts": 0,
                    "exit_code": 0 if passed else 1,
                    "finished_at": meta_ts,
                }
            }

    registered = parent_job is not None or bool(matching_allocs)
    job_status = (
        str(parent_job.get("Status") or "running").lower()
        if isinstance(parent_job, dict)
        else (latest_alloc_status if matching_allocs else "unregistered")
    )

    return {
        "job_id": loop_id,
        "registered": registered,
        "job_status": job_status,
        "latest_alloc_id": latest_alloc_id,
        "latest_alloc_status": latest_alloc_status,
        "latest_alloc_time": latest_alloc_time,
        "tasks": tasks_summary,
        "failure": failure,
    }


def build_self_improve_status(
    worktree_base_dir: Optional[str] = None,
    nomad_jobs: Optional[List[Dict[str, Any]]] = None,
    nomad_allocs: Optional[List[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """Build real status snapshot of the self-improving Pi loops from disk & Nomad."""
    base_dir = (
        worktree_base_dir
        or os.environ.get("WORKTREE_BASE_DIR", "").strip()
        or DEFAULT_WORKTREE_BASE_DIR
    )
    runtime_cfg = _read_json_file(os.path.join(base_dir, "runtime_config.json"))
    history_records = _read_jsonl_records(
        os.path.join(base_dir, "self_improve_history.jsonl"),
        limit=200,
    )
    intents_dir = os.path.join(base_dir, "intents")
    audit_records = _read_jsonl_records(
        os.path.join(intents_dir, "audit.jsonl"),
        limit=100,
    )

    now = datetime.now(timezone.utc)
    cutoff_24h = now - timedelta(hours=24)
    runs_last_24h = 0
    status_counts: Dict[str, int] = {}
    oracle_checked = 0
    oracle_passed = 0

    for rec in history_records:
        st = str(rec.get("status") or "unknown")
        status_counts[st] = status_counts.get(st, 0) + 1
        ts = _parse_iso(rec.get("timestamp"))
        if ts and ts >= cutoff_24h and st not in ("rate_limited", "deferred_no_capable_model"):
            runs_last_24h += 1
        if "oracle_passed" in rec and rec["oracle_passed"] is not None:
            oracle_checked += 1
            if rec["oracle_passed"] is True:
                oracle_passed += 1

    oracle_rate = round(oracle_passed / oracle_checked, 3) if oracle_checked > 0 else None

    jobs_list = nomad_jobs if isinstance(nomad_jobs, list) else []
    allocs_list = nomad_allocs if isinstance(nomad_allocs, list) else []
    loops = {
        loop_id: _summarize_loop_job(
            loop_id,
            jobs_list,
            allocs_list,
            history_records=history_records,
            audit_records=audit_records,
        )
        for loop_id in _LOOP_JOB_NAMES
    }

    return {
        "generated_at": now.isoformat(),
        "worktree_base_dir": base_dir,
        "configured": runtime_cfg is not None,
        "runtime_config": runtime_cfg,
        "history": {
            "total_runs": len(history_records),
            "runs_last_24h": runs_last_24h,
            "status_counts": status_counts,
            "oracle_checked": oracle_checked,
            "oracle_passed": oracle_passed,
            "oracle_pass_rate": oracle_rate,
            "recent_runs": list(reversed(history_records[-30:])),
        },
        "safe_outputs": {
            "pending_intents": _count_json_files(intents_dir),
            "processed_intents": _count_json_files(os.path.join(intents_dir, "processed")),
            "rejected_intents": _count_json_files(os.path.join(intents_dir, "rejected")),
            "recent_audits": list(reversed(audit_records[-30:])),
        },
        "loops": loops,
    }


def _classify_node(node_id: str) -> Tuple[str, str]:
    """Return ``(group, type)`` matching cluster.html visual taxonomy."""
    lower = node_id.lower()
    if lower in ("consul", "nomad", "nomad-client", "docker", "traefik", "pxe-http"):
        return "core_infra", "infra"
    if lower in ("self-improve-loop", "meta-reflect"):
        return "loops", "loop"
    if (
        lower.startswith("llm-")
        or lower.startswith("rpc-")
        or lower.startswith("tml-")
        or lower in ("smol-agent-server", "moe-gateway", "opencode-api", "llamacpp-rpc-api")
    ):
        return "llm", "llm"
    if (
        lower.startswith("tool-server-")
        or lower in ("mcp-server", "forgejo-http", "forgejo-ssh", "browser-runner")
    ):
        return "tools", "tool"
    if lower in (
        "prometheus",
        "grafana",
        "alertmanager",
        "beszel-hub",
        "beszel-agent",
        "statsping",
        "node-exporter",
        "mqtt-exporter",
        "vector-metrics",
        "traceway",
        "influxdb",
    ):
        return "monitoring", "monitoring"
    if "pipecat" in lower or lower in ("archivist-api", "memory-service", "memory-graph", "agent-factory"):
        return "app", "python"
    return "service", "service"


def _canonical_service_id(raw_id: str) -> str:
    lower = raw_id.strip().lower()
    if lower == "pipecatapp":
        return "pipecat-app"
    return raw_id.strip()


def _pick_first_matching(
    nodes_by_id: Dict[str, Dict[str, Any]],
    candidates: List[str],
    predicate: Optional[str] = None,
) -> Optional[str]:
    """Return the first existing node ID, preferring healthy nodes."""
    present = [cid for cid in candidates if cid in nodes_by_id]
    if not present and predicate:
        for nid, ndata in sorted(nodes_by_id.items()):
            if predicate == "llm" and ndata.get("group") == "llm":
                present.append(nid)
            elif predicate == "memory" and any(k in nid.lower() for k in ("memory", "archivist")):
                present.append(nid)
    for nid in present:
        if nodes_by_id[nid].get("healthy") is True:
            return nid
    return present[0] if present else None


class ClusterNodeFactory:
    """Generates normalized cluster topology nodes, failure records, and edges from real telemetry."""

    def build_topology(
        self,
        consul_services: Optional[Dict[str, Any]] = None,
        consul_checks: Optional[List[Dict[str, Any]]] = None,
        nomad_jobs: Optional[List[Dict[str, Any]]] = None,
        nomad_allocs: Optional[List[Dict[str, Any]]] = None,
        prom_metrics: Optional[Dict[str, Dict[str, float]]] = None,
        proc_stats: Optional[Dict[str, Dict[str, float]]] = None,
        web_uis: Optional[List[Dict[str, Any]]] = None,
        self_improve_status: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Build full node graph, failure diagnostics, and legacy role bindings."""
        c_services = consul_services if isinstance(consul_services, dict) else {}
        c_checks = consul_checks if isinstance(consul_checks, list) else []
        n_jobs = nomad_jobs if isinstance(nomad_jobs, list) else []
        n_allocs = nomad_allocs if isinstance(nomad_allocs, list) else []
        p_metrics = prom_metrics if isinstance(prom_metrics, dict) else {}
        host_stats = proc_stats if isinstance(proc_stats, dict) else {}
        ui_list = web_uis if isinstance(web_uis, list) else []

        # Index Consul checks by ServiceName and ServiceID
        checks_by_service: Dict[str, List[Dict[str, Any]]] = {}
        for chk in c_checks:
            if not isinstance(chk, dict):
                continue
            sname = str(chk.get("ServiceName") or "").strip()
            if sname:
                checks_by_service.setdefault(sname, []).append(chk)

        # Index web UIs by lowercased name
        ui_by_name: Dict[str, str] = {}
        for ui in ui_list:
            if not isinstance(ui, dict):
                continue
            uname = str(ui.get("name") or "").strip().lower()
            uurl = str(ui.get("url") or "").strip()
            if uname and uurl and uurl != "#":
                ui_by_name[uname] = uurl

        # Index latest Nomad allocations by JobID (filtering out individual periodic children separately)
        allocs_by_job: Dict[str, List[Dict[str, Any]]] = {}
        for alloc in n_allocs:
            if not isinstance(alloc, dict):
                continue
            jid = str(alloc.get("JobID") or "").strip()
            if not jid:
                continue
            allocs_by_job.setdefault(jid, []).append(alloc)
        for jid in allocs_by_job:
            allocs_by_job[jid].sort(
                key=lambda a: (
                    1 if str(a.get("DesiredStatus") or "run").lower() == "run" else 0,
                    1 if str(a.get("ClientStatus") or "").lower() == "running" else 0,
                    _parse_int(a.get("ModifyTime")) or _parse_int(a.get("CreateTime")) or 0,
                ),
                reverse=True,
            )

        jobs_by_id: Dict[str, Dict[str, Any]] = {}
        for job in n_jobs:
            if not isinstance(job, dict):
                continue
            jid = str(job.get("ID") or "").strip()
            if not jid or "/" in jid:
                # Skip ephemeral periodic child jobs as standalone top-level nodes;
                # their latest allocation is rolled into the parent loop job.
                continue
            jobs_by_id[_canonical_service_id(jid)] = job

        all_ids = set(_canonical_service_id(k) for k in c_services.keys()) | set(jobs_by_id.keys())
        for loop_id in _LOOP_JOB_NAMES:
            if (
                self_improve_status
                and isinstance(self_improve_status.get("loops"), dict)
                and self_improve_status["loops"].get(loop_id, {}).get("registered")
            ):
                all_ids.add(loop_id)

        nodes_by_id: Dict[str, Dict[str, Any]] = {}

        for raw_id in sorted(all_ids):
            if not raw_id:
                continue
            nid = _canonical_service_id(raw_id)
            group, ntype = _classify_node(nid)

            # Collect matching Prometheus / host process metrics
            metric = p_metrics.get(nid) or p_metrics.get(nid.replace("-", "_")) or {}
            host_m = host_stats.get(nid) or {}
            raw_cpu = metric.get("cpu") if "cpu" in metric else host_m.get("cpu", 0.0)
            raw_mem = metric.get("mem") if "mem" in metric else host_m.get("mem", 0)
            cpu = float(raw_cpu or 0.0)
            mem = int(raw_mem or 0)

            # Consul check state
            svc_checks = checks_by_service.get(nid, [])
            consul_fail = extract_consul_failure(svc_checks)

            # Nomad job & latest alloc state
            job_entry: Optional[Dict[str, Any]] = jobs_by_id.get(nid)
            raw_job_id = str(job_entry.get("ID")) if isinstance(job_entry, dict) else nid
            job_allocs = allocs_by_job.get(raw_job_id, [])
            if nid in _LOOP_JOB_NAMES:
                prefix = f"{nid}/"
                child_allocs = [
                    a
                    for jid, alist in allocs_by_job.items()
                    if jid.startswith(prefix)
                    for a in alist
                ]
                if child_allocs:
                    child_allocs.sort(
                        key=lambda a: _parse_int(a.get("ModifyTime"))
                        or _parse_int(a.get("CreateTime"))
                        or 0,
                        reverse=True,
                    )
                    job_allocs = child_allocs

            latest_alloc = job_allocs[0] if job_allocs else None
            nomad_fail = extract_nomad_failure(latest_alloc) if latest_alloc else None

            # Determine unified failure & status
            failure = nomad_fail or consul_fail
            if nid in _LOOP_JOB_NAMES and self_improve_status:
                loop_info = (self_improve_status.get("loops") or {}).get(nid) or {}
                if loop_info.get("failure") and failure is None:
                    failure = loop_info["failure"]

            if failure is not None:
                c_stat = str(failure.get("client_status") or "").lower()
                if c_stat == "pending":
                    status = "pending"
                elif c_stat == "warning":
                    status = "warning"
                elif failure.get("source") == "consul":
                    status = "unhealthy"
                else:
                    status = "failed"
                healthy = False
            elif latest_alloc is not None:
                astat = str(latest_alloc.get("ClientStatus") or "running").lower()
                if astat == "complete" and nid in _LOOP_JOB_NAMES:
                    status = "complete"
                    healthy = True
                elif astat in ("running", "complete"):
                    status = "running" if astat == "running" else "complete"
                    healthy = True
                elif astat == "pending":
                    status = "pending"
                    healthy = False
                else:
                    status = astat
                    healthy = False
            elif svc_checks:
                status = "healthy"
                healthy = True
            elif isinstance(job_entry, dict):
                jstat = str(job_entry.get("Status") or "running").lower()
                if jstat == "running":
                    status = "running"
                    healthy = True
                elif jstat == "pending":
                    status = "pending"
                    healthy = False
                elif jstat == "dead":
                    # Dead periodic parent before/between runs vs dead service
                    if str(job_entry.get("Type") or "") == "batch" or job_entry.get("Periodic"):
                        status = "idle"
                        healthy = True
                    else:
                        status = "failed"
                        healthy = False
                        failure = {
                            "when": None,
                            "how": str(job_entry.get("StatusDescription") or "Nomad job is dead"),
                            "task": None,
                            "exit_code": None,
                            "restarts": 0,
                            "alloc_id": None,
                            "client_status": "dead",
                            "source": "nomad",
                        }
                else:
                    status = jstat
                    healthy = jstat == "running"
            else:
                status = "running"
                healthy = True

            ui_url = ui_by_name.get(nid.lower())
            if not ui_url:
                for uname, uurl in ui_by_name.items():
                    if nid.lower() in uname or uname in nid.lower():
                        ui_url = uurl
                        break

            nodes_by_id[nid] = {
                "id": nid,
                "label": nid,
                "group": group,
                "type": ntype,
                "status": status,
                "healthy": healthy,
                "cpu": round(cpu, 4),
                "mem": mem,
                "url": ui_url,
                "role_aliases": [],
                "failure": failure,
            }

        # Add discovered external LLM providers (e.g. strix-halo) from runtime_config.json
        runtime_cfg = (self_improve_status or {}).get("runtime_config") or {}
        if isinstance(runtime_cfg, dict):
            selected_model = str(runtime_cfg.get("selected_model") or "")
            for prov in runtime_cfg.get("discovered_providers") or []:
                prov_str = str(prov).strip()
                if not prov_str or prov_str == "cluster-local":
                    continue
                llm_id = f"llm-{prov_str}"
                if llm_id not in nodes_by_id:
                    model_hint = (
                        selected_model.split("/", 1)[1]
                        if selected_model.startswith(f"{prov_str}/")
                        else prov_str
                    )
                    nodes_by_id[llm_id] = {
                        "id": llm_id,
                        "label": f"{prov_str} ({model_hint})",
                        "group": "llm",
                        "type": "llm",
                        "status": "healthy",
                        "healthy": True,
                        "cpu": 0.0,
                        "mem": 0,
                        "url": None,
                        "role_aliases": [],
                        "failure": None,
                    }

        # Plug legacy architectural role names into real active services
        role_candidates: Dict[str, Tuple[List[str], Optional[str]]] = {
            "pipecat_app": (["pipecat-app", "pipecatapp"], None),
            "vllm": (
                ["llm-strix-halo", "smol-agent-server", "moe-gateway", "llamacpp-rpc-api"],
                "llm",
            ),
            "agent_factory": (["self-improve-loop", "meta-reflect", "openjules-api"], None),
            "memory": (["memory-service", "memory-graph", "archivist-api"], "memory"),
            "tool_code": (["tool-server-core", "mcp-server"], None),
            "tool_browser": (["tool-server-browser", "browser-runner"], None),
            "tool_git": (["forgejo-http", "radicle-http", "opengist-http"], None),
            "tool_file": (["tool-server-vision", "tool-server-rea", "minio"], None),
            "postgres": (["postgres", "paperless-db"], None),
        }
        role_bindings: Dict[str, str] = {}
        for role_alias, (candidates, pred) in role_candidates.items():
            matched = _pick_first_matching(nodes_by_id, candidates, predicate=pred)
            if matched:
                role_bindings[role_alias] = matched
                nodes_by_id[matched]["role_aliases"].append(role_alias)

        # Build dynamic topology edges connecting real nodes
        edge_set = set()
        edges: List[Dict[str, str]] = []

        def _add_edge(src: Optional[str], dst: Optional[str], kind: str) -> None:
            if not src or not dst or src == dst:
                return
            if src not in nodes_by_id or dst not in nodes_by_id:
                return
            key = (src, dst, kind)
            if key not in edge_set:
                edge_set.add(key)
                edges.append({"from": src, "to": dst, "kind": kind})

        has_consul = "consul" in nodes_by_id
        has_nomad = "nomad" in nodes_by_id
        pipecat_id = role_bindings.get("pipecat_app")

        for nid, node in nodes_by_id.items():
            if has_consul and nid not in ("consul",) and nid not in _LOOP_JOB_NAMES and not nid.startswith("llm-"):
                _add_edge("consul", nid, "discovery")
            if has_nomad and (nid in jobs_by_id or nid in _LOOP_JOB_NAMES):
                _add_edge("nomad", nid, "orchestration")
            if pipecat_id and node["group"] in ("llm", "tools"):
                _add_edge(pipecat_id, nid, "dependency")

        for mem_key in ("memory-service", "memory-graph", "archivist-api", "postgres"):
            if pipecat_id and mem_key in nodes_by_id:
                _add_edge(pipecat_id, mem_key, "dependency")

        selected_model = str(runtime_cfg.get("selected_model") or "") if isinstance(runtime_cfg, dict) else ""
        selected_prov = selected_model.split("/", 1)[0] if "/" in selected_model else ""
        selected_llm_node = (
            "smol-agent-server"
            if selected_prov == "cluster-local"
            else (f"llm-{selected_prov}" if selected_prov else role_bindings.get("vllm"))
        )
        for loop_id in _LOOP_JOB_NAMES:
            if loop_id in nodes_by_id:
                if selected_llm_node and selected_llm_node in nodes_by_id:
                    _add_edge(loop_id, selected_llm_node, "inference")
                elif role_bindings.get("vllm"):
                    _add_edge(loop_id, role_bindings.get("vllm"), "inference")
                if "forgejo-http" in nodes_by_id:
                    _add_edge(loop_id, "forgejo-http", "gitops")
                if "memory-service" in nodes_by_id:
                    _add_edge(loop_id, "memory-service", "memory")

        # Collect and sort failure reports (newest-first, then ID)
        failures: List[Dict[str, Any]] = []
        healthy_count = 0
        degraded_count = 0
        failed_count = 0
        pending_count = 0

        for node in nodes_by_id.values():
            st = node["status"]
            if node["healthy"]:
                healthy_count += 1
            elif st == "pending":
                pending_count += 1
            elif st == "warning":
                degraded_count += 1
            else:
                failed_count += 1

            if not node["healthy"] or node["failure"] is not None:
                f = node["failure"] or {}
                failures.append(
                    {
                        "id": node["id"],
                        "label": node["label"],
                        "group": node["group"],
                        "status": st,
                        "when": f.get("when"),
                        "how": f.get("how") or f"Service reported status '{st}'",
                        "source": f.get("source") or "status",
                        "task": f.get("task"),
                        "exit_code": f.get("exit_code"),
                        "restarts": f.get("restarts", 0),
                    }
                )

        failures.sort(
            key=lambda item: (item["when"] or "", item["id"]),
            reverse=True,
        )

        nodes_list = sorted(nodes_by_id.values(), key=lambda n: n["id"])
        return {
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "summary": {
                "total": len(nodes_list),
                "healthy": healthy_count,
                "degraded": degraded_count,
                "failed": failed_count,
                "pending": pending_count,
            },
            "nodes": nodes_list,
            "edges": edges,
            "failures": failures,
            "role_bindings": role_bindings,
        }
