#!/usr/bin/env python3
"""
Provisioning Script for Hybrid Architecture.
Replaces the logic of bootstrap.sh with a more robust, extensible Python script.

Usage:
    python3 provisioning.py [--role ROLE] [--tags TAGS] [--continue] [--verbose LEVEL] ...
"""

import argparse
import grp
import os
import pwd
import re
import shlex
import sys
import subprocess
import time
import socket
from typing import List, Union, overload
import yaml
import shutil
import glob
import json

# --- Constants ---
SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
REPO_ROOT = os.path.dirname(SCRIPT_DIR)
STATE_FILE = os.path.join(REPO_ROOT, ".provisioning_state")
LOG_FILE = os.path.join(REPO_ROOT, "playbook_output.log")
INVENTORY_FILE = os.path.join(REPO_ROOT, "local_inventory.ini")

# --- Colors & formatting ---
class Colors:
    HEADER = '\033[95m'
    OKBLUE = '\033[94m'
    OKCYAN = '\033[96m'
    OKGREEN = '\033[92m'
    WARNING = '\033[93m'
    FAIL = '\033[91m'
    ENDC = '\033[0m'
    BOLD = '\033[1m'


WARNINGS: list[str] = []
ERRORS: list[str] = []

# --- Helper Functions ---

def print_warning(msg):
    """Prints a warning message and adds it to the tracking list."""
    full_msg = f"{Colors.WARNING}⚠️  {msg}{Colors.ENDC}"
    print(full_msg)
    WARNINGS.append(msg)

def print_error(msg):
    """Prints an error message and adds it to the tracking list."""
    full_msg = f"{Colors.FAIL}❌ {msg}{Colors.ENDC}"
    print(full_msg)
    ERRORS.append(msg)

def print_header(msg):
    """Prints a styled header."""
    print(f"\n{Colors.HEADER}{Colors.BOLD}{'=' * 60}")
    print(f" {msg}")
    print(f"{'=' * 60}{Colors.ENDC}")

def print_task_header(msg):
    """Prints a styled task header."""
    print(f"\n{Colors.OKBLUE}{Colors.BOLD}┌────────────────────────────────────────────────────────┐")
    print(f"│ 🚀 {msg:<50} │")
    print(f"└────────────────────────────────────────────────────────┘{Colors.ENDC}")


def load_global_vars():
    """Loads global variables from group_vars/all.yaml"""
    vars_file = os.path.join(REPO_ROOT, "group_vars/all.yaml")
    if os.path.exists(vars_file):
        try:
            with open(vars_file, 'r') as f:
                return yaml.safe_load(f) or {}
        except yaml.YAMLError as e:
            print_warning(f"Failed to parse global vars: {e}")
            return {}
    return {}

def get_nomad_env(ip=None):
    """Returns the environment variables required to interact with Nomad."""
    env = os.environ.copy()
    global_vars = load_global_vars()
    nomad_tls_dir = global_vars.get("nomad_tls_dir", "/etc/nomad.d/tls")
    nomad_port = global_vars.get("nomad_http_port", 4646)

    if not ip:
        ip = get_primary_ip()

    env["NOMAD_ADDR"] = f"https://{ip}:{nomad_port}"
    env["NOMAD_CACERT"] = f"{nomad_tls_dir}/ca.pem"
    env["NOMAD_CLIENT_CERT"] = f"{nomad_tls_dir}/cli.cert.pem"
    env["NOMAD_CLIENT_KEY"] = f"{nomad_tls_dir}/cli.key.pem"
    return env


@overload
def wrap_cmd_with_nomad_group(cmd: List[str]) -> List[str]: ...


@overload
def wrap_cmd_with_nomad_group(cmd: str) -> str: ...


def wrap_cmd_with_nomad_group(cmd: Union[List[str], str]) -> Union[List[str], str]:
    """Wraps a command with `sg nomad -c` when the user belongs to `nomad` in /etc/group
    but the current process has not yet activated that supplementary group (e.g. when
    Ansible added the user to `nomad` earlier in the same bootstrap session)."""
    if os.geteuid() == 0:
        return cmd

    try:
        nomad_grp = grp.getgrnam("nomad")
    except KeyError:
        return cmd

    if nomad_grp.gr_gid == os.getegid() or nomad_grp.gr_gid in os.getgroups():
        return cmd

    try:
        user_entry = pwd.getpwuid(os.getuid())
    except KeyError:
        return cmd

    if user_entry.pw_gid != nomad_grp.gr_gid and user_entry.pw_name not in nomad_grp.gr_mem:
        return cmd

    sg_path = shutil.which("sg")
    if not sg_path:
        return cmd

    if isinstance(cmd, str):
        return f"{shlex.quote(sg_path)} nomad -c {shlex.quote(cmd)}"
    return [sg_path, "nomad", "-c", shlex.join(cmd)]

def load_playbooks_from_manifest(manifest_path):
    """Parses a YAML manifest to extract the list of playbooks."""
    if not os.path.exists(manifest_path):
        print_error(f"Manifest file '{manifest_path}' not found.")
        sys.exit(1)

    with open(manifest_path, 'r') as f:
        try:
            data = yaml.safe_load(f)
        except yaml.YAMLError as e:
            print_error(f"Error parsing YAML manifest: {e}")
            sys.exit(1)

    playbooks = []
    if isinstance(data, list):
        for item in data:
            if 'import_playbook' in item:
                # Resolve relative paths relative to the manifest location or script dir
                # In playbook.yaml, paths are 'playbooks/...' which is relative to root.
                pb_path = item['import_playbook']
                # Determine tags if any (not used for filtering here, but available)
                tags = item.get('tags', [])
                playbooks.append({'path': pb_path, 'tags': tags})

    return playbooks

def check_port_open(host, port, timeout=2):
    """Checks if a port is open on the given host, supporting both IPv4 and IPv6."""
    try:
        # getaddrinfo handles both IPv4 and IPv6 resolution and formatting
        # It returns a list of (family, type, proto, canonname, sockaddr) tuples
        addr_info = socket.getaddrinfo(host, port, socket.AF_UNSPEC, socket.SOCK_STREAM)
    except socket.gaierror:
        # Hostname could not be resolved
        return False

    for family, socktype, proto, _, sockaddr in addr_info:
        try:
            sock = socket.socket(family, socktype, proto)
            sock.settimeout(timeout)
            sock.connect(sockaddr)
            sock.close()
            return True
        except (socket.timeout, ConnectionRefusedError, OSError):
            continue

    return False

def wait_for_ports_freed(ports, timeout=10):
    """Waits for specified ports to be free (not listening), and forcibly kills blocking processes if needed."""
    print(f"Waiting for ports {ports} to be free...")
    start_time = time.time()

    for port in ports:
        print(f"Checking port {port}...")
        if check_port_open("127.0.0.1", port):
            print(f"{Colors.WARNING}⚠️  Port {port} is in use. Attempting to kill blocking processes...{Colors.ENDC}")
            try:
                # Try to use lsof or fuser to kill the process on the port
                subprocess.run(f"fuser -k {port}/tcp", shell=True, stderr=subprocess.DEVNULL, stdout=subprocess.DEVNULL)
                time.sleep(2) # Give it a moment to release the port
            except Exception as e:
                print_warning(f"Failed to kill processes on port {port}: {e}")

        while check_port_open("127.0.0.1", port):
            if time.time() - start_time > timeout:
                print_warning(f"Timeout waiting for port {port} to be free. Proceeding anyway.")
                break # Move to next port
            time.sleep(2)
        else:
            print(f"{Colors.OKGREEN}✅ Port {port} is free.{Colors.ENDC}")

def get_current_disk_usage():
    """Returns a tuple of (used_mb, free_mb) for the root partition."""
    try:
        _total, used, free = shutil.disk_usage("/")
        return used // (1024 * 1024), free // (1024 * 1024)
    except Exception:
        pass
    return None, None

def get_current_ram_usage():
    """Returns the current memory usage in MB by parsing /proc/meminfo."""
    try:
        with open('/proc/meminfo', 'r') as f:
            meminfo = f.read()

        mem_total_match = re.search(r'MemTotal:\s+(\d+)', meminfo)
        mem_available_match = re.search(r'MemAvailable:\s+(\d+)', meminfo)

        if mem_total_match and mem_available_match:
            total_kb = int(mem_total_match.group(1))
            available_kb = int(mem_available_match.group(1))
            used_kb = total_kb - available_kb
            return used_kb // 1024
    except Exception:
        pass
    return None

def check_and_cleanup_disk_space():
    """Checks disk space and performs safe cleanup if below 20GB. Aborts if still below 15GB."""
    _, free_mb = get_current_disk_usage()
    if free_mb is None:
        print_warning("Could not determine disk usage. Skipping disk cleanup check.")
        return

    if free_mb < 20480:  # Less than 20 GB
        print(f"{Colors.WARNING}⚠️  Disk space is low ({free_mb} MB). Initiating safe cleanup...{Colors.ENDC}")

        # 1. Docker & Buildah Cleanup
        try:
            print("Pruning Docker system and build caches...")
            subprocess.run(["docker", "system", "prune", "-a", "--volumes", "--force"],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            subprocess.run(["docker", "builder", "prune", "-a", "--force"],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            if shutil.which("buildah"):
                print("Pruning stale Buildah images...")
                subprocess.run(["sudo", "-n", "buildah", "rmi", "-a", "-f"],
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except Exception as e:
            print_warning(f"Failed to prune Docker/Buildah: {e}")

        # 2. Cache & Temp Cleanup
        print("Cleaning temporary files and package caches...")
        try:
            # Targeted temp cleanup
            subprocess.run("rm -rf /tmp/pip-* /tmp/npm-* /tmp/uv-* /tmp/tmp*", shell=True, stderr=subprocess.DEVNULL)

            # Root cache
            subprocess.run("rm -rf /root/.cache/pip /root/.cache/uv /root/.npm", shell=True, stderr=subprocess.DEVNULL)

            # Sudo user cache
            sudo_user = os.environ.get("SUDO_USER")
            if sudo_user:
                user_home = os.path.expanduser(f"~{sudo_user}")
                if user_home and os.path.exists(user_home):
                    subprocess.run(f"rm -rf {user_home}/.cache/pip {user_home}/.cache/uv {user_home}/.npm", shell=True, stderr=subprocess.DEVNULL)
        except Exception as e:
            print_warning(f"Failed to clean temporary files: {e}")

        # Re-check space
        _, new_free_mb = get_current_disk_usage()
        if new_free_mb is not None and new_free_mb < 15360:  # Still less than 15 GB
            print_error(f"CRITICAL: Insufficient disk space after cleanup. Only {new_free_mb} MB free, need at least 15 GB.")
            print_error("Aborting to prevent corrupted Docker builds or system crashes.")
            sys.exit(1)
        else:
            print(f"{Colors.OKGREEN}✅ Disk cleanup complete. Reclaimed space. Currently {new_free_mb} MB free.{Colors.ENDC}")

def cleanup_memory_for_core_ai():
    """Performs cleanup to free RAM before heavy AI services start."""
    print(f"{Colors.OKCYAN}🧹 Performing pre-Core AI Services cleanup to free RAM...{Colors.ENDC}")

    # Stop llamacpp-rpc jobs
    try:
        if shutil.which("nomad"):
            env = get_nomad_env()
            # Get job IDs containing 'llamacpp-rpc'
            cmd = wrap_cmd_with_nomad_group("nomad job status | awk '/llamacpp-rpc/ {print $1}'")
            result = subprocess.run(cmd, shell=True, capture_output=True, text=True, env=env)
            job_ids = result.stdout.strip().split('\n')

            for job_id in job_ids:
                if job_id:
                    print(f"Stopping job: {job_id}")
                    subprocess.run(wrap_cmd_with_nomad_group(["nomad", "job", "stop", "-purge", job_id]),
                                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=env)
    except Exception as e:
        print_warning(f"Failed to cleanup Nomad jobs: {e}")

    # Note: drop_caches requires sudo, which we might not have if running as user.
    # The original script commented out the 'sync; echo 3 > drop_caches' part,
    # so we will stick to just stopping jobs.

    subprocess.run(["free", "-h"])

def kill_if_running(pattern):
    """Kills processes matching a pattern."""
    try:
        # pgrep -f matches against full command line
        cmd = ["pgrep", "-f", pattern]
        result = subprocess.run(cmd, capture_output=True, text=True)
        if result.returncode == 0:
            pids = result.stdout.strip().split()
            if pids:
                print(f"{Colors.WARNING}⚠️  Found orphaned process matching '{pattern}'. Terminating...{Colors.ENDC}")
                subprocess.run(["kill", "-9"] + pids, stderr=subprocess.DEVNULL)
    except Exception as e:
        print_warning(f"Failed to kill process matching '{pattern}': {e}")

def purge_app_jobs_for_test_mode():
    """Stops and purges non-critical Nomad jobs during test mode."""
    if not shutil.which("nomad"):
        print_warning("'nomad' command not found. Cannot purge jobs. Skipping.")
        return

    try:
        env = get_nomad_env()
        cmd = wrap_cmd_with_nomad_group("nomad job status | awk 'NR>1 {print $1}'")
        result = subprocess.run(cmd, shell=True, capture_output=True, text=True, env=env)
        job_ids = result.stdout.strip().split('\n')

        found_jobs = False
        # Do not purge core infra jobs that subsequent tests might rely on
        excluded_jobs = ["traefik", "authentik"]

        for job_id in job_ids:
            if job_id and job_id != "No" and job_id not in excluded_jobs:
                found_jobs = True
                print(f"Stopping and purging app job: {job_id}")
                subprocess.run(wrap_cmd_with_nomad_group(["nomad", "job", "stop", "-purge", job_id]),
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=env)

        if not found_jobs:
            print("No running app jobs found to purge.")
    except Exception as e:
        print_error(f"Error purging app jobs: {e}")

def purge_nomad_jobs():
    """Stops and purges all Nomad jobs."""
    if not shutil.which("nomad"):
        print_warning("'nomad' command not found. Cannot purge jobs. Skipping.")
        return

    print(f"{Colors.WARNING}🔥 --purge-jobs flag detected. Stopping and purging all Nomad jobs...{Colors.ENDC}")
    try:
        env = get_nomad_env()
        # Get all job IDs
        cmd = wrap_cmd_with_nomad_group("nomad job status | awk 'NR>1 {print $1}'")
        result = subprocess.run(cmd, shell=True, capture_output=True, text=True, env=env)
        job_ids = result.stdout.strip().split('\n')

        found_jobs = False
        for job_id in job_ids:
            if job_id and job_id != "No": # awk might catch "No running jobs"
                found_jobs = True
                print(f"Stopping and purging job: {job_id}")
                subprocess.run(wrap_cmd_with_nomad_group(["nomad", "job", "stop", "-purge", job_id]),
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=env)

        if found_jobs:
            print(f"{Colors.OKGREEN}✅ All Nomad jobs have been purged.{Colors.ENDC}")
        else:
            print("No running Nomad jobs found to purge.")

    except Exception as e:
        print_error(f"Error purging jobs: {e}")

    # Check for orphaned processes
    print("Checking for orphaned application processes...")

    # Check if Nomad is running (if we purged, we assume it might still be running the agent,
    # but we killed the jobs. If nomad is NOT running, we definitely want to kill orphans.)

    try:
        env = get_nomad_env()
        if subprocess.run(wrap_cmd_with_nomad_group(["nomad", "node", "status"]), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=env).returncode == 0:
            pass

    except:
        pass

    # If we purged jobs, OR nomad is not running, force kill orphans.
    # If nomad IS running and we didn't purge (this function is only called if purge=True),
    # then this logic holds.

    kill_if_running("dllama-api")
    kill_if_running("/opt/pipecatapp/venv/bin/python3 /opt/pipecatapp/app.py")
    kill_if_running("bin/opencode")
    print("Process cleanup complete.")


def run_playbook(playbook_path, extra_vars, tags, verbose_level, dry_run=False):
    """Runs a single ansible playbook."""
    cmd = [".venv/bin/ansible-playbook", "-i", INVENTORY_FILE, playbook_path]

    if dry_run:
        cmd.extend(["--check", "--diff"])

    for key, value in extra_vars.items():
        cmd.extend(["--extra-vars", f"{key}={value}"])

    if tags:
        cmd.extend(["--tags", tags])

    # Add verbosity flags based on level
    if verbose_level >= 4:
        cmd.append("-vvvv")
    elif verbose_level == 3:
        cmd.append("-v")

    # Level 2 is normal ansible output (no flag needed typically, or maybe -v if one wants slightly more info?)
    # Default ansible output is decent.
    # Level 0, 1: Suppress output.

    print_task_header(f"Running task: {os.path.basename(playbook_path)}")

    if verbose_level >= 1:
        print(f"  Path: {playbook_path}")

    start_time = time.time()

    # Streaming logic
    # We want to ALWAYS capture to LOG_FILE.
    # If verbose_level >= 2, we ALSO print to stdout.

    # We open the log file in append mode.
    # Using subprocess.Popen to stream.

    # Ensure stdout flushes immediately
    env = os.environ.copy()
    env["PYTHONUNBUFFERED"] = "1"
    env["ANSIBLE_FORCE_COLOR"] = "1" # Keep colors if possible
    env["ANSIBLE_CONFIG"] = os.path.join(REPO_ROOT, "ansible.cfg")

    try:
        with open(LOG_FILE, "a") as log_file:
            # We add a header to the log file for this run
            log_file.write(f"\n--- Running Task: {playbook_path} ---\n")

            process = subprocess.Popen(
                wrap_cmd_with_nomad_group(cmd),
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT, # Merge stderr into stdout
                text=True,
                env=env,
                bufsize=1, # Line buffered
                cwd=REPO_ROOT
            )

            captured_lines = []

            for line in process.stdout:
                # Clean the line for logging/display
                # Basic carriage return handling for stream
                if "\r" in line:
                    parts = line.split("\r")
                    line = parts[-1] if parts[-1] != "\n" and parts[-1] != "" else (parts[-2] + "\n" if len(parts) > 1 else line)

                # Strip ANSI sequences
                import re
                ansi_escape = re.compile(r'\x1B(?:[@-Z\\-_]|\[[0-?]*[ -/]*[@-~])')
                clean_line = ansi_escape.sub('', line)

                # Write to log
                log_file.write(clean_line)

                # If verbose, write to stdout
                if verbose_level >= 2:
                    sys.stdout.write(line)
                elif verbose_level < 2:
                    # Keep a small buffer in case of error?
                    # If error happens, we might want to dump the last N lines or point to the log.
                    # The user said "highlight when errors occur... running list of warnings and errors".
                    # We can store everything in memory if it's not too huge, or just rely on the file.
                    captured_lines.append(line)

            process.wait()
            return_code = process.returncode

    except Exception as e:
        print_error(f"Failed to execute playbook: {e}")
        sys.exit(1)

    duration = time.time() - start_time
    print(f"Task finished in {duration:.2f}s")

    if return_code != 0:
        print_error(f"Task '{playbook_path}' failed.")

        # If we suppressed output, dump the relevant parts now
        if verbose_level < 2:
            print(f"{Colors.WARNING}--- Task Output (Last 50 lines) ---{Colors.ENDC}")
            # Dump last 50 lines from capture
            for line in captured_lines[-50:]:
                sys.stdout.write(line)
            print(f"{Colors.WARNING}--- End Task Output ---{Colors.ENDC}")

            # --- Smart Error Parsing ---
            last_task = "Unknown Task"
            error_details = []
            capturing_error = False

            for line in captured_lines:
                # Capture the last TASK header we saw
                if line.startswith("TASK ["):
                    last_task = line.strip()
                    capturing_error = False
                    error_details = [] # Reset error details for new task
                # Capture fatal or error lines
                elif "fatal:" in line or "ERROR!" in line:
                    capturing_error = True
                    error_details.append(line.strip())
                elif capturing_error and line.strip():
                    # Capture subsequent lines of the error block (often indented)
                    if line.startswith(" ") or line.startswith("	"):
                        error_details.append(line.strip())
                    elif "MSG:" in line:
                         error_details.append(line.strip())
                    else:
                        capturing_error = False # Stop if it's a new top-level un-indented log (not part of the error block)

            print(f"\n{Colors.FAIL}{Colors.BOLD}=== Parsed Error Summary ==={Colors.ENDC}")
            print(f"{Colors.BOLD}Failed Task:{Colors.ENDC} {last_task}")
            print(f"{Colors.BOLD}Reason:{Colors.ENDC}")
            if error_details:
                for err_line in error_details:
                    print(f"  {err_line}")
            else:
                print("  Could not explicitly parse error details. Please check the logs above.")
            print(f"{Colors.FAIL}{Colors.BOLD}============================{Colors.ENDC}\n")

            print(f"Full log available in: {LOG_FILE}")

        sys.exit(return_code)

    print(f"{Colors.OKGREEN}✅ Task '{playbook_path}' completed successfully.{Colors.ENDC}")
    # Guard against silent no-ops where Ansible matched zero tasks (e.g. stale --tags)
    if captured_lines:
        recap_seen = False
        recap_has_hosts = False
        for raw_line in captured_lines:
            stripped = raw_line.strip()
            if stripped.startswith("PLAY RECAP"):
                recap_seen = True
                continue
            if recap_seen and stripped and ":" in stripped and "ok=" in stripped:
                recap_has_hosts = True
                break
        if recap_seen and not recap_has_hosts:
            print_warning(
                f"Task '{playbook_path}' matched zero hosts/tasks in PLAY RECAP "
                "(check --tags or inventory)."
            )

def wait_for_async_tasks():
    """Waits for any background Ansible async tasks to complete."""
    async_dir = os.path.expanduser("~/.ansible_async")
    if not os.path.exists(async_dir):
        return

    print_header("Checking for background Async Tasks")

    while True:
        pending_job_ids = []
        files = glob.glob(os.path.join(async_dir, "*"))

        for fpath in files:
            try:
                with open(fpath, 'r') as f:
                    data = json.load(f)

                # If explicitly finished, ignore
                if data.get('finished') == 1:
                    continue

                # Check if PID is still alive
                pid = data.get('pid')
                if pid:
                    try:
                        os.kill(pid, 0)
                        # Process exists
                        pending_job_ids.append(os.path.basename(fpath))
                    except OSError:
                        # Process dead, likely crashed or finished without updating file?
                        pass
            except Exception:
                pass

        if not pending_job_ids:
            print(f"{Colors.OKGREEN}✅ All async tasks completed.{Colors.ENDC}")
            break

        print(f"⏳ Waiting for {len(pending_job_ids)} async task(s) to complete: {', '.join(pending_job_ids)}")
        time.sleep(2)

def print_summary():
    """Prints a summary of warnings and errors."""
    if not WARNINGS and not ERRORS:
        return

    print_header("Summary of Warnings and Errors")

    if WARNINGS:
        print(f"\n{Colors.WARNING}{Colors.BOLD}Warnings:{Colors.ENDC}")
        for w in WARNINGS:
            print(f"  • {w}")

    if ERRORS:
        print(f"\n{Colors.FAIL}{Colors.BOLD}Errors:{Colors.ENDC}")
        for e in ERRORS:
            print(f"  • {e}")
    print("\n")




def get_primary_ip():
    # Check for tailscale0 first, matching ansible's logic
    import subprocess
    try:
        result = subprocess.run(['ip', '-4', 'addr', 'show', 'tailscale0'], capture_output=True, text=True)
        if result.returncode == 0:
            for line in result.stdout.split('\n'):
                if 'inet ' in line:
                    return line.strip().split(' ')[1].split('/')[0]
    except Exception:
        pass

    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(('10.255.255.255', 1))
        IP = s.getsockname()[0]
    except Exception:
        IP = '127.0.0.1'
    finally:
        s.close()
    return IP

def evaluate_condition(cond, variables):
    """
    Evaluates basic Ansible/Jinja2 `when` condition strings against current variables.
    Supports list structures, 'node_tier in ...', and 'variable | default(val)' checks.
    """
    if not cond:
        return True
    if isinstance(cond, list):
        return all(evaluate_condition(c, variables) for c in cond)
    if not isinstance(cond, str):
        return bool(cond)

    cond = cond.strip()

    # 1. Handle node_tier in [...]
    node_tier_match = re.search(r"node_tier\s+in\s+\[([^\]]+)\]", cond)
    if node_tier_match:
        tier_list_str = node_tier_match.group(1)
        tiers = [t.strip().strip("'\"") for t in tier_list_str.split(",")]
        current_tier = variables.get("node_tier", "mid")
        return current_tier in tiers

    # 2. Handle enable_XXX | default(true) or enable_XXX | default(false)
    default_match = re.search(r"(\w+)\s*\|\s*default\((true|false)\)", cond, re.IGNORECASE)
    if default_match:
        var_name = default_match.group(1)
        default_val = default_match.group(2).lower() == "true"
        val = variables.get(var_name, default_val)
        if isinstance(val, str):
            return val.lower() in ("true", "1", "yes")
        return bool(val)

    # 3. Handle simple variables (e.g. "deploy_full_stack")
    if re.match(r"^[a-zA-Z_][a-zA-Z0-9_]*$", cond):
        if cond in variables:
            val = variables[cond]
            if isinstance(val, str):
                return val.lower() in ("true", "1", "yes")
            return bool(val)
        return False

    return True


def extract_executed_roles(playbook_path, variables):
    """
    Parses a playbook YAML file and extracts roles/services that are executed.
    """
    if not os.path.exists(playbook_path):
        return []

    try:
        with open(playbook_path, 'r') as f:
            plays = yaml.safe_load(f)
    except Exception as e:
        print_warning(f"Failed to parse playbook {playbook_path} for roles: {e}")
        return []

    if not isinstance(plays, list):
        return []

    roles_found = []

    for play in plays:
        if not isinstance(play, dict):
            continue

        # Check play-level when condition if any
        play_when = play.get("when")
        if play_when and not evaluate_condition(play_when, variables):
            continue

        # 1. Parse play-level roles list
        roles_list = play.get("roles")
        if roles_list and isinstance(roles_list, list):
            for r in roles_list:
                role_name = None
                role_cond = None
                if isinstance(r, str):
                    role_name = r
                elif isinstance(r, dict):
                    role_name = r.get("role")
                    role_cond = r.get("when")

                if role_name:
                    if not role_cond or evaluate_condition(role_cond, variables):
                        if role_name not in roles_found:
                            roles_found.append(role_name)

        # 2. Parse tasks list for include_role or import_role
        def recurse_tasks(tasks):
            if not isinstance(tasks, list):
                return
            for t in tasks:
                if not isinstance(t, dict):
                    continue

                # Check task-level when condition
                task_when = t.get("when")
                if task_when and not evaluate_condition(task_when, variables):
                    continue

                # Check include_role / import_role
                for ir_key in ("ansible.builtin.include_role", "include_role", "ansible.builtin.import_role", "import_role"):
                    if ir_key in t:
                        ir_val = t[ir_key]
                        if isinstance(ir_val, dict):
                            role_name = ir_val.get("name")
                            if role_name == "{{ role_name }}" and "loop" in t:
                                loop_list = t["loop"]
                                if isinstance(loop_list, list):
                                    for item in loop_list:
                                        if isinstance(item, str) and item not in roles_found:
                                            roles_found.append(item)
                            elif isinstance(role_name, str) and not role_name.startswith("{"):
                                if role_name not in roles_found:
                                    roles_found.append(role_name)
                        elif isinstance(ir_val, str) and not ir_val.startswith("{"):
                            if ir_val not in roles_found:
                                roles_found.append(ir_val)

                # Recurse into blocks
                if "block" in t:
                    recurse_tasks(t["block"])

        for task_key in ("tasks", "pre_tasks", "post_tasks"):
            tasks_list = play.get(task_key)
            if tasks_list:
                recurse_tasks(tasks_list)

    return roles_found


def print_final_status(args, executed_playbooks):
    print_header("Final Status Report")

    # Determine stack mode
    if args.deploy_full_stack:
        stack_mode = "Full"
    elif args.deploy_partial_stack:
        stack_mode = "Partial"
    elif args.deploy_minimal_stack:
        stack_mode = "Minimal"
    else:
        stack_mode = "Infrastructure Only"

    # 1. Node Role & Configuration info
    print(f"{Colors.BOLD}Node Role:{Colors.ENDC} {args.role}")
    print(f"{Colors.BOLD}Deployment Tier:{Colors.ENDC} {args.tier}")
    print(f"{Colors.BOLD}Stack Profile:{Colors.ENDC} {stack_mode}")

    if args.role == "worker" and args.controller_ip:
        print(f"{Colors.BOLD}Controller IP:{Colors.ENDC} {args.controller_ip}")
    elif args.role == "controller" or args.role == "all":
        print(f"{Colors.BOLD}Controller IP:{Colors.ENDC} This node is the controller.")

    # 2. Access IPs
    ip = get_primary_ip()
    global_vars = load_global_vars()
    nomad_port = global_vars.get("nomad_http_port", 4646)
    consul_port = global_vars.get("consul_http_port", 8500)
    pipecat_port = global_vars.get("pipecat_port", 8007)
    print(f"\n{Colors.BOLD}Access Interfaces:{Colors.ENDC}")
    print(f"  • {Colors.OKCYAN}Node IP Address:{Colors.ENDC} {ip}")

    ssl_cert = os.getenv("SSL_CERTFILE")
    pipecat_scheme = "https" if (ssl_cert and os.path.exists(ssl_cert)) else "http"
    interfaces = [
        ("Nomad UI", nomad_port, f"https://{ip}:{nomad_port}", True),
        ("Consul UI", consul_port, f"https://{ip}:{consul_port}", True),
        ("Pipecat App", pipecat_port, f"{pipecat_scheme}://{ip}:{pipecat_port}", stack_mode != "Infrastructure Only"),
        ("Monitor UI", pipecat_port, f"{pipecat_scheme}://{ip}:{pipecat_port}/monitor", stack_mode != "Infrastructure Only"),
        ("3D Cluster Viz", pipecat_port, f"{pipecat_scheme}://{ip}:{pipecat_port}/cluster_viz", stack_mode != "Infrastructure Only"),
    ]

    for name, port, url, should_be_active in interfaces:
        is_open = check_port_open(ip, port)
        if is_open:
            status = f"{Colors.OKGREEN}(Active){Colors.ENDC}"
        else:
            if not should_be_active:
                status = f"{Colors.WARNING}(Skipped - Profile: {stack_mode}){Colors.ENDC}"
            else:
                status = f"{Colors.FAIL}(Inactive){Colors.ENDC}"
        print(f"  • {Colors.OKCYAN}{name:<15}:{Colors.ENDC} {url:<25} {status}")

    # 3. Intended Services
    # Build variables to evaluate conditions during role extraction
    variables = load_global_vars()
    if hasattr(args, "tier") and args.tier:
        variables["node_tier"] = args.tier
    else:
        variables["node_tier"] = "mid"

    if hasattr(args, "deploy_full_stack") and args.deploy_full_stack:
        variables["deploy_full_stack"] = "true"
    if hasattr(args, "deploy_partial_stack") and args.deploy_partial_stack:
        variables["deploy_partial_stack"] = "true"
    if hasattr(args, "deploy_minimal_stack") and args.deploy_minimal_stack:
        variables["deploy_minimal_stack"] = "true"

    # Default flags from app_services.yaml
    for key, val in [
        ("enable_mqtt", True),
        ("enable_zigbee2mqtt", True),
        ("enable_provisioning_api", True),
        ("enable_frigate", False),
        ("enable_influxdb", True),
        ("enable_telegraf", True),
        ("enable_paddler", False)
    ]:
        if key not in variables:
            variables[key] = val

    print(f"\n{Colors.BOLD}Executed Playbooks (Intended Configuration):{Colors.ENDC}")
    for pb in executed_playbooks:
        print(f"  • {os.path.basename(pb)}")
        # Dynamically extract and list executed roles/services (like pipecatapp) under each playbook
        roles = extract_executed_roles(pb, variables)
        for role in roles:
            print(f"    - {role}")

    # 4. Running System Services
    print(f"\n{Colors.BOLD}System Services Status:{Colors.ENDC}")

    potential_services = [
        "nomad", "consul", "docker", "headscale",
        "seaweedfs-redis", "weed-master", "weed-volume", "weed-filer", "weed-mount",
        "provisioning-api", "power-agent", "paddler-balancer",
        "paddler-agent", "librarian", "spacedrive",
        "unified_fs", "tpm-ssh-agent"
    ]
    core_services = ["nomad", "consul", "docker"]

    for svc in potential_services:
        try:
            # First check if the service exists
            check_exists = subprocess.run(["systemctl", "list-unit-files", f"{svc}.service"], capture_output=True, text=True)
            if check_exists.returncode != 0 or "0 unit files listed" in check_exists.stdout:
                if svc in core_services:
                    print(f"  • {svc.capitalize()}: {Colors.WARNING}Not Installed{Colors.ENDC}")
                continue

            result = subprocess.run(["systemctl", "is-active", svc], capture_output=True, text=True)
            status = result.stdout.strip()
            if status == "active":
                print(f"  • {svc.capitalize()}: {Colors.OKGREEN}Active{Colors.ENDC}")
            else:
                print(f"  • {svc.capitalize()}: {Colors.FAIL}{status}{Colors.ENDC}")
        except FileNotFoundError:
            if svc in core_services:
                print(f"  • {svc.capitalize()}: {Colors.WARNING}systemctl not found{Colors.ENDC}")

    # 5. Running Nomad Jobs
    try:
        # Check if nomad is reachable
        env = get_nomad_env(ip)
        result = subprocess.run(["nomad", "job", "status", "-short"], capture_output=True, text=True, env=env)

        # If it fails, fallback to 127.0.0.1 in case nomad is only bound locally
        if result.returncode != 0:
            env = get_nomad_env("127.0.0.1")
            result = subprocess.run(["nomad", "job", "status", "-short"], capture_output=True, text=True, env=env)

        if result.returncode == 0 and result.stdout.strip():
            print(f"\n{Colors.BOLD}Running Nomad Jobs:{Colors.ENDC}")
            lines = result.stdout.strip().split('\n')
            for line in lines:
                if line.strip():
                    print(f"  • {line.strip()}")
        elif result.returncode == 0:
            print(f"\n{Colors.BOLD}Running Nomad Jobs:{Colors.ENDC} None")
        else:
            print(f"\n{Colors.BOLD}Running Nomad Jobs:{Colors.ENDC} {Colors.FAIL}Unable to query Nomad (is it running?){Colors.ENDC}")
    except FileNotFoundError:
        pass # nomad not installed or in path

    print("\n")

# --- Main Execution ---

def main():
    parser = argparse.ArgumentParser(description="Hybrid Architecture Provisioning Script")
    parser.add_argument("--role", default="all", choices=["all", "controller", "worker"], help="Role of this node")
    parser.add_argument("--controller-ip", help="IP of the controller (required for workers)")
    parser.add_argument("--tags", help="Ansible tags to run")
    parser.add_argument("--user", default="pipecatapp", dest="target_user", help="Target user for Ansible")
    parser.add_argument("--github-ssh-user", action="append", default=[], help="GitHub username to import SSH keys for. Can be used multiple times.")
    parser.add_argument("--debug", action="store_true", help="Enable verbose logging (Legacy flag)")
    parser.add_argument("--verbose", type=int, default=0, help="Verbosity level (0-4)")
    parser.add_argument("--continue", action="store_true", dest="continue_run", help="Resume from last state")

    # Pass-through flags that are handled as extra-vars
    parser.add_argument("--benchmark", action="store_true", help="Run benchmarks")
    parser.add_argument("--external-model-server", action="store_true", help="Skip model downloads")
    parser.add_argument("--leave-services-running", action="store_true", help="Don't cleanup Nomad/Consul")
    parser.add_argument("--purge-jobs", action="store_true", help="Purge Nomad jobs (handled by wrapper mostly, but var passed)")
    parser.add_argument("--only-purge", action="store_true", help="Only purge jobs and exit (requires --purge-jobs)")
    parser.add_argument("--test-mode", action="store_true", help="Test mode: Purges application jobs after they are deployed to save memory during testing.")
    parser.add_argument("--dry-run", action="store_true", help="Perform a dry run to validate playbooks without applying changes.")
    parser.add_argument("--only-status", action="store_true", help="Only print status and exit")
    parser.add_argument("--deploy-docker", action="store_true", help="Deploy via Docker")
    parser.add_argument("--run-local", action="store_true", help="Deploy via raw_exec")
    parser.add_argument("--home-assistant-debug", action="store_true", help="Debug Home Assistant")
    parser.add_argument("--watch", help="Pause for inspection after target")
    parser.add_argument("--deploy-full-stack", action="store_true", help="Deploy the full application stack instead of just infrastructure")
    parser.add_argument("--deploy-partial-stack", action="store_true", help="Deploy a partial application stack (e.g. 4-8B models) for mid-tier worker nodes")
    parser.add_argument("--deploy-minimal-stack", action="store_true", help="Deploy a minimal application stack (e.g. kiosk, audio) for low resource nodes")
    parser.add_argument("--tier", default="mid", choices=["edge", "mid", "core"], help="Specify the node tier")

    args, _ = parser.parse_known_args()

    # Consolidate debug flag into verbose level
    if args.debug and args.verbose == 0:
        args.verbose = 4

    verbose_level = args.verbose

    print_header("Provisioning Started")
    if verbose_level > 0:
        print(f"Verbosity Level: {verbose_level}")

    # --- Status Action ---
    if args.only_status:
        print_final_status(args, executed_playbooks=[])
        sys.exit(0)

    # --- Validation ---
    if args.role == "worker" and not args.controller_ip:
        print_error("--controller-ip is required when using --role=worker")
        sys.exit(1)

    # --- Pre-Provisioning Actions ---
    if args.purge_jobs:
        purge_nomad_jobs()
        if args.only_purge:
            print(f"{Colors.OKGREEN}✅ Purge complete. Exiting as requested.{Colors.ENDC}")
            sys.exit(0)

    # --- Build Extra Vars ---
    extra_vars = {
        "target_user": args.target_user
    }

    if args.github_ssh_user:
        extra_vars["github_ssh_users"] = json.dumps(args.github_ssh_user)

    if args.role == "worker":
        extra_vars["controller_ip"] = args.controller_ip

    if args.deploy_full_stack:
        extra_vars["deploy_full_stack"] = "true"

    if args.deploy_partial_stack:
        extra_vars["deploy_partial_stack"] = "true"

    if args.deploy_minimal_stack:
        extra_vars["deploy_minimal_stack"] = "true"

    if args.benchmark:
        extra_vars["run_benchmarks"] = "true"
    if args.external_model_server:
        extra_vars["external_model_server"] = "true"
    if args.purge_jobs:
        extra_vars["purge_jobs"] = "true"
    if args.leave_services_running:
        extra_vars["cleanup_services"] = "false"
        print(f"{Colors.OKGREEN}✅ --leave-services-running detected. Nomad and Consul data will not be cleaned up.{Colors.ENDC}")
    else:
        extra_vars["cleanup_services"] = "true"
        print(f"{Colors.OKCYAN}🧹 Nomad and Consul data will be cleaned up by default.{Colors.ENDC}")

    if args.deploy_docker:
        extra_vars["pipecat_deployment_style"] = "docker"
    if args.tier:
        extra_vars["node_tier"] = args.tier
    if args.run_local:
        extra_vars["pipecat_deployment_style"] = "raw_exec"
    if args.watch:
        extra_vars["watch_target"] = args.watch

    # --- Determine Manifest ---
    if args.role == "all":
        manifest_file = "playbook.yaml"
    elif args.role == "controller":
        manifest_file = "playbooks/controller.yaml"
    elif args.role == "worker":
        manifest_file = "playbooks/worker.yaml"

    manifest_path = os.path.join(REPO_ROOT, manifest_file)
    print(f"Loading tasks from: {manifest_file}")

    playbooks = load_playbooks_from_manifest(manifest_path)

    # --- State Management ---
    start_index = 0
    if args.continue_run:
        if os.path.exists(STATE_FILE):
            with open(STATE_FILE, 'r') as f:
                start_index = int(f.read().strip()) + 1
            print(f"{Colors.BOLD}{Colors.OKCYAN}🔄 Resuming from task {start_index} ({os.path.basename(playbooks[min(start_index, len(playbooks)-1)]['path'])}){Colors.ENDC}")
        else:
            print(f"{Colors.OKBLUE}ℹ️  --continue flag set but no state file found. Starting from 0.{Colors.ENDC}")
    else:
        if os.path.exists(STATE_FILE):
            try:
                os.remove(STATE_FILE)
            except OSError:
                pass

    # --- Execution Loop ---
    executed_playbooks = []
    for i, pb in enumerate(playbooks):
        # In worker.yaml, playbooks use {{ playbook_dir }}
        normalized_path = pb['path'].replace("{{ playbook_dir }}", "playbooks")

        if i < start_index:
            # Shorten path for display
            display_path = os.path.basename(normalized_path)
            print(f"{Colors.OKBLUE}⏭️  Skipping completed: {display_path}{Colors.ENDC}")
            continue

        pb_path = os.path.join(REPO_ROOT, normalized_path)

        # --- Hooks / Smart Logic ---

        # Check deployment mode (infrastructure vs application stack)
        app_services_playbooks = [
            "playbooks/services/app_services.yaml",
            "playbooks/services/monitoring.yaml",
            "playbooks/services/seed_models_to_ipfs.yaml",
            "playbooks/services/model_services.yaml",
            "playbooks/services/core_ai_services.yaml",
            "playbooks/services/ai_experts.yaml",
            "playbooks/services/training_services.yaml",
            "playbooks/services/distributed_compute.yaml",
            "playbooks/services/streaming_services.yaml",
            "playbooks/services/self_improve.yaml",
            "playbooks/services/final_verification.yaml",
        ]

        # Define what constitutes a "partial" stack
        partial_stack_playbooks = [
            "playbooks/services/app_services.yaml",
            "playbooks/services/monitoring.yaml",
            "playbooks/services/seed_models_to_ipfs.yaml",
            "playbooks/services/model_services.yaml",
            "playbooks/services/core_ai_services.yaml",
            "playbooks/services/ai_experts.yaml",
            "playbooks/services/self_improve.yaml",
        ]

        # Define what constitutes a "minimal" stack
        minimal_stack_playbooks = [
            "playbooks/services/app_services.yaml", # Needed for basic app connectivity, audio, kiosk
            "playbooks/services/monitoring.yaml",   # Needed for health checks and status
        ]

        if normalized_path in app_services_playbooks:
            if args.deploy_full_stack:
                print(f"{Colors.OKCYAN}ℹ️  Including playbook '{os.path.basename(normalized_path)}' because full stack mode is enabled.{Colors.ENDC}")
            elif args.deploy_partial_stack and normalized_path in partial_stack_playbooks:
                print(f"{Colors.OKCYAN}ℹ️  Including playbook '{os.path.basename(normalized_path)}' because partial stack mode is enabled.{Colors.ENDC}")
            elif args.deploy_minimal_stack and normalized_path in minimal_stack_playbooks:
                print(f"{Colors.OKCYAN}ℹ️  Including playbook '{os.path.basename(normalized_path)}' because minimal stack mode is enabled.{Colors.ENDC}")
            else:
                # Skip
                display_path = os.path.basename(normalized_path)
                if args.deploy_partial_stack:
                    mode_reason = "not part of partial stack"
                elif args.deploy_minimal_stack:
                    mode_reason = "not part of minimal stack"
                else:
                    mode_reason = "infrastructure only mode"
                print(f"{Colors.OKCYAN}⏭️  Skipping application playbook ({mode_reason}): {display_path}{Colors.ENDC}")
                continue
        else:
            print(f"{Colors.OKCYAN}ℹ️  Including playbook '{os.path.basename(normalized_path)}' as a core infrastructure dependency.{Colors.ENDC}")

        # Wait for ports before app services
        # if "app_services.yaml" in normalized_path:
        #     global_vars = load_global_vars()
        #     pipecat_port = global_vars.get("pipecat_port", 8007)
        #     router_port = global_vars.get("router_port", 8081)
        #     mqtt_port = global_vars.get("mqtt_port", 1883)
        #     wait_for_ports_freed([pipecat_port, router_port, mqtt_port])  # Disabled as these are Nomad-managed

        # Cleanup before Core AI
        if "core_ai_services.yaml" in normalized_path:
            cleanup_memory_for_core_ai()
            check_and_cleanup_disk_space()

        # --- Profiling Before ---
        ram_before = get_current_ram_usage()
        disk_used_before, _ = get_current_disk_usage()

        # --- Run ---
        run_playbook(pb_path, extra_vars, args.tags, verbose_level, dry_run=args.dry_run)
        executed_playbooks.append(pb_path)

        # --- Test Mode Purge ---
        if args.test_mode and os.path.basename(pb_path) in [
            "monitoring.yaml",
            "model_services.yaml",
            "core_ai_services.yaml",
            "ai_experts.yaml",
            "training_services.yaml",
            "distributed_compute.yaml",
            "streaming_services.yaml",
            "app_services.yaml"
        ]:
            print(f"{Colors.WARNING}🧪 Test Mode: Purging jobs after {os.path.basename(pb_path)} to save memory...{Colors.ENDC}")
            purge_app_jobs_for_test_mode()

        # --- Profiling After ---
        ram_after = get_current_ram_usage()
        disk_used_after, disk_free_after = get_current_disk_usage()

        output_parts = []
        if ram_before is not None and ram_after is not None:
            ram_delta = ram_after - ram_before
            ram_delta_str = f"+{ram_delta} MB" if ram_delta >= 0 else f"{ram_delta} MB"
            output_parts.append(f"RAM: {ram_after} MB ({ram_delta_str})")

        if disk_used_before is not None and disk_used_after is not None and disk_free_after is not None:
            disk_delta = disk_used_after - disk_used_before
            disk_delta_str = f"+{disk_delta} MB" if disk_delta >= 0 else f"{disk_delta} MB"
            output_parts.append(f"Disk Used: {disk_used_after} MB ({disk_delta_str})")
            output_parts.append(f"Disk Free: {disk_free_after} MB")

        if output_parts:
            print(f"{Colors.OKCYAN}📊 {' | '.join(output_parts)} after running {os.path.basename(pb_path)}{Colors.ENDC}")

        # Save State
        with open(STATE_FILE, 'w') as f:
            f.write(str(i))

    # Wait for any background/async tasks (like home-assistant)
    wait_for_async_tasks()

    print_header("Provisioning Complete")
    print(f"{Colors.OKGREEN}✅ All tasks completed successfully.{Colors.ENDC}")

    print_summary()
    print_final_status(args, executed_playbooks)

if __name__ == "__main__":
    main()
