#!/bin/bash
set -euo pipefail

# Double-clickable macOS Finder wrapper for Command Centre uninstallation.
# Preserves arguments and exit status when invoked from Terminal, and keeps
# interactive Terminal windows open so users can read completion or error output.

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)"
TARGET_SCRIPT="${SCRIPT_DIR}/uninstall.sh"

pause_if_interactive() {
    if [ -t 0 ] && [ -t 1 ] && [ -z "${COMMAND_CENTRE_NO_PAUSE:-}" ]; then
        echo ""
        read -r -p "Press Enter to close this window..." _ || true
    fi
}

if [ ! -f "$TARGET_SCRIPT" ]; then
    echo "[ERROR] Cannot locate uninstaller script at: $TARGET_SCRIPT" >&2
    pause_if_interactive
    exit 1
fi

set +e
bash "$TARGET_SCRIPT" "$@"
EXIT_CODE=$?
set -e

if [ "$EXIT_CODE" -ne 0 ]; then
    echo "" >&2
    echo "[ERROR] Command Centre uninstallation exited with status ${EXIT_CODE}." >&2
fi

pause_if_interactive
exit "$EXIT_CODE"
