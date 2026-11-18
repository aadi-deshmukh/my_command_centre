"""
Shared cross-platform lifecycle management utilities and CLI for My Command Centre.

Reuses centralised path and configuration primitives from database.py while keeping
installer/launcher orchestration (readiness polling, plist/VBS generation, port diagnostics,
process identity verification, duplicate-launch prevention, and graceful shutdown) separate
from database and web application runtime code.
"""

import argparse
import contextlib
import ctypes
import ctypes.util
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
import json
import ntpath
import os
import plistlib
import posixpath
import re
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
from typing import Any, Dict, List, Mapping, Optional, Tuple
import urllib.error
import urllib.request
import uuid

import database

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8000
DEFAULT_URL = f"http://{DEFAULT_HOST}:{DEFAULT_PORT}/"
PID_FILENAME = "server.pid"
LAUNCH_LOCK_FILENAME = ".launch.lock"
DEFAULT_LOCK_TIMEOUT = 30.0
DEFAULT_READY_TIMEOUT = 15.0
DEFAULT_READY_INTERVAL = 0.25
DEFAULT_GRACE_TIMEOUT = 5.0
DEFAULT_FORCE_TIMEOUT = 2.0

WINDOWS_CREATE_NO_WINDOW = 0x08000000
WINDOWS_DETACHED_PROCESS = 0x00000008
WINDOWS_CREATE_NEW_PROCESS_GROUP = 0x00000200

_LAUNCH_LOCKS_GUARD = threading.Lock()
_LAUNCH_THREAD_LOCKS: Dict[str, threading.Lock] = {}


@dataclass(frozen=True)
class ProcessInfo:
    pid: int
    alive: bool
    start_time: Optional[str] = None
    command: Optional[str] = None
    args: Optional[Tuple[str, ...]] = None


@dataclass(frozen=True)
class IdentityVerification:
    verified: bool
    reason: str
    process: Optional[ProcessInfo] = None


@dataclass(frozen=True)
class PortStatus:
    port: int
    occupied: bool
    owner: str  # "free" | "self" | "conflict"
    pids: List[int]
    message: str
    conflicting_commands: List[str]


@dataclass(frozen=True)
class StopResult:
    status: str  # "already_stopped" | "stopped_gracefully" | "stopped_forcefully" | "refused_unverified"
    pid: Optional[int]
    message: str


@dataclass(frozen=True)
class StartResult:
    status: str  # "started" | "already_running"
    pid: Optional[int]
    message: str


def resolve_all_paths(
    *,
    data_dir: Optional[str] = None,
    app_dir: Optional[str] = None,
    env: Optional[Mapping[str, str]] = None,
    platform: Optional[str] = None,
    os_name: Optional[str] = None,
) -> Dict[str, str]:
    """Resolves authoritative persistent and application paths using database.resolve_data_dir."""
    active_platform = sys.platform if platform is None else platform
    active_os_name = os.name if os_name is None else os_name
    is_windows = active_os_name == "nt" or active_platform == "win32"
    path_mod = ntpath if is_windows else posixpath

    if app_dir is not None:
        base_dir = path_mod.normpath(app_dir) if (is_windows and os.name != "nt") else os.path.abspath(app_dir)
    else:
        base_dir = database.BASE_DIR

    if data_dir is not None:
        resolved_data = (
            path_mod.normpath(data_dir)
            if (is_windows and os.name != "nt")
            else os.path.abspath(data_dir)
        )
    else:
        resolved_data = database.resolve_data_dir(
            env=env, platform=active_platform, os_name=active_os_name
        )

    return {
        "BASE_DIR": base_dir,
        "DATA_DIR": resolved_data,
        "DB_FILE": path_mod.join(resolved_data, database.DB_FILENAME),
        "CONFIG_FILE": path_mod.join(resolved_data, database.CONFIG_FILENAME),
        "LOG_DIR": path_mod.join(resolved_data, "logs"),
        "BACKUP_DIR": path_mod.join(resolved_data, "backups"),
        "LEGACY_DB_FILE": path_mod.join(base_dir, database.DB_FILENAME),
        "LEGACY_CONFIG_FILE": path_mod.join(base_dir, database.CONFIG_FILENAME),
        "PID_FILE": path_mod.join(resolved_data, PID_FILENAME),
    }


def _sync_database_paths(data_dir: Optional[str] = None, app_dir: Optional[str] = None) -> Dict[str, str]:
    """Updates database module paths cleanly when overrides are supplied."""
    resolved_data = data_dir
    if resolved_data is None and os.environ.get(database.DATA_DIR_ENV_VAR, "").strip():
        resolved_data = database.resolve_data_dir()
    database.refresh_data_paths(data_dir=resolved_data, base_dir=app_dir)
    return resolve_all_paths(data_dir=database.DATA_DIR, app_dir=database.BASE_DIR)


def get_effective_app_name(
    *, data_dir: Optional[str] = None, app_dir: Optional[str] = None
) -> Tuple[str, bool]:
    """
    Returns (app_display_name, is_configured) respecting Stage B precedence:
    1. DATA_DIR/.config.env (authoritative once present)
    2. BASE_DIR/.config.env (legacy fallback prior to migration)
    3. Default 'My Command Centre'
    """
    _sync_database_paths(data_dir=data_dir, app_dir=app_dir)
    if os.path.exists(database.CONFIG_FILE):
        name = database.parse_config_app_name(database.CONFIG_FILE)
        if name and name.strip():
            return name.strip(), True
        return "My Command Centre", False
    if os.path.exists(database.LEGACY_CONFIG_FILE):
        name = database.parse_config_app_name(database.LEGACY_CONFIG_FILE)
        if name and name.strip():
            return name.strip(), True
    return "My Command Centre", False


def set_app_name_safe(
    name: str,
    *,
    data_dir: Optional[str] = None,
    app_dir: Optional[str] = None,
    overwrite_existing: bool = False,
) -> Tuple[str, bool]:
    """
    Safely persists APP_DISPLAY_NAME into DATA_DIR/.config.env without touching BASE_DIR/.config.env.
    Preserves an already-configured DATA_DIR/.config.env unless overwrite_existing=True.
    Returns (effective_name, was_written).
    """
    if not isinstance(name, str) or not name.replace("\r", "").replace("\n", "").strip():
        raise ValueError("Application display name must not be empty.")

    _sync_database_paths(data_dir=data_dir, app_dir=app_dir)
    database.ensure_data_dirs()
    database.migrate_config_if_needed()

    if not overwrite_existing and os.path.exists(database.CONFIG_FILE):
        existing = database.parse_config_app_name(database.CONFIG_FILE)
        if existing and existing.strip():
            return existing.strip(), False

    written_name = database.write_config_app_name_atomic(name)
    return written_name, True


def wait_for_readiness(
    url: str = DEFAULT_URL,
    timeout: float = DEFAULT_READY_TIMEOUT,
    interval: float = DEFAULT_READY_INTERVAL,
) -> Tuple[bool, str]:
    """Polls an HTTP endpoint until it returns HTTP 200 or the timeout expires."""
    if not url.startswith(("http://", "https://")):
        raise ValueError("Readiness URL must use http:// or https://")
    if timeout < 0:
        raise ValueError("Timeout must be non-negative")

    deadline = time.monotonic() + timeout
    last_error = "no attempt completed"

    while True:
        remaining = deadline - time.monotonic()
        attempt_timeout = min(max(remaining, 0.2), 2.0) if timeout > 0 else 0.5
        req = urllib.request.Request(url, method="GET")
        try:
            with urllib.request.urlopen(req, timeout=attempt_timeout) as resp:
                status = getattr(resp, "status", None) or resp.getcode()
                if status == 200:
                    return True, f"Server is ready at {url} (HTTP 200)."
                last_error = f"HTTP {status}"
        except urllib.error.HTTPError as exc:
            last_error = f"HTTP {exc.code}"
        except (urllib.error.URLError, ConnectionError, TimeoutError, OSError) as exc:
            reason = getattr(exc, "reason", None)
            last_error = str(reason if reason is not None else exc)

        if time.monotonic() >= deadline:
            return False, f"Timed out after {timeout:.1f}s waiting for {url} (last status: {last_error})."

        sleep_for = min(interval, max(0.0, deadline - time.monotonic()))
        if sleep_for > 0:
            time.sleep(sleep_for)


def _plist_needs_data_dir_env(env: Mapping[str, str], explicit_data_dir: Optional[str]) -> bool:
    if env.get(database.DATA_DIR_ENV_VAR, "").strip():
        return True
    if explicit_data_dir is not None:
        return True
    return False


def generate_macos_plist_bytes(
    *,
    app_dir: Optional[str] = None,
    data_dir: Optional[str] = None,
    label: Optional[str] = None,
    python_bin: Optional[str] = None,
    env: Optional[Mapping[str, str]] = None,
) -> bytes:
    """Builds and validates XML bytes for a per-user macOS launchd LaunchAgent plist."""
    active_env = os.environ if env is None else env
    abs_app_dir = os.path.abspath(app_dir or database.BASE_DIR)
    abs_data_dir = os.path.abspath(
        data_dir if data_dir is not None else database.resolve_data_dir(env=active_env)
    )
    resolved_label = label or f"com.{active_env.get('USER', 'user')}.commandcentre"
    resolved_python = os.path.abspath(
        python_bin if python_bin is not None else os.path.join(abs_app_dir, ".venv", "bin", "python")
    )
    log_dir = os.path.join(abs_data_dir, "logs")

    plist_dict: Dict[str, Any] = {
        "Label": resolved_label,
        "ProgramArguments": [
            resolved_python,
            "-m",
            "uvicorn",
            "app:app",
            "--app-dir",
            abs_app_dir,
            "--host",
            DEFAULT_HOST,
            "--port",
            str(DEFAULT_PORT),
        ],
        "WorkingDirectory": abs_app_dir,
        "RunAtLoad": True,
        "KeepAlive": True,
        "StandardOutPath": os.path.join(log_dir, "commandcentre.log"),
        "StandardErrorPath": os.path.join(log_dir, "commandcentre_err.log"),
    }

    if _plist_needs_data_dir_env(active_env, data_dir):
        plist_dict["EnvironmentVariables"] = {
            database.DATA_DIR_ENV_VAR: abs_data_dir,
        }

    xml_bytes = plistlib.dumps(plist_dict, fmt=plistlib.FMT_XML, sort_keys=False)
    plistlib.loads(xml_bytes)
    return xml_bytes


def write_macos_plist(
    output_path: str,
    *,
    app_dir: Optional[str] = None,
    data_dir: Optional[str] = None,
    label: Optional[str] = None,
    python_bin: Optional[str] = None,
    env: Optional[Mapping[str, str]] = None,
) -> str:
    """Atomically writes a validated LaunchAgent plist file and ensures DATA_DIR/logs exists."""
    active_env = os.environ if env is None else env
    abs_data_dir = os.path.abspath(
        data_dir if data_dir is not None else database.resolve_data_dir(env=active_env)
    )
    os.makedirs(os.path.join(abs_data_dir, "logs"), mode=0o700, exist_ok=True)

    abs_output = os.path.abspath(output_path)
    parent_dir = os.path.dirname(abs_output)
    os.makedirs(parent_dir, exist_ok=True)

    xml_bytes = generate_macos_plist_bytes(
        app_dir=app_dir,
        data_dir=abs_data_dir,
        label=label,
        python_bin=python_bin,
        env=active_env,
    )
    staging = f"{abs_output}.tmp.{os.getpid()}.{uuid.uuid4().hex[:8]}"
    try:
        with open(staging, "wb") as f:
            f.write(xml_bytes)
            f.flush()
            os.fsync(f.fileno())
        os.replace(staging, abs_output)
        return abs_output
    except Exception:
        if os.path.exists(staging):
            try:
                os.remove(staging)
            except OSError:
                pass
        raise


def _posix_pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def _normalize_windows_creation_date(raw_val: Any) -> Optional[str]:
    """Parses a Windows ISO-8601 CreationDate string into normalised UTC ISO-8601 format."""
    if not isinstance(raw_val, str):
        return None
    cleaned = raw_val.strip()
    if not cleaned:
        return None
    try:
        iso_text = cleaned[:-1] + "+00:00" if cleaned.endswith("Z") else cleaned
        dt = datetime.fromisoformat(iso_text)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        else:
            dt = dt.astimezone(timezone.utc)
        return dt.isoformat()
    except ValueError:
        return None


def _parse_windows_cim_process_output(pid: int, returncode: int, stdout: str) -> ProcessInfo:
    """
    Parses PowerShell Win32_Process inspection output safely.
    Inspection errors or unparseable output return alive=True with missing metadata
    (alive-but-unverified) so callers never assume an unverified process has terminated.
    """
    if returncode != 0:
        return ProcessInfo(pid=pid, alive=True, start_time=None, command=None)

    out = stdout.strip()
    if out == "NOT_FOUND":
        return ProcessInfo(pid=pid, alive=False, start_time=None, command=None)
    if not out:
        return ProcessInfo(pid=pid, alive=True, start_time=None, command=None)

    try:
        data = json.loads(out)
    except (ValueError, TypeError):
        return ProcessInfo(pid=pid, alive=True, start_time=None, command=None)

    if isinstance(data, list):
        data = data[0] if data else None
    if not isinstance(data, dict):
        return ProcessInfo(pid=pid, alive=True, start_time=None, command=None)

    start_time = _normalize_windows_creation_date(
        data.get("CreationDateUtc") if data.get("CreationDateUtc") is not None else data.get("CreationDate")
    )
    raw_cmd = data.get("CommandLine")
    command = raw_cmd.strip() if isinstance(raw_cmd, str) and raw_cmd.strip() else None
    return ProcessInfo(pid=pid, alive=True, start_time=start_time, command=command)


def inspect_process(pid: int) -> ProcessInfo:
    """Inspects OS process existence, start timestamp, and full command line without side effects."""
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
        return ProcessInfo(pid=pid if (isinstance(pid, int) and not isinstance(pid, bool)) else -1, alive=False)

    if os.name == "nt":
        ps_cmd = (
            f"$p = Get-CimInstance Win32_Process -Filter 'ProcessId = {pid}'; "
            "if ($null -eq $p) { Write-Output 'NOT_FOUND' } else { "
            "$utc = if ($p.CreationDate) { $p.CreationDate.ToUniversalTime().ToString('o') } else { $null }; "
            "[PSCustomObject]@{ CreationDateUtc = $utc; CommandLine = $p.CommandLine } | ConvertTo-Json -Compress }"
        )
        try:
            proc = subprocess.run(
                ["powershell", "-NoProfile", "-Command", ps_cmd],
                capture_output=True,
                text=True,
                timeout=5,
            )
            return _parse_windows_cim_process_output(pid, proc.returncode, proc.stdout)
        except (OSError, subprocess.SubprocessError):
            return ProcessInfo(pid=pid, alive=True, start_time=None, command=None)

    if not _posix_pid_alive(pid):
        return ProcessInfo(pid=pid, alive=False)

    try:
        stat_proc = subprocess.run(
            ["ps", "-p", str(pid), "-o", "stat="],
            capture_output=True,
            text=True,
            timeout=5,
        )
        stat_text = stat_proc.stdout.strip()
        if stat_proc.returncode != 0 or not stat_text or stat_text.startswith("Z"):
            return ProcessInfo(pid=pid, alive=False)

        lstart_proc = subprocess.run(
            ["ps", "-p", str(pid), "-o", "lstart="],
            capture_output=True,
            text=True,
            timeout=5,
        )
        cmd_proc = subprocess.run(
            ["ps", "-ww", "-p", str(pid), "-o", "command="],
            capture_output=True,
            text=True,
            timeout=5,
        )
        if cmd_proc.returncode != 0:
            return ProcessInfo(pid=pid, alive=False)

        start_time = lstart_proc.stdout.strip() if lstart_proc.returncode == 0 else None
        command = cmd_proc.stdout.strip() or None
        if command is None or "<defunct>" in command:
            return ProcessInfo(pid=pid, alive=False)
        argv = _get_posix_process_args(pid)
        return ProcessInfo(
            pid=pid,
            alive=True,
            start_time=start_time or None,
            command=command,
            args=argv,
        )
    except (OSError, subprocess.SubprocessError):
        return ProcessInfo(pid=pid, alive=True, start_time=None, command=None)


def _get_posix_process_args(pid: int) -> Optional[Tuple[str, ...]]:
    """
    Retrieves exact NULL-separated kernel argv[] on Linux (/proc/<pid>/cmdline) and macOS
    (sysctl KERN_PROCARGS2) so paths containing spaces, apostrophes, and Unicode stay intact.
    """
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0 or os.name != "posix":
        return None

    proc_cmdline = f"/proc/{pid}/cmdline"
    if os.path.exists(proc_cmdline):
        try:
            raw = open(proc_cmdline, "rb").read()
            if raw:
                parts = [p.decode("utf-8", errors="replace") for p in raw.split(b"\x00") if p]
                return tuple(parts) if parts else None
        except OSError:
            pass

    if sys.platform != "darwin":
        return None

    try:
        libc_path = ctypes.util.find_library("c")
        if not libc_path:
            return None
        libc = ctypes.CDLL(libc_path)
        ctl_kern = 1
        kern_argmax = 8
        kern_procargs2 = 49

        argmax = ctypes.c_int()
        sz = ctypes.c_size_t(ctypes.sizeof(argmax))
        mib_max = (ctypes.c_int * 2)(ctl_kern, kern_argmax)
        if libc.sysctl(mib_max, 2, ctypes.byref(argmax), ctypes.byref(sz), None, 0) != 0:
            return None
        if argmax.value <= 0 or argmax.value > 16 * 1024 * 1024:
            return None

        buf_len = ctypes.c_size_t(argmax.value)
        buf = ctypes.create_string_buffer(argmax.value)
        mib = (ctypes.c_int * 3)(ctl_kern, kern_procargs2, pid)
        if libc.sysctl(mib, 3, buf, ctypes.byref(buf_len), None, 0) != 0:
            return None
        data = buf.raw[: buf_len.value]
        if len(data) < ctypes.sizeof(ctypes.c_int):
            return None

        argc = ctypes.c_int.from_buffer_copy(data[:4]).value
        if argc <= 0:
            return None
        pos = 4
        end_exec = data.find(b"\x00", pos)
        if end_exec == -1:
            return None
        pos = end_exec
        while pos < len(data) and data[pos] == 0:
            pos += 1

        args: List[str] = []
        while pos < len(data) and len(args) < argc:
            end_arg = data.find(b"\x00", pos)
            if end_arg == -1:
                break
            args.append(data[pos:end_arg].decode("utf-8", errors="replace"))
            pos = end_arg + 1
        return tuple(args) if args else None
    except (OSError, ValueError, TypeError, AttributeError):
        return None


def _path_candidates(path_str: str) -> Tuple[str, str]:
    abs_p = os.path.normcase(os.path.abspath(path_str))
    real_p = os.path.normcase(os.path.realpath(path_str))
    return abs_p, real_p


def _paths_match(candidate_path: str, expected_dir: str) -> bool:
    cand_abs, cand_real = _path_candidates(candidate_path)
    exp_abs, exp_real = _path_candidates(expected_dir)
    return cand_abs == exp_abs or cand_real == exp_real


def _extract_command_tokens(command: str) -> List[str]:
    try:
        return shlex.split(command, posix=(os.name != "nt"))
    except ValueError:
        return command.split()


def _is_uvicorn_invocation(tokens: List[str]) -> bool:
    """Checks that command tokens genuinely invoke uvicorn targeting app:app."""
    clean_tokens = [t.strip("\"'") for t in tokens if t.strip("\"'")]
    if "app:app" not in clean_tokens:
        return False

    for idx, tok in enumerate(clean_tokens):
        if tok == "-m" and idx + 1 < len(clean_tokens) and clean_tokens[idx + 1] == "uvicorn":
            return True

    if clean_tokens:
        exe_name = os.path.basename(clean_tokens[0].replace("\\", "/")).lower()
        if exe_name in ("uvicorn", "uvicorn.exe"):
            return True

    has_test_tag = any(
        t == "--cc-instance-app-dir" or t.startswith("--cc-instance-app-dir=")
        for t in clean_tokens
    )
    if has_test_tag and "uvicorn" in clean_tokens:
        return True

    return False


def _get_process_cwd(pid: int) -> Optional[str]:
    """Safely inspects a POSIX process's working directory via /proc/<pid>/cwd or lsof."""
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0 or os.name != "posix":
        return None

    proc_cwd = f"/proc/{pid}/cwd"
    if os.path.exists(proc_cwd):
        try:
            target = os.readlink(proc_cwd)
            if target.startswith("/") and not target.endswith(" (deleted)"):
                return target
        except OSError:
            pass

    lsof_bin = shutil.which("lsof") or ("/usr/sbin/lsof" if os.path.exists("/usr/sbin/lsof") else None)
    if not lsof_bin:
        return None

    try:
        proc = subprocess.run(
            [lsof_bin, "-a", "-p", str(pid), "-d", "cwd", "-Fn"],
            capture_output=True,
            text=True,
            timeout=5,
        )
        if proc.returncode != 0 or not proc.stdout:
            return None

        saw_pid = False
        in_cwd = False
        cwd_paths: List[str] = []
        expected_pid_value = str(pid)

        for raw_line in proc.stdout.splitlines():
            if not raw_line:
                continue
            tag, value = raw_line[0], raw_line[1:]
            if tag == "p":
                saw_pid = value.strip() == expected_pid_value
                in_cwd = False
            elif tag == "f" and saw_pid:
                in_cwd = value.strip() == "cwd"
            elif tag == "n" and saw_pid and in_cwd:
                cwd_paths.append(value)

        if len(cwd_paths) == 1 and cwd_paths[0].startswith("/"):
            return cwd_paths[0]
    except (OSError, subprocess.SubprocessError, ValueError):
        pass

    return None


def _classify_app_command(
    command: Optional[str],
    app_dir: str,
    *,
    args: Optional[Tuple[str, ...]] = None,
) -> str:
    """
    Classifies a process command line relative to `app_dir`:
    - 'matched': authentic uvicorn app:app command explicitly anchored to app_dir.
    - 'rejected': non-matching command or anchored to a different app directory / .venv.
    - 'needs_cwd': valid uvicorn app:app invocation with no explicit path in argv (e.g. pre-C1.2 launchd).
    """
    if args is not None:
        tokens = list(args)
    elif command and command.strip():
        tokens = _extract_command_tokens(command)
    else:
        return "rejected"

    if not _is_uvicorn_invocation(tokens):
        return "rejected"

    clean_tokens = [t.strip("\"'") for t in tokens]

    # 1. Explicit directory flags (--cc-instance-app-dir or uvicorn's --app-dir)
    explicit_dirs: List[str] = []
    for idx, tok in enumerate(clean_tokens):
        for flag in ("--cc-instance-app-dir", "--app-dir"):
            if tok.startswith(flag + "="):
                explicit_dirs.append(tok.split("=", 1)[1])
            elif tok == flag and idx + 1 < len(clean_tokens):
                explicit_dirs.append(clean_tokens[idx + 1])

    if explicit_dirs:
        return "matched" if all(_paths_match(d, app_dir) for d in explicit_dirs) else "rejected"

    # 2. .venv interpreter path matching (when not stripped by macOS Python.framework re-exec)
    expected_abs, expected_real = _path_candidates(app_dir)
    haystack = " ".join(clean_tokens) if args is not None else (command or "")
    norm_cmd = os.path.normcase(haystack)
    for prefix in (
        posixpath.join(expected_abs, ".venv") + "/",
        posixpath.join(expected_real, ".venv") + "/",
        ntpath.join(expected_abs, ".venv") + "\\",
        ntpath.join(expected_real, ".venv") + "\\",
    ):
        if norm_cmd.find(prefix) != -1:
            return "matched"

    for tok in clean_tokens:
        norm_tok = os.path.normcase(tok)
        if "/.venv/" in norm_tok or "\\.venv\\" in norm_tok:
            return "rejected"

    return "needs_cwd"


def is_expected_app_command(
    command: Optional[str],
    app_dir: str,
    *,
    pid: Optional[int] = None,
    args: Optional[Tuple[str, ...]] = None,
) -> bool:
    """
    Verifies a process command line genuinely launches uvicorn app:app for this app_dir installation.
    Falls back to POSIX CWD inspection only when uvicorn app:app matches and no conflicting path exists.
    """
    classification = _classify_app_command(command, app_dir, args=args)
    if classification == "matched":
        return True
    if classification == "rejected":
        return False
    if classification == "needs_cwd" and pid is not None:
        cwd = _get_process_cwd(pid)
        return bool(cwd and _paths_match(cwd, app_dir))
    return False


def _pid_record_path(data_dir: str) -> str:
    return os.path.join(os.path.abspath(data_dir), PID_FILENAME)


def read_pid_record(data_dir: str) -> Optional[Dict[str, Any]]:
    """
    Reads server.pid JSON metadata only if all required identity fields are present and validly typed.
    Malformed, incomplete, boolean-PID, or mismatched-data_dir records return None.
    """
    pid_path = _pid_record_path(data_dir)
    if not os.path.exists(pid_path):
        return None
    try:
        with open(pid_path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError, TypeError):
        return None

    if not isinstance(data, dict):
        return None

    pid = data.get("pid")
    start_time = data.get("start_time")
    app_dir = data.get("app_dir")
    rec_data_dir = data.get("data_dir")
    port = data.get("port")
    command = data.get("command")

    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
        return None
    if not isinstance(start_time, str) or not start_time.strip():
        return None
    if not isinstance(app_dir, str) or not app_dir.strip():
        return None
    if not isinstance(rec_data_dir, str) or not rec_data_dir.strip():
        return None
    if not _paths_match(rec_data_dir, data_dir):
        return None
    if not isinstance(port, int) or isinstance(port, bool) or not (1 <= port <= 65535):
        return None
    if (
        not isinstance(command, list)
        or not command
        or not all(isinstance(part, str) and bool(part.strip()) for part in command)
    ):
        return None

    return data


def write_pid_record(
    data_dir: str,
    *,
    pid: int,
    start_time: Optional[str],
    command: List[str],
    app_dir: str,
    port: int = DEFAULT_PORT,
) -> str:
    """Atomically writes verifiable server process identity metadata under DATA_DIR/server.pid."""
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
        raise ValueError(f"PID record requires a positive integer PID, got {pid!r}")
    if not isinstance(start_time, str) or not start_time.strip():
        raise ValueError("PID record requires a non-empty start_time.")
    if not isinstance(app_dir, str) or not app_dir.strip():
        raise ValueError("PID record requires a non-empty app_dir.")
    if not isinstance(port, int) or isinstance(port, bool) or not (1 <= port <= 65535):
        raise ValueError(f"PID record requires a valid TCP port, got {port!r}")
    if not command or not all(isinstance(part, str) and bool(part.strip()) for part in command):
        raise ValueError("PID record requires a non-empty command list.")

    abs_data_dir = os.path.abspath(data_dir)
    os.makedirs(abs_data_dir, mode=0o700, exist_ok=True)
    pid_path = _pid_record_path(abs_data_dir)
    payload = {
        "pid": pid,
        "start_time": start_time.strip(),
        "app_dir": os.path.abspath(app_dir),
        "data_dir": abs_data_dir,
        "port": port,
        "command": list(command),
        "recorded_at": time.time(),
    }
    staging = f"{pid_path}.tmp.{os.getpid()}.{uuid.uuid4().hex[:8]}"
    try:
        with open(staging, "w", encoding="utf-8") as f:
            json.dump(payload, f, indent=2)
            f.write("\n")
            f.flush()
            os.fsync(f.fileno())
        os.replace(staging, pid_path)
        return pid_path
    except Exception:
        if os.path.exists(staging):
            try:
                os.remove(staging)
            except OSError:
                pass
        raise


def remove_pid_record(data_dir: str) -> None:
    """Safely removes DATA_DIR/server.pid if present."""
    pid_path = _pid_record_path(data_dir)
    if os.path.exists(pid_path):
        try:
            os.remove(pid_path)
        except OSError:
            pass


def verify_process_identity(
    pid: int,
    app_dir: str,
    *,
    expected_start_time: Optional[str] = None,
    expected_record_app_dir: Optional[str] = None,
    require_start_time: bool = False,
) -> IdentityVerification:
    """
    Verifies PID liveness, start time (detecting PID reuse or missing timestamps),
    app_dir, and command line / working directory.
    """
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
        return IdentityVerification(False, "invalid_pid", ProcessInfo(pid=-1, alive=False))

    info = inspect_process(pid)
    if not info.alive:
        return IdentityVerification(False, "not_running", info)

    if expected_record_app_dir is not None:
        if not isinstance(expected_record_app_dir, str) or not expected_record_app_dir.strip():
            return IdentityVerification(False, "app_dir_mismatch", info)
        if not _paths_match(expected_record_app_dir, app_dir):
            return IdentityVerification(False, "app_dir_mismatch", info)

    if require_start_time and (not isinstance(expected_start_time, str) or not expected_start_time.strip()):
        return IdentityVerification(False, "missing_start_time", info)

    if not info.start_time or not info.start_time.strip():
        return IdentityVerification(False, "missing_start_time", info)

    if expected_start_time is not None:
        if not isinstance(expected_start_time, str) or not expected_start_time.strip():
            return IdentityVerification(False, "missing_start_time", info)
        if info.start_time.strip() != expected_start_time.strip():
            return IdentityVerification(False, "pid_reused", info)

    if not is_expected_app_command(info.command, app_dir, pid=pid, args=info.args):
        return IdentityVerification(False, "command_mismatch", info)

    return IdentityVerification(True, "verified", info)


def _parse_windows_netstat_listeners(output: str, port: int) -> List[int]:
    """
    Locale-independently parses `netstat -ano -p TCP` output for processes listening on `port`.
    Relies on TCP protocol, exact local port match, and wildcard foreign endpoint (:0 or :*).
    """
    seen = set()
    pids: List[int] = []
    for raw_line in output.splitlines():
        parts = raw_line.split()
        if len(parts) < 5 or parts[0].upper() != "TCP":
            continue
        local_host, l_sep, local_port = parts[1].rpartition(":")
        foreign_host, f_sep, foreign_port = parts[2].rpartition(":")
        if l_sep != ":" or f_sep != ":":
            continue
        if not local_port.isdigit() or int(local_port) != port:
            continue
        if not local_host:
            continue
        # Listening sockets always report a zero/unspecified foreign address & port across all Windows locales.
        if foreign_port not in ("0", "*") or foreign_host not in ("0.0.0.0", "[::]", "*"):
            continue
        pid_tok = parts[-1]
        if pid_tok.isdigit():
            pid = int(pid_tok)
            if pid > 0 and pid not in seen:
                seen.add(pid)
                pids.append(pid)
    return pids


def get_port_listener_pids(port: int = DEFAULT_PORT) -> List[int]:
    """Returns PIDs listening on TCP `port` where platform process-listing tools permit."""
    if not isinstance(port, int) or isinstance(port, bool) or port <= 0 or port > 65535:
        raise ValueError(f"Invalid TCP port: {port}")

    if os.name == "nt":
        try:
            proc = subprocess.run(
                ["netstat", "-ano", "-p", "TCP"],
                capture_output=True,
                text=True,
                timeout=5,
            )
            if proc.returncode == 0:
                return _parse_windows_netstat_listeners(proc.stdout, port)
        except (OSError, subprocess.SubprocessError):
            pass
        return []

    seen = set()
    pids: List[int] = []
    lsof_bin = shutil.which("lsof") or ("/usr/sbin/lsof" if os.path.exists("/usr/sbin/lsof") else None)
    if not lsof_bin:
        return pids

    try:
        proc = subprocess.run(
            [lsof_bin, "-nP", f"-iTCP:{port}", "-sTCP:LISTEN", "-t"],
            capture_output=True,
            text=True,
            timeout=5,
        )
        if proc.returncode in (0, 1):
            for line in proc.stdout.splitlines():
                cleaned = line.strip()
                if cleaned.isdigit():
                    pid = int(cleaned)
                    if pid > 0 and pid not in seen:
                        seen.add(pid)
                        pids.append(pid)
    except (OSError, subprocess.SubprocessError):
        pass
    return pids


def is_tcp_port_in_use(host: str = DEFAULT_HOST, port: int = DEFAULT_PORT) -> bool:
    """Checks whether a TCP port is currently accepting connections on the local host."""
    try:
        with socket.create_connection((host, port), timeout=0.3):
            return True
    except OSError:
        return bool(get_port_listener_pids(port))


def check_port_status(
    port: int = DEFAULT_PORT,
    *,
    host: str = DEFAULT_HOST,
    app_dir: Optional[str] = None,
    data_dir: Optional[str] = None,
) -> PortStatus:
    """Inspects TCP `port` and classifies it as 'free', 'self', or 'conflict'."""
    paths = _sync_database_paths(data_dir=data_dir, app_dir=app_dir)
    abs_app_dir = paths["BASE_DIR"]
    abs_data_dir = paths["DATA_DIR"]

    listener_pids = get_port_listener_pids(port)
    in_use = bool(listener_pids) or is_tcp_port_in_use(host=host, port=port)
    if not in_use:
        return PortStatus(
            port=port,
            occupied=False,
            owner="free",
            pids=[],
            message=f"Port {port} is available.",
            conflicting_commands=[],
        )

    if not listener_pids:
        return PortStatus(
            port=port,
            occupied=True,
            owner="conflict",
            pids=[],
            message=(
                f"Port {port} is occupied, but the owning process could not be identified safely."
            ),
            conflicting_commands=[],
        )

    pid_rec = read_pid_record(abs_data_dir)
    verified_all = True
    conflicts: List[str] = []

    for pid in listener_pids:
        exp_start = None
        exp_app = None
        require_ts = False
        if pid_rec and pid_rec.get("pid") == pid:
            exp_start = pid_rec.get("start_time")
            exp_app = pid_rec.get("app_dir")
            require_ts = True
        ver = verify_process_identity(
            pid,
            abs_app_dir,
            expected_start_time=exp_start,
            expected_record_app_dir=exp_app,
            require_start_time=require_ts,
        )
        if not ver.verified:
            verified_all = False
            desc = (ver.process.command if ver.process and ver.process.command else f"PID {pid}")
            conflicts.append(f"PID {pid} ({desc})")

    if verified_all:
        return PortStatus(
            port=port,
            occupied=True,
            owner="self",
            pids=listener_pids,
            message=f"Port {port} is running this Command Centre installation (PID {listener_pids}).",
            conflicting_commands=[],
        )

    return PortStatus(
        port=port,
        occupied=True,
        owner="conflict",
        pids=listener_pids,
        message=f"Port {port} is occupied by an unrelated process: {'; '.join(conflicts)}",
        conflicting_commands=conflicts,
    )


def get_server_status(
    port: int = DEFAULT_PORT,
    *,
    app_dir: Optional[str] = None,
    data_dir: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Reports authoritative server status, reconciling stale PID records when a replacement
    process has been independently verified as belonging to this installation (e.g. launchd restart).
    Never adopts an unverified listener or removes PID metadata based on an unverified port owner.
    """
    paths = _sync_database_paths(data_dir=data_dir, app_dir=app_dir)
    abs_app_dir = paths["BASE_DIR"]
    abs_data_dir = paths["DATA_DIR"]

    pid_rec = read_pid_record(abs_data_dir)
    rec_ver: Optional[IdentityVerification] = None
    if pid_rec is not None:
        rec_ver = verify_process_identity(
            pid_rec["pid"],
            abs_app_dir,
            expected_start_time=pid_rec.get("start_time"),
            expected_record_app_dir=pid_rec.get("app_dir"),
            require_start_time=True,
        )

    port_status = check_port_status(port=port, app_dir=abs_app_dir, data_dir=abs_data_dir)

    if port_status.owner == "self":
        active_pid = port_status.pids[0]
        if pid_rec is not None and rec_ver is not None and rec_ver.verified and pid_rec["pid"] == active_pid:
            return {
                "running": True,
                "active_pid": active_pid,
                "stale_pid": None,
                "pid_record_status": "valid",
                "pid_record": pid_rec,
                "port_status": asdict(port_status),
            }

        stale_pid = pid_rec["pid"] if pid_rec is not None else None
        active_ver = verify_process_identity(active_pid, abs_app_dir)
        if not active_ver.verified or not active_ver.process or not active_ver.process.start_time:
            return {
                "running": False,
                "active_pid": None,
                "stale_pid": stale_pid,
                "pid_record_status": "unverified_listener",
                "pid_record": pid_rec,
                "port_status": asdict(port_status),
            }

        write_pid_record(
            abs_data_dir,
            pid=active_pid,
            start_time=active_ver.process.start_time,
            command=_extract_command_tokens(active_ver.process.command or ""),
            app_dir=abs_app_dir,
            port=port,
        )
        updated_rec = read_pid_record(abs_data_dir)
        return {
            "running": True,
            "active_pid": active_pid,
            "stale_pid": stale_pid,
            "pid_record_status": "replaced_stale" if stale_pid is not None else "adopted_verified_listener",
            "pid_record": updated_rec,
            "port_status": asdict(port_status),
        }

    if port_status.owner == "free":
        if pid_rec is not None and rec_ver is not None:
            if rec_ver.verified:
                return {
                    "running": True,
                    "active_pid": pid_rec["pid"],
                    "stale_pid": None,
                    "pid_record_status": "valid_starting",
                    "pid_record": pid_rec,
                    "port_status": asdict(port_status),
                }
            stale_pid = pid_rec["pid"]
            if rec_ver.reason in ("not_running", "pid_reused"):
                remove_pid_record(abs_data_dir)
                return {
                    "running": False,
                    "active_pid": None,
                    "stale_pid": stale_pid,
                    "pid_record_status": "cleared_stale",
                    "pid_record": None,
                    "port_status": asdict(port_status),
                }
            return {
                "running": False,
                "active_pid": None,
                "stale_pid": stale_pid,
                "pid_record_status": f"unverified_{rec_ver.reason}",
                "pid_record": pid_rec,
                "port_status": asdict(port_status),
            }

        return {
            "running": False,
            "active_pid": None,
            "stale_pid": None,
            "pid_record_status": "none",
            "pid_record": None,
            "port_status": asdict(port_status),
        }

    # port_status.owner == "conflict": never adopt unverified/conflicting listeners.
    stale_pid = pid_rec["pid"] if (pid_rec is not None and rec_ver is not None and not rec_ver.verified) else None
    return {
        "running": False,
        "active_pid": None,
        "stale_pid": stale_pid,
        "pid_record_status": "stale_with_conflict" if stale_pid is not None else "conflict",
        "pid_record": pid_rec,
        "port_status": asdict(port_status),
    }


def _send_graceful_terminate(pid: int) -> bool:
    """
    Requests graceful process shutdown. Returns True if signal/command was accepted,
    or False when Windows taskkill immediately fails (e.g. headless pythonw.exe without a window).
    """
    if os.name == "nt":
        try:
            proc = subprocess.run(
                ["taskkill", "/PID", str(pid)],
                capture_output=True,
                text=True,
                timeout=5,
            )
            return proc.returncode == 0
        except (OSError, subprocess.SubprocessError):
            return False
    os.kill(pid, signal.SIGTERM)
    return True


def _send_force_terminate(pid: int) -> None:
    if os.name == "nt":
        proc = subprocess.run(
            ["taskkill", "/F", "/PID", str(pid)],
            capture_output=True,
            text=True,
            timeout=5,
        )
        if proc.returncode != 0:
            err_msg = (proc.stderr or proc.stdout or "").strip()
            raise RuntimeError(f"taskkill /F /PID {pid} failed (code {proc.returncode}): {err_msg}")
    else:
        os.kill(pid, signal.SIGKILL)


def stop_server(
    *,
    app_dir: Optional[str] = None,
    data_dir: Optional[str] = None,
    port: int = DEFAULT_PORT,
    grace_timeout: float = DEFAULT_GRACE_TIMEOUT,
    force_timeout: float = DEFAULT_FORCE_TIMEOUT,
) -> StopResult:
    """
    Safely stops only a verified Command Centre server process belonging to this installation.
    Detects stale or reused PIDs, refuses to terminate unrelated processes, sends graceful
    termination first, and strictly re-verifies identity before forced termination.
    """
    paths = _sync_database_paths(data_dir=data_dir, app_dir=app_dir)
    abs_app_dir = paths["BASE_DIR"]
    abs_data_dir = paths["DATA_DIR"]

    target_pid: Optional[int] = None
    target_start_time: Optional[str] = None
    pid_rec = read_pid_record(abs_data_dir)

    if pid_rec is not None:
        rec_pid = pid_rec["pid"]
        rec_start = pid_rec.get("start_time")
        rec_app = pid_rec.get("app_dir")
        ver = verify_process_identity(
            rec_pid,
            abs_app_dir,
            expected_start_time=rec_start,
            expected_record_app_dir=rec_app,
            require_start_time=True,
        )
        if ver.verified:
            target_pid = rec_pid
            target_start_time = ver.process.start_time if ver.process else rec_start
        elif ver.reason == "not_running":
            remove_pid_record(abs_data_dir)
        elif ver.reason == "pid_reused":
            remove_pid_record(abs_data_dir)
            port_status = check_port_status(port=port, app_dir=abs_app_dir, data_dir=abs_data_dir)
            if port_status.owner == "free":
                return StopResult(
                    status="refused_unverified",
                    pid=rec_pid,
                    message=(
                        f"Detected PID reuse for stale PID {rec_pid}; cleared server.pid without "
                        "signalling the new unrelated process."
                    ),
                )
        else:
            return StopResult(
                status="refused_unverified",
                pid=rec_pid,
                message=(
                    f"Refusing to terminate PID {rec_pid} from server.pid: identity check failed "
                    f"({ver.reason})."
                ),
            )

    if target_pid is None:
        port_status = check_port_status(port=port, app_dir=abs_app_dir, data_dir=abs_data_dir)
        if port_status.owner == "free":
            return StopResult(
                status="already_stopped",
                pid=None,
                message="Command Centre server is not running.",
            )
        if port_status.owner == "conflict":
            return StopResult(
                status="refused_unverified",
                pid=port_status.pids[0] if port_status.pids else None,
                message=port_status.message,
            )
        candidate_pid = port_status.pids[0]
        ver = verify_process_identity(candidate_pid, abs_app_dir)
        if not ver.verified or not ver.process or not ver.process.start_time:
            return StopResult(
                status="refused_unverified",
                pid=candidate_pid,
                message=f"Refusing to terminate PID {candidate_pid}: {ver.reason}.",
            )
        target_pid = candidate_pid
        target_start_time = ver.process.start_time

    # Re-verify immediately before graceful termination
    pre_sig = verify_process_identity(
        target_pid,
        abs_app_dir,
        expected_start_time=target_start_time,
        require_start_time=True,
    )
    if not pre_sig.verified:
        if pre_sig.reason in ("not_running", "pid_reused"):
            remove_pid_record(abs_data_dir)
        return StopResult(
            status="refused_unverified",
            pid=target_pid,
            message=f"Refusing to terminate PID {target_pid}: {pre_sig.reason}.",
        )

    try:
        graceful_dispatched = _send_graceful_terminate(target_pid)
    except ProcessLookupError:
        remove_pid_record(abs_data_dir)
        return StopResult(
            status="already_stopped",
            pid=target_pid,
            message=f"Process PID {target_pid} had already exited.",
        )

    if graceful_dispatched:
        deadline = time.monotonic() + grace_timeout
        while time.monotonic() < deadline:
            if not inspect_process(target_pid).alive:
                remove_pid_record(abs_data_dir)
                return StopResult(
                    status="stopped_gracefully",
                    pid=target_pid,
                    message=f"Command Centre (PID {target_pid}) stopped gracefully.",
                )
            time.sleep(0.05)

    # Strict re-verification before forced termination
    recheck = verify_process_identity(
        target_pid,
        abs_app_dir,
        expected_start_time=target_start_time,
        require_start_time=True,
    )
    if not recheck.process or not recheck.process.alive:
        remove_pid_record(abs_data_dir)
        return StopResult(
            status="stopped_gracefully",
            pid=target_pid,
            message=f"Command Centre (PID {target_pid}) exited during verification.",
        )
    if not recheck.verified:
        return StopResult(
            status="refused_unverified",
            pid=target_pid,
            message=f"Refusing forced termination of PID {target_pid}: identity changed ({recheck.reason}).",
        )

    _send_force_terminate(target_pid)
    force_deadline = time.monotonic() + force_timeout
    while time.monotonic() < force_deadline:
        if not inspect_process(target_pid).alive:
            break
        time.sleep(0.05)

    remove_pid_record(abs_data_dir)
    if inspect_process(target_pid).alive:
        raise RuntimeError(f"Failed to terminate verified process PID {target_pid}.")
    return StopResult(
        status="stopped_forcefully",
        pid=target_pid,
        message=f"Command Centre (PID {target_pid}) required forced termination after graceful timeout.",
    )


def _get_launch_thread_lock(abs_data_dir: str) -> threading.Lock:
    key = os.path.normcase(os.path.realpath(abs_data_dir))
    with _LAUNCH_LOCKS_GUARD:
        lock = _LAUNCH_THREAD_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _LAUNCH_THREAD_LOCKS[key] = lock
        return lock


@contextlib.contextmanager
def launch_lock(data_dir: str, timeout: float = DEFAULT_LOCK_TIMEOUT):
    """Cross-process advisory lock coordinating background server launches for a DATA_DIR."""
    abs_data_dir = os.path.abspath(data_dir)
    os.makedirs(abs_data_dir, mode=0o700, exist_ok=True)
    thread_lock = _get_launch_thread_lock(abs_data_dir)
    lock_path = os.path.join(abs_data_dir, LAUNCH_LOCK_FILENAME)
    deadline = time.monotonic() + timeout

    if not thread_lock.acquire(timeout=timeout):
        raise TimeoutError(f"Timed out acquiring in-process launch lock for {abs_data_dir}")

    fd: Optional[int] = None
    try:
        fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
        while not database._try_acquire_os_lock(fd):
            if time.monotonic() >= deadline:
                raise TimeoutError(f"Timed out acquiring OS launch lock: {lock_path}")
            time.sleep(0.02)
        yield
    finally:
        if fd is not None:
            database._release_os_lock(fd)
            try:
                os.close(fd)
            except OSError:
                pass
        thread_lock.release()


def build_background_spawn_spec(
    *,
    app_dir: Optional[str] = None,
    data_dir: Optional[str] = None,
    env: Optional[Mapping[str, str]] = None,
    platform: Optional[str] = None,
    os_name: Optional[str] = None,
    port: int = DEFAULT_PORT,
    custom_command: Optional[List[str]] = None,
) -> Dict[str, Any]:
    """Builds OS-appropriate command, working directory, logs, flags, and environment for spawning."""
    active_env = os.environ if env is None else env
    active_platform = sys.platform if platform is None else platform
    active_os_name = os.name if os_name is None else os_name
    is_windows = active_os_name == "nt" or active_platform == "win32"

    paths = resolve_all_paths(
        data_dir=data_dir,
        app_dir=app_dir,
        env=active_env,
        platform=active_platform,
        os_name=active_os_name,
    )
    path_mod = ntpath if is_windows else posixpath
    resolved_app_dir = paths["BASE_DIR"]
    resolved_data_dir = paths["DATA_DIR"]
    log_dir = paths["LOG_DIR"]

    if custom_command is not None:
        command = list(custom_command)
    elif is_windows:
        pythonw = ntpath.join(resolved_app_dir, ".venv", "Scripts", "pythonw.exe")
        command = [
            pythonw,
            "-m",
            "uvicorn",
            "app:app",
            "--app-dir",
            resolved_app_dir,
            "--host",
            DEFAULT_HOST,
            "--port",
            str(port),
        ]
    else:
        python_bin = posixpath.join(resolved_app_dir, ".venv", "bin", "python")
        command = [
            python_bin,
            "-m",
            "uvicorn",
            "app:app",
            "--app-dir",
            resolved_app_dir,
            "--host",
            DEFAULT_HOST,
            "--port",
            str(port),
        ]

    spawn_env = dict(active_env)
    spawn_env["PYTHONUNBUFFERED"] = "1"
    if data_dir is not None or active_env.get(database.DATA_DIR_ENV_VAR, "").strip():
        spawn_env[database.DATA_DIR_ENV_VAR] = resolved_data_dir

    creationflags = (
        (WINDOWS_CREATE_NO_WINDOW | WINDOWS_DETACHED_PROCESS | WINDOWS_CREATE_NEW_PROCESS_GROUP)
        if is_windows
        else 0
    )

    return {
        "command": command,
        "cwd": resolved_app_dir,
        "env": spawn_env,
        "stdout_log": path_mod.join(log_dir, "commandcentre.log"),
        "stderr_log": path_mod.join(log_dir, "commandcentre_err.log"),
        "creationflags": creationflags,
        "start_new_session": (not is_windows),
        "data_dir": resolved_data_dir,
    }


def start_background_server(
    *,
    app_dir: Optional[str] = None,
    data_dir: Optional[str] = None,
    port: int = DEFAULT_PORT,
    custom_command: Optional[List[str]] = None,
) -> StartResult:
    """
    Starts the application in the background with duplicate-launch prevention and verifiable PID tracking.
    """
    paths = _sync_database_paths(data_dir=data_dir, app_dir=app_dir)
    abs_app_dir = paths["BASE_DIR"]
    abs_data_dir = paths["DATA_DIR"]
    database.ensure_data_dirs()

    with launch_lock(abs_data_dir):
        pid_rec = read_pid_record(abs_data_dir)
        if pid_rec is not None:
            ver = verify_process_identity(
                pid_rec["pid"],
                abs_app_dir,
                expected_start_time=pid_rec.get("start_time"),
                expected_record_app_dir=pid_rec.get("app_dir"),
                require_start_time=True,
            )
            if ver.verified:
                return StartResult(
                    status="already_running",
                    pid=pid_rec["pid"],
                    message=f"Command Centre is already running (PID {pid_rec['pid']}).",
                )
            if ver.reason == "missing_start_time":
                raise RuntimeError(
                    f"Cannot verify existing PID {pid_rec['pid']} metadata (start time unavailable); "
                    "refusing duplicate launch."
                )
            remove_pid_record(abs_data_dir)

        port_status = check_port_status(port=port, app_dir=abs_app_dir, data_dir=abs_data_dir)
        if port_status.owner == "self":
            listener_pid = port_status.pids[0]
            ver = verify_process_identity(listener_pid, abs_app_dir)
            if not ver.verified or not ver.process or not ver.process.start_time:
                raise RuntimeError(
                    f"Verified port listener PID {listener_pid} could not provide complete identity metadata."
                )
            write_pid_record(
                abs_data_dir,
                pid=listener_pid,
                start_time=ver.process.start_time,
                command=_extract_command_tokens(ver.process.command or ""),
                app_dir=abs_app_dir,
                port=port,
            )
            return StartResult(
                status="already_running",
                pid=listener_pid,
                message=f"Command Centre is already running (PID {listener_pid}).",
            )
        if port_status.owner == "conflict":
            raise RuntimeError(port_status.message)

        spec = build_background_spawn_spec(
            app_dir=abs_app_dir,
            data_dir=abs_data_dir,
            port=port,
            custom_command=custom_command,
        )
        exe = spec["command"][0]
        if not os.path.exists(exe) and shutil.which(exe) is None:
            raise RuntimeError(f"Virtual environment executable not found: {exe}")

        os.makedirs(os.path.dirname(spec["stdout_log"]), mode=0o700, exist_ok=True)
        with open(spec["stdout_log"], "ab") as out_f, open(spec["stderr_log"], "ab") as err_f:
            popen_kwargs: Dict[str, Any] = {
                "cwd": spec["cwd"],
                "env": spec["env"],
                "stdin": subprocess.DEVNULL,
                "stdout": out_f,
                "stderr": err_f,
                "close_fds": True,
            }
            if os.name == "nt":
                popen_kwargs["creationflags"] = spec["creationflags"]
            else:
                popen_kwargs["start_new_session"] = spec["start_new_session"]

            proc = subprocess.Popen(spec["command"], **popen_kwargs)

        time.sleep(0.05)
        if proc.poll() is not None:
            raise RuntimeError(
                f"Background server process exited immediately with code {proc.returncode}; "
                f"check {spec['stderr_log']}"
            )

        info = inspect_process(proc.pid)
        if not info.alive or not info.start_time:
            raise RuntimeError(
                f"Spawned process PID {proc.pid} could not be inspected with a valid start time."
            )
        write_pid_record(
            abs_data_dir,
            pid=proc.pid,
            start_time=info.start_time,
            command=spec["command"],
            app_dir=abs_app_dir,
            port=port,
        )
        return StartResult(
            status="started",
            pid=proc.pid,
            message=f"Started Command Centre in the background (PID {proc.pid}).",
        )


def _escape_vbs_string(value: str) -> str:
    return value.replace('"', '""')


def generate_windows_startup_vbs_content(
    app_dir: str,
    *,
    data_dir: Optional[str] = None,
) -> str:
    """Generates a windowless VBScript launcher suitable for the Windows user Startup folder."""
    abs_app_dir = ntpath.normpath(app_dir) if ntpath.isabs(app_dir) else os.path.abspath(app_dir)
    pythonw = ntpath.join(abs_app_dir, ".venv", "Scripts", "pythonw.exe")
    lifecycle_py = ntpath.join(abs_app_dir, "lifecycle.py")

    lines = [
        "' Command Centre silent background auto-start wrapper",
        'Set WshShell = CreateObject("WScript.Shell")',
        f'WshShell.CurrentDirectory = "{_escape_vbs_string(abs_app_dir)}"',
    ]
    arg_parts = [f'""{_escape_vbs_string(pythonw)}""', f'""{_escape_vbs_string(lifecycle_py)}""', "start-background", f'--app-dir ""{_escape_vbs_string(abs_app_dir)}""']
    if data_dir is not None and data_dir.strip():
        norm_data = ntpath.normpath(data_dir.strip())
        escaped_data = _escape_vbs_string(norm_data)
        lines.extend(
            [
                'Set procEnv = WshShell.Environment("PROCESS")',
                f'procEnv("{database.DATA_DIR_ENV_VAR}") = "{escaped_data}"',
            ]
        )
        arg_parts.append(f'--data-dir ""{escaped_data}""')
    inner_cmd = " ".join(arg_parts)
    lines.append(f'WshShell.Run "{inner_cmd}", 0, False')
    return "\r\n".join(lines) + "\r\n"


def write_windows_startup_vbs(
    output_path: str,
    *,
    app_dir: str,
    data_dir: Optional[str] = None,
) -> str:
    """Atomically writes the Windows Startup folder VBScript launcher."""
    abs_output = os.path.abspath(output_path)
    os.makedirs(os.path.dirname(abs_output), exist_ok=True)
    content = generate_windows_startup_vbs_content(app_dir=app_dir, data_dir=data_dir)
    staging = f"{abs_output}.tmp.{os.getpid()}.{uuid.uuid4().hex[:8]}"
    # Windows WScript requires UTF-16 LE BOM to interpret non-ASCII Unicode paths reliably.
    vbs_encoding = "utf-8" if content.isascii() else "utf-16"
    try:
        with open(staging, "w", encoding=vbs_encoding, newline="") as f:
            f.write(content)
            f.flush()
            os.fsync(f.fileno())
        os.replace(staging, abs_output)
        return abs_output
    except Exception:
        if os.path.exists(staging):
            try:
                os.remove(staging)
            except OSError:
                pass
        raise


def _build_cli_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="My Command Centre lifecycle management CLI")
    sub = parser.add_subparsers(dest="command", required=True)

    p_resolve = sub.add_parser("resolve-paths", help="Print resolved DATA_DIR and derived paths")
    p_resolve.add_argument("--key", help="Return a single path value by key name")
    p_resolve.add_argument("--ensure-dirs", action="store_true", help="Create DATA_DIR/logs/backups")
    p_resolve.add_argument("--data-dir", default=None)
    p_resolve.add_argument("--app-dir", default=None)

    p_get_name = sub.add_parser("get-app-name", help="Print effective APP_DISPLAY_NAME")
    p_get_name.add_argument(
        "--if-configured",
        action="store_true",
        help="Exit non-zero if no explicit config exists yet",
    )
    p_get_name.add_argument("--data-dir", default=None)
    p_get_name.add_argument("--app-dir", default=None)

    p_set_name = sub.add_parser("set-app-name", help="Persist APP_DISPLAY_NAME into DATA_DIR/.config.env")
    p_set_name.add_argument("name", help="Display title for Command Centre")
    p_set_name.add_argument(
        "--force",
        action="store_true",
        help="Overwrite an existing DATA_DIR/.config.env configuration",
    )
    p_set_name.add_argument("--data-dir", default=None)
    p_set_name.add_argument("--app-dir", default=None)

    p_wait = sub.add_parser("wait-ready", help="Poll HTTP endpoint until HTTP 200")
    p_wait.add_argument("--url", default=DEFAULT_URL)
    p_wait.add_argument("--timeout", type=float, default=DEFAULT_READY_TIMEOUT)
    p_wait.add_argument("--interval", type=float, default=DEFAULT_READY_INTERVAL)

    p_plist = sub.add_parser("write-macos-plist", help="Generate macOS launchd LaunchAgent plist")
    p_plist.add_argument("--output", required=True)
    p_plist.add_argument("--label", default=None)
    p_plist.add_argument("--python-bin", default=None)
    p_plist.add_argument("--app-dir", default=None)
    p_plist.add_argument("--data-dir", default=None)

    p_vbs = sub.add_parser("write-windows-startup-vbs", help="Generate Windows Startup VBScript launcher")
    p_vbs.add_argument("--output", required=True)
    p_vbs.add_argument("--app-dir", required=True)
    p_vbs.add_argument("--data-dir", default=None)

    p_port = sub.add_parser("check-port", help="Inspect port 8000 ownership")
    p_port.add_argument("--port", type=int, default=DEFAULT_PORT)
    p_port.add_argument("--allow-self", action="store_true")
    p_port.add_argument("--app-dir", default=None)
    p_port.add_argument("--data-dir", default=None)

    p_status = sub.add_parser("status", help="Inspect server PID and port status")
    p_status.add_argument("--port", type=int, default=DEFAULT_PORT)
    p_status.add_argument("--app-dir", default=None)
    p_status.add_argument("--data-dir", default=None)

    p_start = sub.add_parser("start-background", help="Start background server with duplicate protection")
    p_start.add_argument("--port", type=int, default=DEFAULT_PORT)
    p_start.add_argument("--app-dir", default=None)
    p_start.add_argument("--data-dir", default=None)

    p_stop = sub.add_parser("stop-server", help="Gracefully stop verified Command Centre process")
    p_stop.add_argument("--port", type=int, default=DEFAULT_PORT)
    p_stop.add_argument("--grace-timeout", type=float, default=DEFAULT_GRACE_TIMEOUT)
    p_stop.add_argument("--app-dir", default=None)
    p_stop.add_argument("--data-dir", default=None)

    return parser


def main(argv: Optional[List[str]] = None) -> int:
    parser = _build_cli_parser()
    args = parser.parse_args(argv)

    try:
        if args.command == "resolve-paths":
            paths = _sync_database_paths(data_dir=args.data_dir, app_dir=args.app_dir)
            if args.ensure_dirs:
                database.ensure_data_dirs()
            if args.key:
                if args.key not in paths:
                    print(f"Unknown path key: {args.key}", file=sys.stderr)
                    return 2
                print(paths[args.key])
                return 0
            print(json.dumps(paths, indent=2))
            return 0

        if args.command == "get-app-name":
            app_name, configured = get_effective_app_name(
                data_dir=args.data_dir, app_dir=args.app_dir
            )
            if args.if_configured and not configured:
                return 1
            print(app_name)
            return 0

        if args.command == "set-app-name":
            app_name, was_written = set_app_name_safe(
                args.name,
                data_dir=args.data_dir,
                app_dir=args.app_dir,
                overwrite_existing=args.force,
            )
            print(json.dumps({"app_name": app_name, "written": was_written}))
            return 0

        if args.command == "wait-ready":
            ok, msg = wait_for_readiness(
                url=args.url, timeout=args.timeout, interval=args.interval
            )
            print(msg, file=sys.stdout if ok else sys.stderr)
            return 0 if ok else 1

        if args.command == "write-macos-plist":
            out = write_macos_plist(
                args.output,
                app_dir=args.app_dir,
                data_dir=args.data_dir,
                label=args.label,
                python_bin=args.python_bin,
            )
            print(out)
            return 0

        if args.command == "write-windows-startup-vbs":
            out = write_windows_startup_vbs(
                args.output,
                app_dir=args.app_dir,
                data_dir=args.data_dir,
            )
            print(out)
            return 0

        if args.command == "check-port":
            status = check_port_status(
                port=args.port, app_dir=args.app_dir, data_dir=args.data_dir
            )
            print(json.dumps(asdict(status)))
            if status.owner == "conflict" or (status.owner == "self" and not args.allow_self):
                return 1
            return 0

        if args.command == "status":
            status_payload = get_server_status(
                port=args.port, app_dir=args.app_dir, data_dir=args.data_dir
            )
            print(json.dumps(status_payload, indent=2))
            return 0 if status_payload["running"] else 1

        if args.command == "start-background":
            res = start_background_server(
                app_dir=args.app_dir, data_dir=args.data_dir, port=args.port
            )
            print(json.dumps(asdict(res)))
            return 0

        if args.command == "stop-server":
            res = stop_server(
                app_dir=args.app_dir,
                data_dir=args.data_dir,
                port=args.port,
                grace_timeout=args.grace_timeout,
            )
            print(json.dumps(asdict(res)), file=sys.stdout if res.status != "refused_unverified" else sys.stderr)
            return 1 if res.status == "refused_unverified" else 0

    except Exception as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1

    return 2


if __name__ == "__main__":
    raise SystemExit(main())
