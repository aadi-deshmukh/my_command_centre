#!/bin/bash
set -euo pipefail

# Command Centre — macOS Installer & Updater
# Uses lifecycle.py for persistent DATA_DIR resolution, process safety,
# LaunchAgent plist generation, and readiness verification.

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)"
APP_DIR="$SCRIPT_DIR"

usage() {
    cat <<'EOF'
Usage: install.sh [--help]

Installs or updates Command Centre on macOS:
  - Validates Python 3.12+ and sets up .venv with pinned dependencies
  - Preserves existing DATA_DIR configuration (or sets up initial title)
  - Safely replaces and bootstraps the per-user LaunchAgent
  - Waits for HTTP readiness on http://127.0.0.1:8000/ before opening a browser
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

REQUIRED_FILES=("app.py" "database.py" "lifecycle.py" "requirements.txt")
for req in "${REQUIRED_FILES[@]}"; do
    if [ ! -f "$APP_DIR/$req" ]; then
        echo "[ERROR] Missing required application file: $APP_DIR/$req" >&2
        echo "Please run this installer from the Command Centre directory." >&2
        exit 1
    fi
done

USER_NAME="${USER:-$(id -un)}"
USER_ID="$(id -u)"
PLIST_LABEL="com.${USER_NAME}.commandcentre"
LAUNCH_AGENTS_DIR="$HOME/Library/LaunchAgents"
PLIST_PATH="${LAUNCH_AGENTS_DIR}/${PLIST_LABEL}.plist"
DOMAIN_TARGET="gui/${USER_ID}"
SERVICE_TARGET="${DOMAIN_TARGET}/${PLIST_LABEL}"
APP_PORT=8000
APP_URL="http://127.0.0.1:${APP_PORT}/"
READY_TIMEOUT="${COMMAND_CENTRE_READY_TIMEOUT:-20}"
ROLLBACK_READY_TIMEOUT="${COMMAND_CENTRE_ROLLBACK_READY_TIMEOUT:-$READY_TIMEOUT}"

SYS_PYTHON=""
VENV_DIR="$APP_DIR/.venv"
VENV_PYTHON="$VENV_DIR/bin/python"
DATA_DIR=""
LOG_DIR=""
CONFIG_FILE=""
DISPLAY_NAME=""
PLIST_WRITTEN_BY_RUN=0
HAS_PREVIOUS_PLIST=0
PLIST_BACKUP_DIR=""
PLIST_BACKUP_FILE=""
PLIST_BACKUP_MODE=""
BACKUP_SAFE_TO_CLEAN=0

on_exit() {
    if [ -n "$PLIST_BACKUP_DIR" ] && [ -d "$PLIST_BACKUP_DIR" ]; then
        if [ "$BACKUP_SAFE_TO_CLEAN" = "1" ]; then
            rm -rf "$PLIST_BACKUP_DIR"
            PLIST_BACKUP_DIR=""
        elif [ "$PLIST_WRITTEN_BY_RUN" = "0" ] && [ -f "$PLIST_PATH" ] && [ ! -L "$PLIST_PATH" ] && [ -n "$PLIST_BACKUP_FILE" ] && cmp -s "$PLIST_BACKUP_FILE" "$PLIST_PATH" 2>/dev/null; then
            rm -rf "$PLIST_BACKUP_DIR"
            PLIST_BACKUP_DIR=""
        elif [ -n "$PLIST_BACKUP_FILE" ] && [ -f "$PLIST_BACKUP_FILE" ]; then
            echo "[WARN] Previous LaunchAgent backup was preserved at: $PLIST_BACKUP_FILE" >&2
        fi
    fi
}
trap on_exit EXIT

validate_python312() {
    local candidate="$1"
    [ -n "$candidate" ] || return 1
    [ -x "$candidate" ] || return 1
    "$candidate" -c 'import sys, venv; raise SystemExit(0 if sys.version_info >= (3, 12) else 1)' >/dev/null 2>&1
}

find_python312() {
    if [ -n "${COMMAND_CENTRE_PYTHON_BIN:-}" ]; then
        if validate_python312 "$COMMAND_CENTRE_PYTHON_BIN"; then
            SYS_PYTHON="$COMMAND_CENTRE_PYTHON_BIN"
            return 0
        fi
        echo "[ERROR] Configured Python interpreter ($COMMAND_CENTRE_PYTHON_BIN) is missing, lacks venv, or is older than Python 3.12." >&2
        return 1
    fi

    local candidates=()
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
        "/opt/homebrew/bin/python3.13"
        "/opt/homebrew/bin/python3.12"
        "/opt/homebrew/bin/python3"
        "/usr/local/bin/python3.13"
        "/usr/local/bin/python3.12"
        "/usr/local/bin/python3"
    )

    local c
    for c in "${candidates[@]}"; do
        if validate_python312 "$c"; then
            SYS_PYTHON="$c"
            return 0
        fi
    done

    echo "[ERROR] Python 3.12 or newer (with the standard library venv module) is required." >&2
    echo "Please install Python 3.12+ from https://www.python.org/downloads/macos/ or via Homebrew (brew install python@3.12), then run this installer again." >&2
    return 1
}

verify_existing_plist_for_install() {
    HAS_PREVIOUS_PLIST=0
    [ -e "$PLIST_PATH" ] || [ -L "$PLIST_PATH" ] || return 0

    local check_out=""
    local check_rc=0
    set +e
    check_out="$("$SYS_PYTHON" - "$PLIST_PATH" "$PLIST_LABEL" <<'PY'
import os
import plistlib
import sys

plist_path, expected_label = sys.argv[1], sys.argv[2]
if os.path.islink(plist_path):
    print("Existing LaunchAgent path is a symbolic link and will not be overwritten.")
    raise SystemExit(1)

try:
    with open(plist_path, "rb") as f:
        data = plistlib.load(f)
except Exception as exc:
    print(f"Existing plist could not be parsed: {exc}")
    raise SystemExit(1)

if not isinstance(data, dict):
    print("Existing plist root is not a dictionary.")
    raise SystemExit(1)

label = data.get("Label")
prog_args = data.get("ProgramArguments")
if not isinstance(prog_args, list):
    prog_args = []
tokens = [str(x) for x in prog_args]

if label != expected_label:
    print(f"Plist Label {label!r} does not match expected {expected_label!r}.")
    raise SystemExit(1)

if "uvicorn" not in tokens or "app:app" not in tokens:
    print("Existing plist does not run Command Centre (uvicorn app:app).")
    raise SystemExit(1)

raise SystemExit(0)
PY
)"
    check_rc=$?
    set -e

    if [ "$check_rc" -ne 0 ]; then
        echo "[ERROR] Refusing to modify existing unrelated LaunchAgent at: $PLIST_PATH" >&2
        if [ -n "$check_out" ]; then
            echo "        Reason: $check_out" >&2
        fi
        exit 1
    fi
    HAS_PREVIOUS_PLIST=1
}

backup_existing_plist() {
    [ "$HAS_PREVIOUS_PLIST" = "1" ] || return 0
    if [ ! -f "$PLIST_PATH" ] || [ -L "$PLIST_PATH" ]; then
        echo "[ERROR] Expected verified LaunchAgent plist missing or unsafe before backup: $PLIST_PATH" >&2
        exit 1
    fi

    PLIST_BACKUP_DIR="$(umask 077 && mktemp -d "${TMPDIR:-/tmp}/commandcentre_plist_backup.XXXXXX")"
    chmod 700 "$PLIST_BACKUP_DIR"
    PLIST_BACKUP_FILE="${PLIST_BACKUP_DIR}/previous.plist"
    BACKUP_SAFE_TO_CLEAN=0

    local mode_out=""
    local rc=0
    set +e
    mode_out="$("$VENV_PYTHON" - "$PLIST_PATH" "$PLIST_BACKUP_FILE" "$PLIST_LABEL" <<'PY'
import os
import plistlib
import stat
import sys

src_path, backup_path, expected_label = sys.argv[1], sys.argv[2], sys.argv[3]
if os.path.islink(src_path):
    print("Source plist is a symlink.", file=sys.stderr)
    raise SystemExit(1)

st = os.stat(src_path)
orig_mode = stat.S_IMODE(st.st_mode)
with open(src_path, "rb") as f:
    raw = f.read()

data = plistlib.loads(raw)
if not isinstance(data, dict) or data.get("Label") != expected_label:
    print("Source plist failed Label verification.", file=sys.stderr)
    raise SystemExit(1)

tokens = [str(x) for x in (data.get("ProgramArguments") or [])]
if "uvicorn" not in tokens or "app:app" not in tokens:
    print("Source plist failed Command Centre verification.", file=sys.stderr)
    raise SystemExit(1)

fd = os.open(backup_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
try:
    with os.fdopen(fd, "wb") as bf:
        bf.write(raw)
        bf.flush()
        os.fsync(bf.fileno())
except Exception:
    raise

with open(backup_path, "rb") as check_f:
    backed_raw = check_f.read()
if backed_raw != raw or plistlib.loads(backed_raw) != data:
    print("Backup verification failed after write.", file=sys.stderr)
    raise SystemExit(1)

print(f"{orig_mode:04o}")
PY
)"
    rc=$?
    set -e

    if [ "$rc" -ne 0 ] || [ -z "$mode_out" ]; then
        echo "[ERROR] Failed to create a verified backup of existing LaunchAgent plist: $PLIST_PATH" >&2
        exit 1
    fi
    PLIST_BACKUP_MODE="$mode_out"
}

preflight_port_stdlib() {
    # Used only before .venv exists so obvious non-Command-Centre port conflicts abort early.
    "$SYS_PYTHON" - "$APP_PORT" <<'PY'
import shutil
import subprocess
import sys

port = int(sys.argv[1])
lsof_bin = shutil.which("lsof") or "/usr/sbin/lsof"
try:
    proc = subprocess.run(
        [lsof_bin, "-nP", f"-iTCP:{port}", "-sTCP:LISTEN", "-t"],
        capture_output=True,
        text=True,
        timeout=5,
    )
except Exception:
    raise SystemExit(0)

if proc.returncode != 0 or not proc.stdout.strip():
    raise SystemExit(0)

pids = []
for raw in proc.stdout.splitlines():
    s = raw.strip()
    if s.isdigit():
        pids.append(int(s))

if not pids:
    raise SystemExit(0)

unrelated = []
for pid in pids:
    ps = subprocess.run(
        ["ps", "-ww", "-p", str(pid), "-o", "command="],
        capture_output=True,
        text=True,
        timeout=5,
    )
    cmd = (ps.stdout or "").strip()
    if "uvicorn" in cmd and "app:app" in cmd:
        raise SystemExit(0)
    unrelated.append(f"PID {pid}: {cmd or '<unknown command>'}")

print(f"Port {port} is already occupied by another process:")
for item in unrelated:
    print(f"  - {item}")
print(f"Please stop the process using port {port} and re-run the installer.")
raise SystemExit(1)
PY
}

run_check_port() {
    local allow_self="$1"
    local args=("$APP_DIR/lifecycle.py" check-port --port "$APP_PORT" --app-dir "$APP_DIR")
    if [ "$allow_self" = "1" ]; then
        args+=(--allow-self)
    fi

    local raw_out=""
    local rc=0
    set +e
    raw_out="$("$VENV_PYTHON" "${args[@]}" 2>&1)"
    rc=$?
    set -e

    if [ "$rc" -ne 0 ]; then
        echo "[ERROR] Port ${APP_PORT} preflight check failed." >&2
        "$VENV_PYTHON" - "$raw_out" "$APP_PORT" <<'PY' >&2 || echo "        $raw_out" >&2
import json
import sys

raw, port = sys.argv[1], sys.argv[2]
data = json.loads(raw)
print(f"        {data.get('message', f'Port {port} is unavailable.')}")
for cmd in data.get("conflicting_commands") or []:
    print(f"        Active listener: {cmd}")
PY
        echo "        Command Centre requires exclusive use of 127.0.0.1:${APP_PORT}." >&2
        return 1
    fi
    return 0
}

is_service_loaded() {
    launchctl print "$SERVICE_TARGET" >/dev/null 2>&1
}

unload_existing_service_if_loaded() {
    if ! is_service_loaded; then
        return 0
    fi

    echo "Stopping existing LaunchAgent (${PLIST_LABEL})..."
    launchctl bootout "$SERVICE_TARGET" >/dev/null 2>&1 || true

    local attempt=0
    while is_service_loaded && [ "$attempt" -lt 10 ]; do
        sleep 0.2
        attempt=$((attempt + 1))
    done

    # Narrow compatibility fallback: only invoke legacy launchctl unload if bootout did not unload an existing plist.
    if is_service_loaded && [ -f "$PLIST_PATH" ]; then
        launchctl unload "$PLIST_PATH" >/dev/null 2>&1 || true
        sleep 0.3
    fi
}

print_recent_log_tail() {
    local log_path="$1"
    local label="$2"
    if [ -n "$log_path" ] && [ -s "$log_path" ]; then
        echo "        --- Last lines of ${label} ($log_path) ---" >&2
        tail -n 15 "$log_path" | sed 's/^/        /' >&2 || true
    elif [ -n "$log_path" ]; then
        echo "        Log path: $log_path" >&2
    fi
}

restore_previous_plist_and_restart() {
    local restore_out=""
    local restore_rc=0
    set +e
    restore_out="$("$VENV_PYTHON" - "$PLIST_BACKUP_FILE" "$PLIST_PATH" "$PLIST_BACKUP_MODE" <<'PY' 2>&1
import os
import stat
import sys
import uuid

backup_path, dest_path, mode_oct = sys.argv[1], sys.argv[2], sys.argv[3]
expected_mode = int(mode_oct, 8)

with open(backup_path, "rb") as bf:
    expected_bytes = bf.read()

parent_dir = os.path.dirname(os.path.abspath(dest_path))
staging = os.path.join(parent_dir, f".restore.{os.getpid()}.{uuid.uuid4().hex[:8]}.plist")
try:
    fd = os.open(staging, os.O_WRONLY | os.O_CREAT | os.O_EXCL, expected_mode)
    with os.fdopen(fd, "wb") as sf:
        sf.write(expected_bytes)
        sf.flush()
        os.fsync(sf.fileno())
    os.chmod(staging, expected_mode)
    os.replace(staging, dest_path)
except Exception as exc:
    if os.path.lexists(staging):
        try:
            os.unlink(staging)
        except OSError:
            pass
    print(f"Atomic restore failed: {exc}")
    raise SystemExit(1)

if os.path.islink(dest_path) or not os.path.isfile(dest_path):
    print("Restored target is not a regular file.")
    raise SystemExit(1)

with open(dest_path, "rb") as df:
    actual_bytes = df.read()
actual_mode = stat.S_IMODE(os.stat(dest_path).st_mode)
if actual_bytes != expected_bytes:
    print("Restored plist bytes do not match backup.")
    raise SystemExit(1)
if actual_mode != expected_mode:
    print(f"Restored plist permissions {actual_mode:04o} do not match expected {expected_mode:04o}.")
    raise SystemExit(1)

raise SystemExit(0)
PY
)"
    restore_rc=$?
    set -e

    if [ "$restore_rc" -ne 0 ]; then
        BACKUP_SAFE_TO_CLEAN=0
        echo "[ROLLBACK ERROR] Failed to restore previous LaunchAgent plist to ${PLIST_PATH}: ${restore_out}" >&2
        echo "[ROLLBACK ERROR] Previous working plist backup remains preserved at: ${PLIST_BACKUP_FILE}" >&2
        return 1
    fi

    # Restored plist on disk is verified byte-for-byte with original permissions; temporary backup can be cleaned safely on exit.
    BACKUP_SAFE_TO_CLEAN=1
    echo "[ROLLBACK] Restored previous LaunchAgent plist to ${PLIST_PATH} (permissions ${PLIST_BACKUP_MODE} preserved)." >&2

    local wait_i=0
    while [ "$wait_i" -lt 10 ]; do
        if "$VENV_PYTHON" "$APP_DIR/lifecycle.py" check-port --port "$APP_PORT" --app-dir "$APP_DIR" >/dev/null 2>&1; then
            break
        fi
        sleep 0.2
        wait_i=$((wait_i + 1))
    done

    if ! "$VENV_PYTHON" "$APP_DIR/lifecycle.py" check-port --port "$APP_PORT" --app-dir "$APP_DIR" >/dev/null 2>&1; then
        echo "[ROLLBACK WARN] Previous plist was restored at ${PLIST_PATH}, but cannot restart service because port ${APP_PORT} is occupied." >&2
        return 1
    fi

    local rb_boot_out=""
    local rb_boot_rc=0
    set +e
    rb_boot_out="$(launchctl bootstrap "$DOMAIN_TARGET" "$PLIST_PATH" 2>&1)"
    rb_boot_rc=$?
    set -e

    if [ "$rb_boot_rc" -ne 0 ] || ! is_service_loaded; then
        echo "[ROLLBACK ERROR] Previous plist was restored at ${PLIST_PATH}, but bootstrapping the restored service failed: ${rb_boot_out}" >&2
        return 1
    fi
    echo "[ROLLBACK] Previous LaunchAgent service re-registered and started in ${DOMAIN_TARGET}." >&2

    local rb_ready_out=""
    local rb_ready_rc=0
    set +e
    rb_ready_out="$("$VENV_PYTHON" "$APP_DIR/lifecycle.py" wait-ready --url "$APP_URL" --timeout "$ROLLBACK_READY_TIMEOUT" 2>&1)"
    rb_ready_rc=$?
    set -e

    if [ "$rb_ready_rc" -eq 0 ]; then
        echo "[ROLLBACK] Previous LaunchAgent service became ready (HTTP 200 at ${APP_URL})." >&2
        return 0
    fi

    echo "[ROLLBACK WARN] Previous plist was restored and service bootstrapped, but readiness did not pass within ${ROLLBACK_READY_TIMEOUT}s: ${rb_ready_out}" >&2
    return 1
}

rollback_failed_launch() {
    echo "" >&2
    echo "[ERROR] LaunchAgent startup failed; rolling back incomplete service registration..." >&2

    if is_service_loaded; then
        local diag_state
        diag_state="$(launchctl print "$SERVICE_TARGET" 2>&1 | head -n 20 || true)"
        if [ -n "$diag_state" ]; then
            echo "        LaunchAgent state snapshot:" >&2
            printf '%s\n' "$diag_state" | sed 's/^/        /' >&2
        fi
        unload_existing_service_if_loaded
    fi

    "$VENV_PYTHON" "$APP_DIR/lifecycle.py" stop-server --port "$APP_PORT" --app-dir "$APP_DIR" >/dev/null 2>&1 || true

    if [ "$HAS_PREVIOUS_PLIST" = "1" ] && [ -n "$PLIST_BACKUP_FILE" ] && [ -f "$PLIST_BACKUP_FILE" ]; then
        restore_previous_plist_and_restart || true
    elif [ "$PLIST_WRITTEN_BY_RUN" = "1" ] && [ -f "$PLIST_PATH" ]; then
        rm -f "$PLIST_PATH"
        echo "[ROLLBACK] Removed newly generated incomplete LaunchAgent plist: ${PLIST_PATH}" >&2
    fi

    if [ -n "$LOG_DIR" ]; then
        print_recent_log_tail "$LOG_DIR/commandcentre_err.log" "stderr log"
        print_recent_log_tail "$LOG_DIR/commandcentre.log" "stdout log"
        print_recent_log_tail "$LOG_DIR/app.log" "application log"
    fi

    if [ -n "$DATA_DIR" ]; then
        echo "        Your user database and configuration in $DATA_DIR were left untouched." >&2
    fi
}

echo "========================================"
echo "     Command Centre Setup (macOS)       "
echo "========================================"
echo "Application directory: $APP_DIR"
echo ""

# 1. Validate Python 3.12+
find_python312
echo "[OK] Using Python interpreter: $SYS_PYTHON"

# 2. Early preflight before modifying .venv, configuration, or launchd
verify_existing_plist_for_install
if [ -x "$VENV_PYTHON" ] && "$VENV_PYTHON" -c 'import sys; sys.path.insert(0, sys.argv[1]); import lifecycle; raise SystemExit(0 if sys.version_info >= (3, 12) else 1)' "$APP_DIR" >/dev/null 2>&1; then
    if ! run_check_port 1; then
        exit 1
    fi
else
    if ! preflight_port_stdlib; then
        exit 1
    fi
fi

# 3. Virtual environment setup & exact pinned dependencies
if [ -L "$VENV_DIR" ]; then
    echo "[ERROR] $VENV_DIR is a symbolic link; refusing to overwrite." >&2
    exit 1
fi

if [ -d "$VENV_DIR" ]; then
    if "$VENV_PYTHON" -c 'import sys; raise SystemExit(0 if sys.version_info >= (3, 12) else 1)' >/dev/null 2>&1; then
        echo "[OK] Existing Python 3.12+ virtual environment is valid; keeping it."
    else
        echo "Existing .venv is invalid or uses an unsupported Python version; recreating..."
        rm -rf "$VENV_DIR"
        "$SYS_PYTHON" -m venv "$VENV_DIR"
    fi
else
    echo "Creating virtual environment..."
    "$SYS_PYTHON" -m venv "$VENV_DIR"
fi

echo "Installing pinned dependencies from requirements.txt..."
if ! "$VENV_PYTHON" -m pip install --quiet -r "$APP_DIR/requirements.txt"; then
    echo "[ERROR] Failed to install Python dependencies from $APP_DIR/requirements.txt." >&2
    echo "Please check your Python/pip environment or network connection and re-run." >&2
    exit 1
fi

if ! "$VENV_PYTHON" -c 'import sys; sys.path.insert(0, sys.argv[1]); import fastapi, uvicorn, aiosqlite, lifecycle, database, app' "$APP_DIR" >/dev/null 2>&1; then
    echo "[ERROR] Required application modules failed to import inside $VENV_DIR." >&2
    exit 1
fi
echo "[OK] Python environment and dependencies verified."

# Authoritative port preflight once lifecycle.py is runnable in .venv
if ! run_check_port 1; then
    exit 1
fi

# 4. Resolve persistent DATA_DIR and configure application title safely
DATA_DIR="$("$VENV_PYTHON" "$APP_DIR/lifecycle.py" resolve-paths --ensure-dirs --key DATA_DIR --app-dir "$APP_DIR")"
LOG_DIR="$("$VENV_PYTHON" "$APP_DIR/lifecycle.py" resolve-paths --key LOG_DIR --app-dir "$APP_DIR")"
CONFIG_FILE="$("$VENV_PYTHON" "$APP_DIR/lifecycle.py" resolve-paths --key CONFIG_FILE --app-dir "$APP_DIR")"

echo "[OK] Persistent user data directory: $DATA_DIR"

set +e
EXISTING_NAME="$("$VENV_PYTHON" "$APP_DIR/lifecycle.py" get-app-name --if-configured --app-dir "$APP_DIR" 2>/dev/null)"
HAS_EXISTING_CFG=$?
set -e

if [ "$HAS_EXISTING_CFG" -eq 0 ] && [ -n "$EXISTING_NAME" ]; then
    # Migrates legacy APP_DIR/.config.env into DATA_DIR/.config.env if needed, without overwriting existing DATA_DIR/.config.env.
    "$VENV_PYTHON" "$APP_DIR/lifecycle.py" set-app-name "$EXISTING_NAME" --app-dir "$APP_DIR" >/dev/null
    DISPLAY_NAME="$("$VENV_PYTHON" "$APP_DIR/lifecycle.py" get-app-name --app-dir "$APP_DIR")"
    echo "[OK] Preserved existing application configuration in $CONFIG_FILE."
else
    USER_INPUT_NAME=""
    USER_INPUT_TITLE=""
    if [ "${COMMAND_CENTRE_NONINTERACTIVE:-0}" != "1" ]; then
        read -r -p "Enter your name (press Enter for 'My'): " USER_INPUT_NAME || USER_INPUT_NAME=""
        read -r -p "What do you want to call this app? (press Enter for 'Command Centre'): " USER_INPUT_TITLE || USER_INPUT_TITLE=""
    fi

    CANDIDATE_NAME="$("$VENV_PYTHON" - "$USER_INPUT_NAME" "$USER_INPUT_TITLE" <<'PY'
import sys

raw_name = sys.argv[1].replace("\r", "").replace("\n", "").strip()
raw_title = sys.argv[2].replace("\r", "").replace("\n", "").strip()
prefix = f"{raw_name}'s" if raw_name else "My"
title = raw_title if raw_title else "Command Centre"
print(f"{prefix} {title}")
PY
)"
    "$VENV_PYTHON" "$APP_DIR/lifecycle.py" set-app-name "$CANDIDATE_NAME" --app-dir "$APP_DIR" >/dev/null
    DISPLAY_NAME="$("$VENV_PYTHON" "$APP_DIR/lifecycle.py" get-app-name --app-dir "$APP_DIR")"
    echo "[OK] Saved initial application configuration in $CONFIG_FILE."
fi

# 5. Safely stop any existing service/server and register LaunchAgent
echo ""
echo "Configuring macOS LaunchAgent (${PLIST_LABEL})..."

backup_existing_plist
unload_existing_service_if_loaded

set +e
STOP_OUT="$("$VENV_PYTHON" "$APP_DIR/lifecycle.py" stop-server --port "$APP_PORT" --app-dir "$APP_DIR" 2>&1)"
STOP_RC=$?
set -e

if [ "$STOP_RC" -ne 0 ]; then
    echo "[ERROR] Unable to stop existing process cleanly on port ${APP_PORT}." >&2
    echo "        $STOP_OUT" >&2
    exit 1
fi

# Allow brief kernel socket teardown after stop before confirming port is free.
PORT_WAIT_ATTEMPTS=0
while [ "$PORT_WAIT_ATTEMPTS" -lt 10 ]; do
    if "$VENV_PYTHON" "$APP_DIR/lifecycle.py" check-port --port "$APP_PORT" --app-dir "$APP_DIR" >/dev/null 2>&1; then
        break
    fi
    sleep 0.2
    PORT_WAIT_ATTEMPTS=$((PORT_WAIT_ATTEMPTS + 1))
done

if ! run_check_port 0; then
    exit 1
fi

"$VENV_PYTHON" "$APP_DIR/lifecycle.py" write-macos-plist \
    --output "$PLIST_PATH" \
    --label "$PLIST_LABEL" \
    --python-bin "$VENV_PYTHON" \
    --app-dir "$APP_DIR" \
    --data-dir "$DATA_DIR" >/dev/null
chmod 644 "$PLIST_PATH"
PLIST_WRITTEN_BY_RUN=1
echo "[OK] Generated LaunchAgent plist: $PLIST_PATH"

set +e
BOOTSTRAP_OUT="$(launchctl bootstrap "$DOMAIN_TARGET" "$PLIST_PATH" 2>&1)"
BOOTSTRAP_RC=$?
set -e

if [ "$BOOTSTRAP_RC" -ne 0 ]; then
    echo "[ERROR] launchctl bootstrap failed (exit ${BOOTSTRAP_RC}): ${BOOTSTRAP_OUT}" >&2
    rollback_failed_launch
    exit 1
fi

if ! is_service_loaded; then
    echo "[ERROR] LaunchAgent did not stay loaded in ${DOMAIN_TARGET} after bootstrap." >&2
    rollback_failed_launch
    exit 1
fi
echo "[OK] LaunchAgent registered and started in ${DOMAIN_TARGET}."

# 6. Wait for genuine HTTP 200 readiness before opening the browser
echo "Waiting for Command Centre to respond at ${APP_URL}..."
set +e
READY_OUT="$("$VENV_PYTHON" "$APP_DIR/lifecycle.py" wait-ready --url "$APP_URL" --timeout "$READY_TIMEOUT" 2>&1)"
READY_RC=$?
set -e

if [ "$READY_RC" -ne 0 ]; then
    echo "[ERROR] Command Centre failed readiness check: ${READY_OUT}" >&2
    rollback_failed_launch
    exit 1
fi

BACKUP_SAFE_TO_CLEAN=1
if [ -n "$PLIST_BACKUP_DIR" ] && [ -d "$PLIST_BACKUP_DIR" ]; then
    rm -rf "$PLIST_BACKUP_DIR"
    PLIST_BACKUP_DIR=""
fi

echo ""
echo "========================================"
echo " Setup complete! Command Centre is ready"
echo "========================================"
echo "Display name      : $DISPLAY_NAME"
echo "Application dir   : $APP_DIR"
echo "Persistent data   : $DATA_DIR"
echo "Logs directory    : $LOG_DIR"
echo "LaunchAgent plist : $PLIST_PATH"
echo "Web address       : $APP_URL"
echo ""
echo "Optional macOS Dock shortcut:"
echo "  1. Open Safari to ${APP_URL}"
echo "  2. Choose File -> Add to Dock"
echo ""

if command -v open >/dev/null 2>&1; then
    open "$APP_URL" >/dev/null 2>&1 || true
fi
