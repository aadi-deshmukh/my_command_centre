@echo off
setlocal DisableDelayedExpansion

:: Command Centre — Safe Windows Uninstaller
:: Verifies Startup entry ownership, uses lifecycle.py stop-server to avoid killing
:: unrelated port 8000 listeners, preserves DATA_DIR by default, and restricts
:: destructive deletion to DATA_DIR plus explicitly owned legacy files.

set "RAW_SCRIPT_DIR=%~dp0"
if "%RAW_SCRIPT_DIR:~-1%"=="\" (
    set "APP_DIR=%RAW_SCRIPT_DIR:~0,-1%"
) else (
    set "APP_DIR=%RAW_SCRIPT_DIR%"
)
set "CC_SELF_BAT=%~f0"
set "APP_PORT=8000"
set "VENV_DIR=%APP_DIR%\.venv"
set "VENV_PYTHON=%VENV_DIR%\Scripts\python.exe"
set "PY_BIN="
set "SYS_PYTHON="
set "HAS_LIFECYCLE=0"
set "DATA_DIR="
set "VBS_REMOVED=0"
set "SERVER_STOP_NOTE="

:parse_args
if "%~1"=="" goto :args_done
if /i "%~1"=="-h" goto :show_help
if /i "%~1"=="--help" goto :show_help
echo [ERROR] Unknown option: %~1 >&2
call :print_usage >&2
set "FINAL_EXIT=2"
goto :finish_with_pause

:show_help
call :print_usage
set "FINAL_EXIT=0"
goto :end_no_pause

:args_done
echo ========================================
echo    Uninstalling Command Centre (Windows)
echo ========================================
echo Application directory: %APP_DIR%
echo.

call :select_python_runners
if errorlevel 1 (
    set "FINAL_EXIT=1"
    goto :finish_with_pause
)

call :resolve_data_dir_no_create
if not defined DATA_DIR (
    echo [ERROR] Could not resolve persistent DATA_DIR path. >&2
    set "FINAL_EXIT=1"
    goto :finish_with_pause
)
echo Persistent data dir  : %DATA_DIR%
echo.

:: 1. Inspect and remove Startup folder entry ONLY if verified as belonging to this installation
set "STARTUP_VBS="
if defined APPDATA set "STARTUP_VBS=%APPDATA%\Microsoft\Windows\Start Menu\Programs\Startup\CommandCentre.vbs"

if defined STARTUP_VBS (
    if exist "%STARTUP_VBS%" (
        call :verify_startup_vbs
        if errorlevel 1 (
            set "FINAL_EXIT=1"
            goto :finish_with_pause
        )
        del /f /q "%STARTUP_VBS%"
        if exist "%STARTUP_VBS%" (
            echo [ERROR] Failed to remove Startup entry: %STARTUP_VBS% >&2
            set "FINAL_EXIT=1"
            goto :finish_with_pause
        )
        set "VBS_REMOVED=1"
        echo [OK] Removed verified Startup entry: %STARTUP_VBS%
    ) else (
        echo [OK] No Startup entry present at: %STARTUP_VBS%
    )
) else (
    echo [WARN] APPDATA is unset; skipping Startup folder check. >&2
)

:: 2. Stop only a verified Command Centre server process safely
call :stop_server_safely

echo.
echo Background startup unregistered and verified server check complete.
echo.

:: 3. Data preservation (Default) vs explicit destructive wipe
echo How would you like to handle your data?
echo   [1] Keep my database, configuration, backups, and logs [Default]
echo       Persistent data in "%DATA_DIR%" and any legacy files in "%APP_DIR%" stay intact.
echo   [2] Complete Wipe
echo       Permanently deletes "%DATA_DIR%", known Command Centre legacy files in "%APP_DIR%", .venv, and __pycache__.
set "UNINSTALL_CHOICE="
set /p UNINSTALL_CHOICE="Select an option (1 or 2, default is 1): "

set "CC_CHOICE=%UNINSTALL_CHOICE%"
"%PY_BIN%" -c "import os, sys; sys.exit(0 if os.environ.get('CC_CHOICE','') == '2' else 1)" >nul 2>&1
if errorlevel 1 goto :preserve_default

echo.
echo WARNING: Complete Wipe will permanently delete:
echo   - Persistent DATA_DIR and everything inside it:
echo       %DATA_DIR%
echo     (database, WAL/SHM sidecars, .config.env, backups, and logs)
echo   - Known Command Centre legacy files inside "%APP_DIR%" (if present):
echo       command_center.db, command_center.db-wal, command_center.db-shm,
echo       command_center.db-journal, .config.env, commandcentre.log, commandcentre_err.log
echo   - Local virtual environment and bytecode cache:
echo       "%APP_DIR%\.venv" and "%APP_DIR%\__pycache__"
echo   (Repository source files and any unrelated user files/directories are preserved.)
echo.

set "CONFIRM_DELETE="
set /p CONFIRM_DELETE="Are you sure? This CANNOT be undone! Type 'DELETE' to confirm: "

"%PY_BIN%" -c "import os, sys; sys.exit(0 if os.environ.get('CONFIRM_DELETE','') == 'DELETE' else 1)" >nul 2>&1
if errorlevel 1 goto :confirm_rejected

echo.
echo Performing verified complete wipe...
call :perform_complete_wipe
if errorlevel 1 (
    set "FINAL_EXIT=1"
    goto :finish_with_pause
)

echo [OK] Verified deletion of persistent DATA_DIR, known Command Centre legacy files, .venv, and __pycache__.
echo [OK] Repository source files and any unrelated files in "%APP_DIR%" remain preserved.
set "FINAL_EXIT=0"
goto :uninstall_done

:confirm_rejected
echo.
echo Confirmation did not match 'DELETE'. Preserving all user data, legacy files, and environment safely.
set "FINAL_EXIT=0"
goto :uninstall_done

:preserve_default
echo.
echo [OK] User data preserved safely.
echo      Persistent DATA_DIR : %DATA_DIR%
echo      Legacy files (if any) in "%APP_DIR%" were left untouched.
echo      Re-run install.bat anytime to restore Startup integration and launch the server.
set "FINAL_EXIT=0"

:uninstall_done
echo.
echo ========================================
echo Uninstallation complete.
echo ========================================
goto :finish_with_pause

:: -------------------- Helper Subroutines --------------------

:print_usage
echo Usage: uninstall.bat [--help]
echo.
echo Safely uninstalls Command Centre on Windows:
echo   - Verifies Startup VBS ownership before removing CommandCentre.vbs
echo   - Calls lifecycle.py stop-server to stop only verified Command Centre processes
echo   - Preserves persistent DATA_DIR (database, config, backups, logs) by default
echo   - Offers explicit Option [2] wipe requiring exact 'DELETE' confirmation
exit /b 0

:select_python_runners
if defined COMMAND_CENTRE_PYTHON_BIN (
    call :check_py_cand "%COMMAND_CENTRE_PYTHON_BIN%" SYS_PYTHON
)
if not defined SYS_PYTHON call :check_py_launcher -3.13
if not defined SYS_PYTHON call :check_py_launcher -3.12
if not defined SYS_PYTHON call :check_py_launcher -3
if not defined SYS_PYTHON call :check_py_cand python SYS_PYTHON
if not defined SYS_PYTHON call :check_py_cand python3 SYS_PYTHON
if not defined SYS_PYTHON if defined LocalAppData call :check_py_cand "%LocalAppData%\Programs\Python\Python313\python.exe" SYS_PYTHON
if not defined SYS_PYTHON if defined LocalAppData call :check_py_cand "%LocalAppData%\Programs\Python\Python312\python.exe" SYS_PYTHON
if not defined SYS_PYTHON if defined ProgramFiles call :check_py_cand "%ProgramFiles%\Python313\python.exe" SYS_PYTHON
if not defined SYS_PYTHON if defined ProgramFiles call :check_py_cand "%ProgramFiles%\Python312\python.exe" SYS_PYTHON

if exist "%VENV_PYTHON%" (
    set "CC_APP_DIR=%APP_DIR%"
    "%VENV_PYTHON%" -c "import os, sys; sys.path.insert(0, os.environ['CC_APP_DIR']); import lifecycle" >nul 2>&1
    if not errorlevel 1 (
        set "PY_BIN=%VENV_PYTHON%"
        set "HAS_LIFECYCLE=1"
        exit /b 0
    )
)

if defined SYS_PYTHON (
    set "PY_BIN=%SYS_PYTHON%"
    set "HAS_LIFECYCLE=0"
    exit /b 0
)

echo [ERROR] Could not locate a working Python 3 interpreter for safe uninstallation checks. >&2
exit /b 1

:check_py_launcher
where py >nul 2>&1
if errorlevel 1 exit /b 1
set "TMP_PY="
for /f "usebackq delims=" %%p in (`py %~1 -c "import os, sys; sys.exit(0 if sys.version_info >= (3, 8) else 1)" 2^>nul ^&^& py %~1 -c "import sys; print(sys.executable)" 2^>nul`) do set "TMP_PY=%%p"
if defined TMP_PY if exist "%TMP_PY%" set "SYS_PYTHON=%TMP_PY%"
exit /b 0

:check_py_cand
set "RAW_C=%~1"
if not defined RAW_C exit /b 1
set "TMP_PY="
for /f "usebackq delims=" %%p in (`"%RAW_C%" -c "import os, sys; sys.exit(0 if sys.version_info >= (3, 8) else 1)" 2^>nul ^&^& "%RAW_C%" -c "import sys; print(sys.executable)" 2^>nul`) do set "TMP_PY=%%p"
if defined TMP_PY if exist "%TMP_PY%" (
    if /i not "%TMP_PY%"=="%VENV_PYTHON%" set "%~2=%TMP_PY%"
)
exit /b 0

:resolve_data_dir_no_create
if "%HAS_LIFECYCLE%"=="1" (
    for /f "usebackq delims=" %%d in (`"%PY_BIN%" "%APP_DIR%\lifecycle.py" resolve-paths --key DATA_DIR --app-dir "%APP_DIR%"`) do set "DATA_DIR=%%d"
    exit /b 0
)
for /f "usebackq delims=" %%d in (`"%PY_BIN%" -c "import os; o=os.environ.get('COMMAND_CENTRE_DATA_DIR','').strip(); base=os.environ.get('LOCALAPPDATA') or os.path.expanduser('~'); print(os.path.abspath(os.path.expanduser(o) if o else os.path.join(base, 'CommandCentre')))"`) do set "DATA_DIR=%%d"
exit /b 0

:verify_startup_vbs
set "CC_VBS_PATH=%STARTUP_VBS%"
set "CC_APP_DIR=%APP_DIR%"
"%PY_BIN%" -c "import os; s=open(os.environ['CC_SELF_BAT'], encoding='utf-8').read().replace('\r\n','\n'); exec(s.split('# __C3_WIN_UNINSTALL_VERIFY_VBS_START__\n',1)[1].split('# __C3_WIN_UNINSTALL_VERIFY_VBS_END__',1)[0])"
exit /b %errorlevel%

:stop_server_safely
if not "%HAS_LIFECYCLE%"=="1" goto :stop_server_stdlib_fallback
set "STOP_TMP=%TEMP%\cc_stop_%RANDOM%_%RANDOM%.tmp"
"%PY_BIN%" "%APP_DIR%\lifecycle.py" stop-server --port %APP_PORT% --app-dir "%APP_DIR%" > "%STOP_TMP%" 2>&1
set "STOP_RC=%errorlevel%"
if "%STOP_RC%"=="0" (
    for /f "usebackq delims=" %%m in (`"%PY_BIN%" -c "import json, sys; print(json.load(open(sys.argv[1], encoding='utf-8')).get('message','Command Centre server stopped.'))" "%STOP_TMP%" 2^>nul`) do echo [OK] %%m
    del /f /q "%STOP_TMP%" >nul 2>&1
    "%PY_BIN%" "%APP_DIR%\lifecycle.py" status --port %APP_PORT% --app-dir "%APP_DIR%" --data-dir "%DATA_DIR%" >nul 2>&1
    exit /b 0
)
echo [WARN] Did not stop process on port %APP_PORT% because it could not be verified as this Command Centre installation: >&2
for /f "usebackq delims=" %%m in (`"%PY_BIN%" -c "import json, sys; print(json.load(open(sys.argv[1], encoding='utf-8')).get('message','Process identity verification failed.'))" "%STOP_TMP%" 2^>nul`) do echo        %%m >&2
del /f /q "%STOP_TMP%" >nul 2>&1
echo        Unrelated processes are never terminated by this uninstaller. >&2
exit /b 0

:stop_server_stdlib_fallback
set "CC_APP_DIR=%APP_DIR%"
"%PY_BIN%" -c "import os; s=open(os.environ['CC_SELF_BAT'], encoding='utf-8').read().replace('\r\n','\n'); exec(s.split('# __C3_WIN_STDLIB_STOP_START__\n',1)[1].split('# __C3_WIN_STDLIB_STOP_END__',1)[0])"
exit /b 0

:perform_complete_wipe
set "CC_DATA_DIR=%DATA_DIR%"
set "CC_APP_DIR=%APP_DIR%"
:: Prefer external SYS_PYTHON so Windows never holds an open handle lock on .venv\Scripts\python.exe during .venv deletion.
set "WIPE_PY=%PY_BIN%"
set "DEFER_VENV_DEL=1"
if defined SYS_PYTHON (
    set "WIPE_PY=%SYS_PYTHON%"
    set "DEFER_VENV_DEL=0"
)
set "CC_WIPE_VENV=%DEFER_VENV_DEL%"
"%WIPE_PY%" -c "import os; s=open(os.environ['CC_SELF_BAT'], encoding='utf-8').read().replace('\r\n','\n'); exec(s.split('# __C3_WIN_WIPE_START__\n',1)[1].split('# __C3_WIN_WIPE_END__',1)[0])"
if errorlevel 1 exit /b 1

if "%DEFER_VENV_DEL%"=="1" (
    if exist "%VENV_DIR%" (
        "%PY_BIN%" -c "import os, stat, sys; p=sys.argv[1]; st=os.lstat(p); rp=getattr(stat,'FILE_ATTRIBUTE_REPARSE_POINT',0x400); sys.exit(1 if (os.path.islink(p) or (hasattr(st,'st_file_attributes') and (st.st_file_attributes & rp))) else 0)" "%VENV_DIR%"
        if errorlevel 1 (
            echo [ERROR] Refusing to recursively delete symlinked or reparse-point .venv: %VENV_DIR% >&2
            exit /b 1
        )
        rmdir /s /q "%VENV_DIR%"
        if exist "%VENV_DIR%" (
            echo [ERROR] Failed to remove virtual environment "%VENV_DIR%". Close any processes using it and retry. >&2
            exit /b 1
        )
        echo [OK] Deleted: %VENV_DIR%
    )
)
exit /b 0

:finish_with_pause
if "%COMMAND_CENTRE_NO_PAUSE%"=="1" goto :end_no_pause
set "PAUSE_PY=%SYS_PYTHON%"
if not defined PAUSE_PY if defined PY_BIN set "PAUSE_PY=%PY_BIN%"
if not defined PAUSE_PY goto :end_no_pause
"%PAUSE_PY%" -c "import os, sys; sys.exit(0 if (sys.stdin.isatty() and '/c' in os.environ.get('CMDCMDLINE','').lower()) else 1)" >nul 2>&1
if not errorlevel 1 (
    echo.
    pause
)
:end_no_pause
exit /b %FINAL_EXIT%

:: -------------------- Embedded Verified Python Helpers (unreachable by cmd.exe) --------------------

# __C3_WIN_UNINSTALL_VERIFY_VBS_START__
import os
import stat
import sys

vbs_path = os.environ["CC_VBS_PATH"]
app_dir = os.environ["CC_APP_DIR"]
expected_norm = os.path.normcase(os.path.realpath(app_dir))
expected_abs = os.path.normcase(os.path.abspath(app_dir))

if os.path.islink(vbs_path):
    print(f"[ERROR] Startup path is a symbolic link; refusing to remove unverified target: {vbs_path}", file=sys.stderr)
    raise SystemExit(1)

try:
    st = os.lstat(vbs_path)
    if hasattr(st, "st_file_attributes") and (st.st_file_attributes & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)):
        print(f"[ERROR] Startup path is a reparse point; refusing to remove: {vbs_path}", file=sys.stderr)
        raise SystemExit(1)
    with open(vbs_path, "rb") as f:
        raw = f.read()
    text = raw.decode("utf-16") if raw.startswith((b"\xff\xfe", b"\xfe\xff")) else raw.decode("utf-8", errors="replace")
except OSError as exc:
    print(f"[ERROR] Cannot inspect Startup file {vbs_path}: {exc}", file=sys.stderr)
    raise SystemExit(1)

norm_text = os.path.normcase(text).replace("\\", "/")
candidates = {
    expected_norm.replace("\\", "/").rstrip("/"),
    expected_abs.replace("\\", "/").rstrip("/"),
}
has_lifecycle = "lifecycle.py" in norm_text and "start-background" in norm_text
has_dir = any((f'"{c}"' in norm_text) or (f'"{c}/' in norm_text) for c in candidates if c)
if not (has_lifecycle and has_dir):
    print(f"[ERROR] Refusing to remove Startup entry {vbs_path}: does not match installation {app_dir}.", file=sys.stderr)
    raise SystemExit(1)
raise SystemExit(0)
# __C3_WIN_UNINSTALL_VERIFY_VBS_END__

# __C3_WIN_STDLIB_STOP_START__
import os
import subprocess
import sys

app_dir = os.environ["CC_APP_DIR"]
expected_real = os.path.normcase(os.path.realpath(app_dir))
expected_abs = os.path.normcase(os.path.abspath(app_dir))

try:
    proc = subprocess.run(["netstat", "-ano", "-p", "TCP"], capture_output=True, text=True, timeout=5)
except Exception:
    print("[OK] No verified Command Centre listener detected.")
    raise SystemExit(0)

if proc.returncode != 0:
    print("[OK] No verified Command Centre listener detected.")
    raise SystemExit(0)

pids = []
for line in proc.stdout.splitlines():
    parts = line.split()
    if len(parts) < 5 or parts[0].upper() != "TCP":
        continue
    if not parts[1].endswith(":8000"):
        continue
    state = parts[3].upper()
    if state in ("LISTENING", "ABHÖREN", "ECOUTE") or "LISTEN" in state:
        if parts[-1].isdigit():
            pid = int(parts[-1])
            if pid > 0 and pid not in pids:
                pids.append(pid)

if not pids:
    print("[OK] Command Centre server is not running.")
    raise SystemExit(0)

for pid in pids:
    ps_cmd = (
        f"$p = Get-CimInstance Win32_Process -Filter 'ProcessId = {pid}'; "
        "if ($p) { Write-Output $p.CommandLine }"
    )
    try:
        ps = subprocess.run(["powershell", "-NoProfile", "-Command", ps_cmd], capture_output=True, text=True, timeout=5)
        cmd = (ps.stdout or "").strip()
    except Exception:
        cmd = ""
    norm_cmd = os.path.normcase(cmd)
    if "uvicorn" in norm_cmd and "app:app" in norm_cmd and (expected_real in norm_cmd or expected_abs in norm_cmd):
        subprocess.run(["taskkill", "/F", "/PID", str(pid)], capture_output=True, text=True, timeout=5)
        print(f"[OK] Stopped verified Command Centre server (PID {pid}).")
    else:
        print(f"[WARN] Port 8000 listener PID {pid} could not be verified for {app_dir}; leaving it untouched.", file=sys.stderr)
# __C3_WIN_STDLIB_STOP_END__

# __C3_WIN_WIPE_START__
import os
import stat
import sys

data_dir_arg = os.environ.get("CC_DATA_DIR", "")
app_dir_arg = os.environ.get("CC_APP_DIR", "")
defer_venv = os.environ.get("CC_WIPE_VENV", "0") == "1"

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

REPARSE_FLAG = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)


def is_link_or_reparse(path: str) -> bool:
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return False
    except OSError as exc:
        raise ValueError(f"Refusing deletion because safety attributes of '{path}' could not be read: {exc}") from exc
    if stat.S_ISLNK(st.st_mode):
        return True
    attrs = getattr(st, "st_file_attributes", 0)
    return bool(attrs & REPARSE_FLAG)


def norm_key(path: str) -> str:
    return os.path.normcase(os.path.abspath(path))


def _canonical_without_darwin_root_alias(abs_path: str, real_path: str) -> tuple[str, str]:
    na = norm_key(abs_path)
    nr = norm_key(real_path)
    if sys.platform == "darwin":
        for alias, target in (("/var/", "/private/var/"), ("/tmp/", "/private/tmp/"), ("/etc/", "/private/etc/")):
            if na.startswith(alias) and nr.startswith(target):
                na = "/private" + na
                break
    return na, nr


def validate_ancestor_components(abs_path: str) -> None:
    drive, tail = os.path.splitdrive(abs_path)
    cur = (drive + os.sep) if drive else (os.sep if abs_path.startswith(os.sep) else "")
    parts = [p for p in tail.split(os.sep) if p and p != "."]

    if cur:
        if is_link_or_reparse(cur):
            raise ValueError(f"Refusing to delete DATA_DIR under symlinked or reparse-point root: {cur}")

    for part in parts:
        cur = os.path.join(cur, part) if cur else part
        if sys.platform == "darwin" and not drive and cur in ("/var", "/tmp", "/etc"):
            # Standard macOS root OS symlinks (/var -> /private/var, etc.) when testing on macOS;
            # on Windows no path component is ever exempt.
            continue
        if is_link_or_reparse(cur):
            raise ValueError(f"Refusing to delete DATA_DIR with symlink or reparse-point ancestor/target: {cur}")


abs_data = os.path.abspath(data_dir_arg) if data_dir_arg.strip() else ""
real_data = os.path.realpath(abs_data) if abs_data else ""
abs_app = os.path.abspath(app_dir_arg)
real_app = os.path.realpath(abs_app)


def validate_safe_data_dir(raw_path: str, abs_path: str, real_path: str) -> None:
    if not raw_path or not raw_path.strip():
        raise ValueError("Refusing to delete empty DATA_DIR path.")

    # Reject raw traversal surprises before even inspecting filesystem beyond ancestor validation
    validate_ancestor_components(abs_path)

    cmp_abs, cmp_real = _canonical_without_darwin_root_alias(abs_path, real_path)
    if cmp_abs != cmp_real:
        raise ValueError(
            f"Refusing to delete DATA_DIR because canonical path ({real_path}) resolves outside expected location ({abs_path})."
        )

    env_override = os.environ.get("COMMAND_CENTRE_DATA_DIR", "").strip()
    if env_override:
        expected_override_real = os.path.realpath(os.path.abspath(os.path.expanduser(env_override)))
        if norm_key(real_path) != norm_key(expected_override_real):
            raise ValueError(
                f"Refusing to delete DATA_DIR ({real_path}) because it resolves outside permitted COMMAND_CENTRE_DATA_DIR ({expected_override_real})."
            )
    elif os.name == "nt" and os.environ.get("LOCALAPPDATA", "").strip():
        expected_default = os.path.realpath(os.path.abspath(os.path.join(os.environ["LOCALAPPDATA"].strip(), "CommandCentre")))
        if norm_key(real_path) != norm_key(expected_default):
            raise ValueError(
                f"Refusing to delete DATA_DIR ({real_path}) because it resolves outside permitted default location ({expected_default})."
            )

    drive, _ = os.path.splitdrive(abs_path)
    forbidden = {
        norm_key("/"),
        norm_key(os.path.realpath("/")),
        norm_key(abs_app),
        norm_key(real_app),
    }
    if drive:
        forbidden.add(norm_key(drive + os.sep))
    for sys_root in ("C:\\Windows", "C:\\Program Files", "C:\\Program Files (x86)", "C:\\Users", "/Users", "/tmp", "/var", "/private", "/Library", "/System"):
        forbidden.add(norm_key(sys_root))

    protected_parents = []
    for env_key in ("USERPROFILE", "HOME", "LOCALAPPDATA", "APPDATA", "TEMP", "TMP"):
        val = os.environ.get(env_key, "").strip()
        if val:
            ap = os.path.abspath(val)
            rp = os.path.realpath(ap)
            forbidden.add(norm_key(ap))
            forbidden.add(norm_key(rp))
            protected_parents.extend([ap, rp])

    for base_user in (os.environ.get("HOME", ""), os.environ.get("USERPROFILE", "")):
        if base_user.strip():
            for sub in ("Desktop", "Documents", "Downloads"):
                p = os.path.join(base_user.strip(), sub)
                forbidden.add(norm_key(p))
                forbidden.add(norm_key(os.path.realpath(p)))

    if norm_key(abs_path) in forbidden or norm_key(real_path) in forbidden:
        raise ValueError(f"Refusing to delete unsafe protected path: {abs_path} (resolved: {real_path})")

    protected_parents.extend([abs_app, real_app])
    for protected in protected_parents:
        try:
            cp = os.path.commonpath([norm_key(real_path), norm_key(protected)])
            if cp == norm_key(real_path):
                raise ValueError(
                    f"Refusing to delete DATA_DIR ({real_path}) because it contains protected path ({protected})."
                )
        except ValueError as exc:
            if "contains protected path" in str(exc):
                raise


def unlink_link_or_junction(path: str) -> None:
    try:
        os.unlink(path)
    except PermissionError:
        os.rmdir(path)


def safe_rmtree_no_symlinks(root_path: str) -> None:
    if is_link_or_reparse(root_path):
        unlink_link_or_junction(root_path)
        return
    if not os.path.lexists(root_path):
        return
    with os.scandir(root_path) as it:
        for entry in it:
            if is_link_or_reparse(entry.path):
                # Never follow symlinks or NTFS junctions outside the target directory.
                unlink_link_or_junction(entry.path)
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
        if is_link_or_reparse(lp) or not os.path.isdir(lp):
            unlink_link_or_junction(lp)
            removed_targets.append(lp)

env_targets = ["__pycache__"] if defer_venv else ["__pycache__", ".venv"]
for env_sub in env_targets:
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
    for entry in sorted(it, key=lambda e: e.name.lower()):
        if entry.name == ".venv" and defer_venv:
            continue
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
# __C3_WIN_WIPE_END__
