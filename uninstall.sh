#!/bin/bash
set -euo pipefail

# Command Centre — Safe macOS Uninstaller
# Verifies LaunchAgent ownership, avoids killing unrelated port 8000 processes,
# preserves persistent DATA_DIR by default, and guards Option 2 destructive wipes.

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)"
APP_DIR="$SCRIPT_DIR"

usage() {
    cat <<'EOF'
Usage: uninstall.sh [--help]

Safely uninstalls Command Centre on macOS:
  - Verifies LaunchAgent ownership before booting out or removing its plist
  - Uses lifecycle.py stop-server to stop only verified Command Centre processes
  - Preserves persistent DATA_DIR (database, config, backups, logs) by default
  - Offers an explicit Option [2] complete wipe requiring exact 'DELETE' confirmation
EOF
}

for arg in "$@"; do
    case "$arg" in
        -h|--help)
            usage
            exit 0
            ;;
        *)
            echo "[ERROR] Unknown option: $arg" >&2
            usage >&2
            exit 2
            ;;
    esac
done

USER_NAME="${USER:-$(id -un)}"
USER_ID="$(id -u)"
PLIST_LABEL="com.${USER_NAME}.commandcentre"
PLIST_PATH="$HOME/Library/LaunchAgents/${PLIST_LABEL}.plist"
DOMAIN_TARGET="gui/${USER_ID}"
SERVICE_TARGET="${DOMAIN_TARGET}/${PLIST_LABEL}"
APP_PORT=8000

VENV_PYTHON="$APP_DIR/.venv/bin/python"
PY_BIN=""
HAS_LIFECYCLE=0

select_python_runner() {
    if [ -x "$VENV_PYTHON" ] && "$VENV_PYTHON" -c 'import sys; sys.path.insert(0, sys.argv[1]); import lifecycle' "$APP_DIR" >/dev/null 2>&1; then
        PY_BIN="$VENV_PYTHON"
        HAS_LIFECYCLE=1
        return 0
    fi

    local candidates=()
    if [ -n "${COMMAND_CENTRE_PYTHON_BIN:-}" ]; then
        candidates+=("$COMMAND_CENTRE_PYTHON_BIN")
    fi
    local cmd_py
    for cmd_name in python3.13 python3.12 python3; do
        cmd_py="$(command -v "$cmd_name" 2>/dev/null || true)"
        if [ -n "$cmd_py" ]; then
            candidates+=("$cmd_py")
        fi
    done
    candidates+=(
        "/Library/Frameworks/Python.framework/Versions/3.13/bin/python3"
        "/Library/Frameworks/Python.framework/Versions/3.12/bin/python3"
        "/opt/homebrew/bin/python3"
        "/usr/local/bin/python3"
        "/usr/bin/python3"
    )

    local c
    for c in "${candidates[@]}"; do
        if [ -n "$c" ] && [ -x "$c" ] && "$c" -c 'import os, plistlib, sys; raise SystemExit(0 if sys.version_info >= (3, 8) else 1)' >/dev/null 2>&1; then
            PY_BIN="$c"
            HAS_LIFECYCLE=0
            return 0
        fi
    done

    echo "[ERROR] Could not locate a working Python 3 interpreter for safe uninstallation checks." >&2
    return 1
}

resolve_data_dir_no_create() {
    if [ "$HAS_LIFECYCLE" = "1" ]; then
        "$PY_BIN" "$APP_DIR/lifecycle.py" resolve-paths --key DATA_DIR --app-dir "$APP_DIR"
        return 0
    fi

    "$PY_BIN" - <<'PY'
import os

override = os.environ.get("COMMAND_CENTRE_DATA_DIR", "").strip()
if override:
    print(os.path.abspath(os.path.expanduser(override)))
else:
    print(os.path.abspath(os.path.expanduser("~/Library/Application Support/CommandCentre")))
PY
}

verify_plist_ownership() {
    local check_out=""
    local rc=0
    set +e
    check_out="$("$PY_BIN" - "$PLIST_PATH" "$PLIST_LABEL" "$APP_DIR" <<'PY'
import os
import plistlib
import sys

plist_path, expected_label, app_dir = sys.argv[1], sys.argv[2], sys.argv[3]
if os.path.islink(plist_path):
    print("Target LaunchAgent path is a symbolic link; refusing to modify it.")
    raise SystemExit(1)

try:
    with open(plist_path, "rb") as f:
        data = plistlib.load(f)
except Exception as exc:
    print(f"Cannot parse LaunchAgent plist ({exc}); refusing to remove unverified file.")
    raise SystemExit(1)

if not isinstance(data, dict):
    print("LaunchAgent plist root is not a dictionary.")
    raise SystemExit(1)

label = data.get("Label")
if label != expected_label:
    print(f"Label mismatch: found {label!r}, expected {expected_label!r}.")
    raise SystemExit(1)

prog_args = data.get("ProgramArguments")
if not isinstance(prog_args, list):
    print("LaunchAgent plist has no ProgramArguments list.")
    raise SystemExit(1)

tokens = [str(x) for x in prog_args]
if "uvicorn" not in tokens or "app:app" not in tokens:
    print("ProgramArguments do not run Command Centre (uvicorn app:app).")
    raise SystemExit(1)

expected_real = os.path.realpath(app_dir)
work_dir = data.get("WorkingDirectory")
if not isinstance(work_dir, str) or not work_dir.strip():
    print("LaunchAgent plist is missing WorkingDirectory.")
    raise SystemExit(1)
if os.path.realpath(work_dir) != expected_real:
    print(f"WorkingDirectory mismatch: {work_dir!r} does not belong to {app_dir!r}.")
    raise SystemExit(1)

if "--app-dir" in tokens:
    idx = tokens.index("--app-dir")
    if idx + 1 >= len(tokens) or os.path.realpath(tokens[idx + 1]) != expected_real:
        found = tokens[idx + 1] if idx + 1 < len(tokens) else "<missing>"
        print(f"--app-dir mismatch: {found!r} does not belong to {app_dir!r}.")
        raise SystemExit(1)

raise SystemExit(0)
PY
)"
    rc=$?
    set -e

    if [ "$rc" -ne 0 ]; then
        echo "[ERROR] Refusing to unload or remove LaunchAgent at: $PLIST_PATH" >&2
        if [ -n "$check_out" ]; then
            echo "        Reason: $check_out" >&2
        fi
        return 1
    fi
    return 0
}

is_service_loaded() {
    launchctl print "$SERVICE_TARGET" >/dev/null 2>&1
}

unload_verified_service_if_loaded() {
    local plist_exists="$1"
    if ! is_service_loaded; then
        return 0
    fi

    # If the plist file itself did not exist on disk, verify launchd's in-memory metadata
    # points to this APP_DIR before booting out the label.
    if [ "$plist_exists" != "1" ]; then
        local launchctl_info
        launchctl_info="$(launchctl print "$SERVICE_TARGET" 2>&1 || true)"
        local service_belongs
        set +e
        service_belongs="$("$PY_BIN" - "$APP_DIR" "$launchctl_info" <<'PY'
import os
import sys

expected_real = os.path.realpath(sys.argv[1])
raw = sys.argv[2]
has_app = ("uvicorn" in raw and "app:app" in raw)
has_dir = (expected_real in raw) or (os.path.abspath(sys.argv[1]) in raw)
raise SystemExit(0 if (has_app and has_dir) else 1)
PY
)"
        local belongs_rc=$?
        set -e
        if [ "$belongs_rc" -ne 0 ]; then
            echo "[ERROR] Loaded service ${SERVICE_TARGET} could not be verified as belonging to ${APP_DIR}; refusing to boot it out." >&2
            return 1
        fi
    fi

    echo "Booting out LaunchAgent (${PLIST_LABEL})..."
    launchctl bootout "$SERVICE_TARGET" >/dev/null 2>&1 || true

    local attempt=0
    while is_service_loaded && [ "$attempt" -lt 10 ]; do
        sleep 0.2
        attempt=$((attempt + 1))
    done

    # Narrow compatibility fallback if bootout did not unload an existing plist on older macOS.
    if is_service_loaded && [ -f "$PLIST_PATH" ]; then
        launchctl unload "$PLIST_PATH" >/dev/null 2>&1 || true
        sleep 0.3
    fi

    if is_service_loaded; then
        echo "[ERROR] LaunchAgent ${SERVICE_TARGET} remained loaded after bootout." >&2
        return 1
    fi
    return 0
}

stop_server_safely() {
    if [ "$HAS_LIFECYCLE" = "1" ]; then
        local stop_out=""
        local stop_rc=0
        set +e
        stop_out="$("$PY_BIN" "$APP_DIR/lifecycle.py" stop-server --port "$APP_PORT" --app-dir "$APP_DIR" 2>&1)"
        stop_rc=$?
        set -e

        if [ "$stop_rc" -eq 0 ]; then
            "$PY_BIN" - "$stop_out" <<'PY' || echo "[OK] Command Centre server is stopped."
import json
import sys

data = json.loads(sys.argv[1])
print(f"[OK] {data.get('message', 'Command Centre server stopped.')}")
PY
            return 0
        fi

        echo "[WARN] Did not stop process on port ${APP_PORT} because it could not be verified as this Command Centre installation:" >&2
        "$PY_BIN" - "$stop_out" <<'PY' >&2 || echo "       $stop_out" >&2
import json
import sys

data = json.loads(sys.argv[1])
print(f"       {data.get('message', 'Process identity verification failed.')}")
PY
        echo "       Unrelated processes are never terminated by this uninstaller." >&2
        return 0
    fi

    # Stdlib fallback if .venv was already deleted before running uninstall.sh
    "$PY_BIN" - "$APP_PORT" "$APP_DIR" <<'PY'
import os
import shutil
import signal
import subprocess
import sys
import time

port = int(sys.argv[1])
app_dir = sys.argv[2]
expected_real = os.path.realpath(app_dir)
lsof_bin = shutil.which("lsof") or "/usr/sbin/lsof"

try:
    proc = subprocess.run(
        [lsof_bin, "-nP", f"-iTCP:{port}", "-sTCP:LISTEN", "-t"],
        capture_output=True,
        text=True,
        timeout=5,
    )
except Exception:
    print("[OK] No verified Command Centre listener detected.")
    raise SystemExit(0)

if proc.returncode != 0 or not proc.stdout.strip():
    print("[OK] Command Centre server is not running.")
    raise SystemExit(0)

for raw in proc.stdout.splitlines():
    s = raw.strip()
    if not s.isdigit():
        continue
    pid = int(s)
    ps = subprocess.run(
        ["ps", "-ww", "-p", str(pid), "-o", "command="],
        capture_output=True,
        text=True,
        timeout=5,
    )
    cmd = (ps.stdout or "").strip()
    tokens = cmd.split()
    verified = False
    if "uvicorn" in tokens and "app:app" in tokens:
        if "--app-dir" in tokens:
            idx = tokens.index("--app-dir")
            if idx + 1 < len(tokens) and os.path.realpath(tokens[idx + 1]) == expected_real:
                verified = True
        else:
            cwd_proc = subprocess.run(
                [lsof_bin, "-a", "-p", str(pid), "-d", "cwd", "-Fn"],
                capture_output=True,
                text=True,
                timeout=5,
            )
            for line in cwd_proc.stdout.splitlines():
                if line.startswith("n") and os.path.realpath(line[1:]) == expected_real:
                    verified = True
                    break
    if not verified:
        print(
            f"[WARN] Port {port} listener PID {pid} could not be verified for {app_dir}; "
            "leaving it untouched.",
            file=sys.stderr,
        )
        continue

    try:
        os.kill(pid, signal.SIGTERM)
    except ProcessLookupError:
        continue
    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline:
        try:
            os.kill(pid, 0)
            time.sleep(0.1)
        except ProcessLookupError:
            print(f"[OK] Gracefully stopped verified Command Centre server (PID {pid}).")
            break
    else:
        print(
            f"[WARN] Verified server PID {pid} did not exit within timeout; please stop it manually.",
            file=sys.stderr,
        )
PY
}

echo "========================================"
echo "      Uninstalling Command Centre       "
echo "========================================"
echo "Application directory: $APP_DIR"
echo ""

select_python_runner
DATA_DIR="$(resolve_data_dir_no_create)"
echo "Persistent data dir  : $DATA_DIR"
echo ""

# 1. Inspect LaunchAgent ownership BEFORE bootout or file removal
PLIST_EXISTS=0
if [ -e "$PLIST_PATH" ] || [ -L "$PLIST_PATH" ]; then
    PLIST_EXISTS=1
    if ! verify_plist_ownership; then
        exit 1
    fi
fi

# 2. Boot out LaunchAgent BEFORE stopping server so KeepAlive does not respawn it
if ! unload_verified_service_if_loaded "$PLIST_EXISTS"; then
    exit 1
fi

# 3. Stop any remaining verified Command Centre server safely (never kill unrelated listeners)
stop_server_safely

# 4. Remove verified LaunchAgent plist only after service shutdown confirmation
if [ "$PLIST_EXISTS" = "1" ]; then
    rm -f "$PLIST_PATH"
    echo "[OK] Removed LaunchAgent plist: $PLIST_PATH"
else
    echo "[OK] No LaunchAgent plist present at: $PLIST_PATH"
fi

if is_service_loaded; then
    echo "[ERROR] Background service ${SERVICE_TARGET} is still loaded." >&2
    exit 1
fi

echo ""
echo "Background service unregistered and verified server stopped."
echo ""

# 5. Data preservation (Default) vs explicit destructive wipe
echo "How would you like to handle your data?"
echo "  [1] Keep my database, configuration, backups, and logs [Default]"
echo "      (Persistent data in $DATA_DIR and any legacy files in $APP_DIR stay intact)"
echo "  [2] Complete Wipe"
echo "      (Permanently deletes persistent DATA_DIR, known Command Centre legacy files in $APP_DIR, .venv, and __pycache__)"
IFS= read -r -p "Select an option (1 or 2, default is 1): " UNINSTALL_CHOICE || UNINSTALL_CHOICE=""

if [ "$UNINSTALL_CHOICE" = "2" ]; then
    echo ""
    echo "WARNING: Complete Wipe will permanently delete:"
    echo "  - Persistent DATA_DIR and everything inside it:"
    echo "      $DATA_DIR"
    echo "    (including database, WAL/SHM sidecars, .config.env, backups/, and logs/)"
    echo "  - Known Command Centre legacy files inside $APP_DIR (if present):"
    echo "      command_center.db, command_center.db-wal, command_center.db-shm,"
    echo "      command_center.db-journal, .config.env, commandcentre.log, commandcentre_err.log"
    echo "  - Local virtual environment and bytecode cache:"
    echo "      $APP_DIR/.venv and $APP_DIR/__pycache__"
    echo "  (Repository source files and any unrelated files in $APP_DIR are preserved.)"
    echo ""
    IFS= read -r -p "Are you sure? This CANNOT be undone! Type 'DELETE' to confirm: " CONFIRM_DELETE || CONFIRM_DELETE=""

    if [ "$CONFIRM_DELETE" = "DELETE" ]; then
        echo ""
        echo "Performing verified complete wipe..."
        "$PY_BIN" - "$DATA_DIR" "$APP_DIR" <<'PY'
import os
import sys

data_dir_arg = sys.argv[1]
app_dir_arg = sys.argv[2]

LEGACY_OWNED_FILES = (
    "command_center.db",
    "command_center.db-wal",
    "command_center.db-shm",
    "command_center.db-journal",
    ".config.env",
    "commandcentre.log",
    "commandcentre_err.log",
)

REPO_KNOWN_ENTRIES = {
    "app.py",
    "database.py",
    "lifecycle.py",
    "install.sh",
    "uninstall.sh",
    "install.command",
    "uninstall.command",
    "install.bat",
    "uninstall.bat",
    "requirements.txt",
    "README.md",
    ".gitignore",
    ".git",
    "templates",
}

home_env = os.environ.get("HOME", "")
abs_data = os.path.abspath(data_dir_arg)
real_data = os.path.realpath(abs_data)
abs_app = os.path.abspath(app_dir_arg)
real_app = os.path.realpath(abs_app)
abs_home = os.path.abspath(home_env) if home_env else ""
real_home = os.path.realpath(abs_home) if abs_home else ""


def validate_safe_data_dir(raw_path: str, abs_path: str, real_path: str) -> None:
    if not raw_path or not raw_path.strip():
        raise ValueError("Refusing to delete empty DATA_DIR path.")
    if os.path.islink(abs_path):
        raise ValueError(f"Refusing to delete symlinked DATA_DIR path: {abs_path}")

    forbidden = {
        "/",
        os.path.realpath("/"),
        "/Users",
        "/System",
        "/Library",
        "/Applications",
        "/usr",
        "/bin",
        "/sbin",
        "/etc",
        "/var",
        "/private",
        "/tmp",
        "/private/tmp",
        "/opt",
        abs_app,
        real_app,
    }
    if abs_home:
        forbidden.update(
            {
                abs_home,
                real_home,
                os.path.join(abs_home, "Library"),
                os.path.realpath(os.path.join(abs_home, "Library")),
                os.path.join(abs_home, "Library", "Application Support"),
                os.path.realpath(os.path.join(abs_home, "Library", "Application Support")),
            }
        )

    if abs_path in forbidden or real_path in forbidden:
        raise ValueError(f"Refusing to delete unsafe protected path: {abs_path} (resolved: {real_path})")

    for protected in [p for p in (real_app, real_home) if p]:
        try:
            if os.path.commonpath([real_path, protected]) == real_path:
                raise ValueError(
                    f"Refusing to delete DATA_DIR ({real_path}) because it contains protected path ({protected})."
                )
        except ValueError as exc:
            if "contains protected path" in str(exc):
                raise


def safe_rmtree_no_symlinks(root_path: str) -> None:
    if os.path.islink(root_path):
        os.unlink(root_path)
        return
    if not os.path.exists(root_path):
        return
    with os.scandir(root_path) as it:
        for entry in it:
            if entry.is_symlink():
                # Never follow symlinks outside the target directory.
                os.unlink(entry.path)
            elif entry.is_dir(follow_symlinks=False):
                safe_rmtree_no_symlinks(entry.path)
            else:
                os.unlink(entry.path)
    os.rmdir(root_path)


try:
    validate_safe_data_dir(data_dir_arg, abs_data, real_data)
except ValueError as exc:
    print(f"[ERROR] {exc}", file=sys.stderr)
    raise SystemExit(1)

removed_targets = []
tracked_targets = [abs_data]

if os.path.lexists(abs_data):
    safe_rmtree_no_symlinks(abs_data)
    removed_targets.append(abs_data)

for legacy_name in LEGACY_OWNED_FILES:
    lp = os.path.join(abs_app, legacy_name)
    tracked_targets.append(lp)
    if os.path.lexists(lp):
        if os.path.islink(lp) or not os.path.isdir(lp):
            os.unlink(lp)
            removed_targets.append(lp)

for env_sub in ("__pycache__", ".venv"):
    sub_path = os.path.join(abs_app, env_sub)
    tracked_targets.append(sub_path)
    if os.path.lexists(sub_path):
        safe_rmtree_no_symlinks(sub_path)
        removed_targets.append(sub_path)

remaining = [p for p in tracked_targets if os.path.lexists(p)]
if remaining:
    print("[ERROR] Complete wipe did not remove all targeted paths:", file=sys.stderr)
    for r in remaining:
        print(f"        Still present: {r}", file=sys.stderr)
    raise SystemExit(1)

preserved_unknown = []
with os.scandir(abs_app) as it:
    for entry in sorted(it, key=lambda e: e.name):
        if entry.name not in REPO_KNOWN_ENTRIES:
            preserved_unknown.append(entry.path)

if removed_targets:
    for item in removed_targets:
        print(f"[OK] Deleted: {item}")
else:
    print("[OK] No persistent DATA_DIR or Command Centre legacy files existed to delete.")

if preserved_unknown:
    print("[INFO] Preserved non-Command-Centre / unknown files or directories in application directory:")
    for item in preserved_unknown:
        print(f"       Preserved: {item}")
PY
        echo "[OK] Verified deletion of persistent DATA_DIR, known Command Centre legacy files, .venv, and __pycache__."
        echo "[OK] Repository source files and any unrelated files in $APP_DIR remain preserved."
    else
        echo ""
        echo "Confirmation did not match 'DELETE'. Preserving all user data, legacy files, and environment safely."
    fi
else
    echo ""
    echo "[OK] User data preserved safely."
    echo "     Persistent DATA_DIR : $DATA_DIR"
    echo "     Re-run install.sh or install.command anytime to restore background service."
fi

echo ""
echo "========================================"
echo "Uninstallation complete."
echo "========================================"
