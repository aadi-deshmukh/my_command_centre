@echo off
setlocal DisableDelayedExpansion

:: Command Centre — Windows Installer & Updater
:: Relies on lifecycle.py for DATA_DIR resolution, process identity checks,
:: Startup VBS generation, background startup, and HTTP readiness verification.

set "RAW_SCRIPT_DIR=%~dp0"
if "%RAW_SCRIPT_DIR:~-1%"=="\" (
    set "APP_DIR=%RAW_SCRIPT_DIR:~0,-1%"
) else (
    set "APP_DIR=%RAW_SCRIPT_DIR%"
)
set "CC_SELF_BAT=%~f0"
set "APP_PORT=8000"
set "APP_URL=http://127.0.0.1:8000/"
set "READY_TIMEOUT=20"
if defined COMMAND_CENTRE_READY_TIMEOUT set "READY_TIMEOUT=%COMMAND_CENTRE_READY_TIMEOUT%"
set "ROLLBACK_READY_TIMEOUT=%READY_TIMEOUT%"
if defined COMMAND_CENTRE_ROLLBACK_READY_TIMEOUT set "ROLLBACK_READY_TIMEOUT=%COMMAND_CENTRE_ROLLBACK_READY_TIMEOUT%"

:: Parse CLI arguments without changing caller working directory.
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
if not exist "%APP_DIR%\app.py" goto :missing_repo_file
if not exist "%APP_DIR%\database.py" goto :missing_repo_file
if not exist "%APP_DIR%\lifecycle.py" goto :missing_repo_file
if not exist "%APP_DIR%\requirements.txt" goto :missing_repo_file
goto :repo_files_ok

:missing_repo_file
echo [ERROR] Required Command Centre application files were not found in: "%APP_DIR%" >&2
echo         Please run this installer from the Command Centre folder. >&2
set "FINAL_EXIT=1"
goto :finish_with_pause

:repo_files_ok
set "VENV_DIR=%APP_DIR%\.venv"
set "VENV_PYTHON=%VENV_DIR%\Scripts\python.exe"
set "VENV_PYTHONW=%VENV_DIR%\Scripts\pythonw.exe"
set "SYS_PYTHON="
set "DATA_DIR="
set "LOG_DIR="
set "CONFIG_FILE="
set "DISPLAY_NAME="
set "VBS_BACKUP_DIR="
set "VBS_BACKUP_FILE="
set "HAS_PREVIOUS_VBS=0"
set "VBS_WRITTEN_BY_RUN=0"

if not defined APPDATA (
    echo [ERROR] APPDATA environment variable is not set; cannot locate user Startup folder. >&2
    set "FINAL_EXIT=1"
    goto :finish_with_pause
)
set "STARTUP_DIR=%APPDATA%\Microsoft\Windows\Start Menu\Programs\Startup"
set "STARTUP_VBS=%STARTUP_DIR%\CommandCentre.vbs"

echo ========================================
echo      Command Centre Setup (Windows)
echo ========================================
echo Application directory: %APP_DIR%
echo.

:: 1. Locate and validate Python 3.12+
call :find_python312
if errorlevel 1 (
    set "FINAL_EXIT=1"
    goto :finish_with_pause
)
echo [OK] Using Python interpreter: %SYS_PYTHON%

:: 2. Early preflight before modifying .venv, config, or Startup entry
call :verify_existing_vbs_for_install
if errorlevel 1 (
    set "FINAL_EXIT=1"
    goto :finish_with_pause
)

if exist "%VENV_PYTHON%" (
    set "CC_APP_DIR=%APP_DIR%"
    "%VENV_PYTHON%" -c "import os, sys; sys.path.insert(0, os.environ['CC_APP_DIR']); import lifecycle; raise SystemExit(0 if sys.version_info >= (3, 12) else 1)" >nul 2>&1
    if not errorlevel 1 (
        call :run_check_port 1
        if errorlevel 1 (
            set "FINAL_EXIT=1"
            goto :finish_with_pause
        )
        goto :setup_venv
    )
)

call :preflight_port_stdlib
if errorlevel 1 (
    set "FINAL_EXIT=1"
    goto :finish_with_pause
)

:: 3. Virtual environment setup & exact pinned dependencies
:setup_venv
"%SYS_PYTHON%" -c "import os, sys; p=sys.argv[1]; sys.exit(1 if os.path.islink(p) else 0)" "%VENV_DIR%" >nul 2>&1
if errorlevel 1 (
    echo [ERROR] "%VENV_DIR%" is a symbolic link or reparse point; refusing to overwrite. >&2
    set "FINAL_EXIT=1"
    goto :finish_with_pause
)

if exist "%VENV_DIR%" (
    if exist "%VENV_PYTHON%" (
        if exist "%VENV_PYTHONW%" (
            "%VENV_PYTHON%" -c "import sys, venv; raise SystemExit(0 if sys.version_info >= (3, 12) else 1)" >nul 2>&1
            if not errorlevel 1 (
                echo [OK] Existing Python 3.12+ virtual environment is valid; keeping it.
                goto :install_deps
            )
        )
    )
    echo Existing .venv is invalid or uses an unsupported Python version; recreating...
    rmdir /s /q "%VENV_DIR%"
    if exist "%VENV_DIR%" (
        echo [ERROR] Could not remove invalid virtual environment at "%VENV_DIR%". >&2
        echo         Ensure no process is using files inside .venv and try again. >&2
        set "FINAL_EXIT=1"
        goto :finish_with_pause
    )
    "%SYS_PYTHON%" -m venv "%VENV_DIR%"
    if errorlevel 1 goto :venv_create_failed
) else (
    echo Creating virtual environment...
    "%SYS_PYTHON%" -m venv "%VENV_DIR%"
    if errorlevel 1 goto :venv_create_failed
)

if not exist "%VENV_PYTHON%" goto :venv_create_failed
if not exist "%VENV_PYTHONW%" goto :venv_create_failed
goto :install_deps

:venv_create_failed
echo [ERROR] Failed to create Python virtual environment in "%VENV_DIR%". >&2
set "FINAL_EXIT=1"
goto :finish_with_pause

:install_deps
echo Installing pinned dependencies from requirements.txt...
"%VENV_PYTHON%" -m pip install --quiet -r "%APP_DIR%\requirements.txt"
if errorlevel 1 (
    echo [ERROR] Failed to install Python dependencies from "%APP_DIR%\requirements.txt". >&2
    echo         Check your Python/pip environment or network connection and re-run. >&2
    set "FINAL_EXIT=1"
    goto :finish_with_pause
)

set "CC_APP_DIR=%APP_DIR%"
"%VENV_PYTHON%" -c "import os, sys; sys.path.insert(0, os.environ['CC_APP_DIR']); import fastapi, uvicorn, aiosqlite, lifecycle, database, app" >nul 2>&1
if errorlevel 1 (
    echo [ERROR] Required application modules failed to import inside "%VENV_DIR%". >&2
    set "FINAL_EXIT=1"
    goto :finish_with_pause
)
echo [OK] Python environment and dependencies verified.

:: Authoritative port preflight once lifecycle.py is runnable in .venv
call :run_check_port 1
if errorlevel 1 (
    set "FINAL_EXIT=1"
    goto :finish_with_pause
)

:: 4. Resolve persistent DATA_DIR and configure application title safely
for /f "usebackq delims=" %%i in (`"%VENV_PYTHON%" "%APP_DIR%\lifecycle.py" resolve-paths --ensure-dirs --key DATA_DIR --app-dir "%APP_DIR%"`) do set "DATA_DIR=%%i"
for /f "usebackq delims=" %%i in (`"%VENV_PYTHON%" "%APP_DIR%\lifecycle.py" resolve-paths --key LOG_DIR --app-dir "%APP_DIR%"`) do set "LOG_DIR=%%i"
for /f "usebackq delims=" %%i in (`"%VENV_PYTHON%" "%APP_DIR%\lifecycle.py" resolve-paths --key CONFIG_FILE --app-dir "%APP_DIR%"`) do set "CONFIG_FILE=%%i"

if not defined DATA_DIR (
    echo [ERROR] Failed to resolve persistent DATA_DIR via lifecycle.py. >&2
    set "FINAL_EXIT=1"
    goto :finish_with_pause
)
echo [OK] Persistent user data directory: %DATA_DIR%

"%VENV_PYTHON%" "%APP_DIR%\lifecycle.py" get-app-name --if-configured --app-dir "%APP_DIR%" >nul 2>&1
if errorlevel 1 goto :prompt_first_time_name
set "EXISTING_NAME="
for /f "usebackq delims=" %%i in (`"%VENV_PYTHON%" "%APP_DIR%\lifecycle.py" get-app-name --if-configured --app-dir "%APP_DIR%" 2^>nul`) do set "EXISTING_NAME=%%i"
if not defined EXISTING_NAME goto :prompt_first_time_name
"%VENV_PYTHON%" "%APP_DIR%\lifecycle.py" set-app-name "%EXISTING_NAME%" --app-dir "%APP_DIR%" >nul
if errorlevel 1 (
    echo [ERROR] Failed to preserve existing configuration in "%CONFIG_FILE%". >&2
    set "FINAL_EXIT=1"
    goto :finish_with_pause
)
for /f "usebackq delims=" %%i in (`"%VENV_PYTHON%" "%APP_DIR%\lifecycle.py" get-app-name --app-dir "%APP_DIR%"`) do set "DISPLAY_NAME=%%i"
echo [OK] Preserved existing application configuration in "%CONFIG_FILE%".
goto :configure_startup

:prompt_first_time_name

set "USER_INPUT_NAME="
set "USER_INPUT_TITLE="
if not "%COMMAND_CENTRE_NONINTERACTIVE%"=="1" (
    set /p USER_INPUT_NAME="Enter your name (press Enter for 'My'): "
    set /p USER_INPUT_TITLE="What do you want to call this app? (press Enter for 'Command Centre'): "
)
set "CC_RAW_NAME=%USER_INPUT_NAME%"
set "CC_RAW_TITLE=%USER_INPUT_TITLE%"
set "CANDIDATE_NAME="
for /f "usebackq delims=" %%i in (`"%VENV_PYTHON%" -c "import os; n=os.environ.get('CC_RAW_NAME','').replace(chr(13),'').replace(chr(10),'').strip(); t=os.environ.get('CC_RAW_TITLE','').replace(chr(13),'').replace(chr(10),'').strip() or 'Command Centre'; print((n + chr(39) + 's ' if n else 'My ') + t)"`) do set "CANDIDATE_NAME=%%i"
if not defined CANDIDATE_NAME set "CANDIDATE_NAME=My Command Centre"
"%VENV_PYTHON%" "%APP_DIR%\lifecycle.py" set-app-name "%CANDIDATE_NAME%" --app-dir "%APP_DIR%" >nul
if errorlevel 1 (
    echo [ERROR] Failed to save initial application configuration in "%CONFIG_FILE%". >&2
    set "FINAL_EXIT=1"
    goto :finish_with_pause
)
for /f "usebackq delims=" %%i in (`"%VENV_PYTHON%" "%APP_DIR%\lifecycle.py" get-app-name --app-dir "%APP_DIR%"`) do set "DISPLAY_NAME=%%i"
echo [OK] Saved initial application configuration in %CONFIG_FILE%.

:: 5. Safely stop existing verified server, update Startup VBS, start background service
:configure_startup
echo.
echo Configuring Windows Startup integration and background server...

if "%HAS_PREVIOUS_VBS%"=="1" (
    call :backup_existing_vbs
    if errorlevel 1 (
        set "FINAL_EXIT=1"
        goto :finish_with_pause
    )
)

"%VENV_PYTHON%" "%APP_DIR%\lifecycle.py" stop-server --port %APP_PORT% --app-dir "%APP_DIR%"
if errorlevel 1 (
    echo [ERROR] Refusing to continue because an existing listener on port %APP_PORT% could not be stopped safely. >&2
    call :cleanup_vbs_backup_if_unchanged
    set "FINAL_EXIT=1"
    goto :finish_with_pause
)

:: Allow brief socket teardown before confirming port 8000 is free.
set "PORT_POLL_COUNT=0"
:wait_port_free_loop
"%VENV_PYTHON%" "%APP_DIR%\lifecycle.py" check-port --port %APP_PORT% --app-dir "%APP_DIR%" >nul 2>&1
if not errorlevel 1 goto :port_confirmed_free
set /a PORT_POLL_COUNT+=1
if %PORT_POLL_COUNT% GEQ 10 goto :port_still_occupied
"%VENV_PYTHON%" -c "import time; time.sleep(0.2)"
goto :wait_port_free_loop

:port_still_occupied
call :run_check_port 0
call :cleanup_vbs_backup_if_unchanged
set "FINAL_EXIT=1"
goto :finish_with_pause

:port_confirmed_free
"%VENV_PYTHON%" "%APP_DIR%\lifecycle.py" write-windows-startup-vbs --output "%STARTUP_VBS%" --app-dir "%APP_DIR%" --data-dir "%DATA_DIR%" >nul
if errorlevel 1 (
    echo [ERROR] Failed to write Startup launcher at "%STARTUP_VBS%". >&2
    call :rollback_failed_start
    set "FINAL_EXIT=1"
    goto :finish_with_pause
)
set "VBS_WRITTEN_BY_RUN=1"
echo [OK] Installed Startup entry: %STARTUP_VBS%

"%VENV_PYTHON%" "%APP_DIR%\lifecycle.py" start-background --port %APP_PORT% --app-dir "%APP_DIR%" --data-dir "%DATA_DIR%"
if errorlevel 1 (
    echo [ERROR] Failed to start Command Centre background server. >&2
    call :rollback_failed_start
    set "FINAL_EXIT=1"
    goto :finish_with_pause
)

"%VENV_PYTHON%" "%APP_DIR%\lifecycle.py" status --port %APP_PORT% --app-dir "%APP_DIR%" --data-dir "%DATA_DIR%" >nul
if errorlevel 1 (
    echo [ERROR] Background server process did not remain healthy after launch. >&2
    call :rollback_failed_start
    set "FINAL_EXIT=1"
    goto :finish_with_pause
)

:: 6. Wait for genuine HTTP 200 readiness before opening the browser
echo Waiting for Command Centre to respond at %APP_URL%...
"%VENV_PYTHON%" "%APP_DIR%\lifecycle.py" wait-ready --url "%APP_URL%" --timeout %READY_TIMEOUT%
if errorlevel 1 (
    echo [ERROR] Command Centre failed HTTP readiness check at %APP_URL%. >&2
    call :rollback_failed_start
    set "FINAL_EXIT=1"
    goto :finish_with_pause
)

call :cleanup_vbs_backup_force

echo.
echo ========================================
echo  Setup complete! Command Centre is ready
echo ========================================
echo Display name      : %DISPLAY_NAME%
echo Application dir   : %APP_DIR%
echo Persistent data   : %DATA_DIR%
echo Logs directory    : %LOG_DIR%
echo Startup entry     : %STARTUP_VBS%
echo Web address       : %APP_URL%
echo.

start "" "%APP_URL%" >nul 2>&1
set "FINAL_EXIT=0"
goto :finish_with_pause

:: -------------------- Helper Subroutines --------------------

:print_usage
echo Usage: install.bat [--help]
echo.
echo Installs or repairs Command Centre on Windows:
echo   - Validates Python 3.12+ and sets up .venv with pinned dependencies
echo   - Preserves existing DATA_DIR configuration (or prompts once on first install)
echo   - Installs a windowless per-user Startup folder entry via lifecycle.py
echo   - Starts the background server and waits for HTTP 200 readiness before opening browser
exit /b 0

:find_python312
if defined COMMAND_CENTRE_PYTHON_BIN (
    call :try_python_candidate "%COMMAND_CENTRE_PYTHON_BIN%"
    if not errorlevel 1 exit /b 0
    echo [ERROR] Configured Python interpreter (%COMMAND_CENTRE_PYTHON_BIN%) is missing, lacks venv, or is older than Python 3.12. >&2
    exit /b 1
)

call :try_py_launcher -3.13
if not errorlevel 1 exit /b 0
call :try_py_launcher -3.12
if not errorlevel 1 exit /b 0
call :try_py_launcher -3
if not errorlevel 1 exit /b 0
call :try_python_candidate python
if not errorlevel 1 exit /b 0
call :try_python_candidate python3
if not errorlevel 1 exit /b 0
if defined LocalAppData (
    call :try_python_candidate "%LocalAppData%\Programs\Python\Python313\python.exe"
    if not errorlevel 1 exit /b 0
    call :try_python_candidate "%LocalAppData%\Programs\Python\Python312\python.exe"
    if not errorlevel 1 exit /b 0
)
if defined ProgramFiles (
    call :try_python_candidate "%ProgramFiles%\Python313\python.exe"
    if not errorlevel 1 exit /b 0
    call :try_python_candidate "%ProgramFiles%\Python312\python.exe"
    if not errorlevel 1 exit /b 0
)

echo [ERROR] Python 3.12 or newer (with standard library venv) is required. >&2
echo         Install Python 3.12+ from https://www.python.org/downloads/windows/ and select "Add python.exe to PATH", then re-run. >&2
exit /b 1

:try_py_launcher
where py >nul 2>&1
if errorlevel 1 exit /b 1
set "CAND_EXE="
for /f "usebackq delims=" %%p in (`py %~1 -c "import sys, venv; raise SystemExit(0 if sys.version_info >= (3, 12) else 1); " 2^>nul ^&^& py %~1 -c "import sys; print(sys.executable)" 2^>nul`) do set "CAND_EXE=%%p"
if not defined CAND_EXE exit /b 1
if not exist "%CAND_EXE%" exit /b 1
set "SYS_PYTHON=%CAND_EXE%"
exit /b 0

:try_python_candidate
set "RAW_CAND=%~1"
if not defined RAW_CAND exit /b 1
set "CAND_EXE="
for /f "usebackq delims=" %%p in (`"%RAW_CAND%" -c "import sys, venv; sys.exit(0 if sys.version_info >= (3, 12) else 1)" 2^>nul ^&^& "%RAW_CAND%" -c "import sys; print(sys.executable)" 2^>nul`) do set "CAND_EXE=%%p"
if not defined CAND_EXE exit /b 1
if not exist "%CAND_EXE%" exit /b 1
set "SYS_PYTHON=%CAND_EXE%"
exit /b 0

:run_check_port
set "ALLOW_ARG="
if "%~1"=="1" set "ALLOW_ARG=--allow-self"
set "PORT_TMP=%TEMP%\cc_port_%RANDOM%_%RANDOM%.tmp"
"%VENV_PYTHON%" "%APP_DIR%\lifecycle.py" check-port --port %APP_PORT% %ALLOW_ARG% --app-dir "%APP_DIR%" > "%PORT_TMP%" 2>&1
set "CHECK_RC=%errorlevel%"
if not "%CHECK_RC%"=="0" (
    echo [ERROR] Port %APP_PORT% preflight check failed. >&2
    for /f "usebackq delims=" %%d in (`"%SYS_PYTHON%" -c "import json, sys; d=json.load(open(sys.argv[1], encoding='utf-8')); print(d.get('message','Port check failed')); [print('Active listener: ' + c) for c in (d.get('conflicting_commands') or [])]" "%PORT_TMP%" 2^>nul`) do echo         %%d >&2
    del /f /q "%PORT_TMP%" >nul 2>&1
    echo         Command Centre requires exclusive use of 127.0.0.1:%APP_PORT%. >&2
    exit /b 1
)
del /f /q "%PORT_TMP%" >nul 2>&1
exit /b 0

:preflight_port_stdlib
"%SYS_PYTHON%" -c "import os; s=open(os.environ['CC_SELF_BAT'], encoding='utf-8').read().replace('\r\n','\n'); exec(s.split('# __C3_WIN_PREFLIGHT_PORT_START__\n',1)[1].split('# __C3_WIN_PREFLIGHT_PORT_END__',1)[0])"
exit /b %errorlevel%

:verify_existing_vbs_for_install
set "HAS_PREVIOUS_VBS=0"
if not exist "%STARTUP_VBS%" exit /b 0
set "CC_VBS_PATH=%STARTUP_VBS%"
set "CC_APP_DIR=%APP_DIR%"
"%SYS_PYTHON%" -c "import os; s=open(os.environ['CC_SELF_BAT'], encoding='utf-8').read().replace('\r\n','\n'); exec(s.split('# __C3_WIN_VERIFY_VBS_START__\n',1)[1].split('# __C3_WIN_VERIFY_VBS_END__',1)[0])"
if errorlevel 1 exit /b 1
set "HAS_PREVIOUS_VBS=1"
exit /b 0

:backup_existing_vbs
set "CC_VBS_PATH=%STARTUP_VBS%"
set "CC_APP_DIR=%APP_DIR%"
set "VBS_BACKUP_DIR="
for /f "usebackq delims=" %%b in (`"%VENV_PYTHON%" -c "import os; s=open(os.environ['CC_SELF_BAT'], encoding='utf-8').read().replace('\r\n','\n'); exec(s.split('# __C3_WIN_BACKUP_VBS_START__\n',1)[1].split('# __C3_WIN_BACKUP_VBS_END__',1)[0])"`) do set "VBS_BACKUP_DIR=%%b"
if not defined VBS_BACKUP_DIR exit /b 1
set "VBS_BACKUP_FILE=%VBS_BACKUP_DIR%\CommandCentre.vbs"
if not exist "%VBS_BACKUP_FILE%" exit /b 1
exit /b 0

:cleanup_vbs_backup_if_unchanged
if not defined VBS_BACKUP_DIR exit /b 0
if not exist "%VBS_BACKUP_DIR%" exit /b 0
if not "%VBS_WRITTEN_BY_RUN%"=="0" exit /b 0
if not exist "%STARTUP_VBS%" exit /b 0
if not exist "%VBS_BACKUP_FILE%" exit /b 0
"%VENV_PYTHON%" -c "import os, sys; a=open(sys.argv[1],'rb').read(); b=open(sys.argv[2],'rb').read(); sys.exit(0 if (not os.path.islink(sys.argv[1]) and a==b) else 1)" "%STARTUP_VBS%" "%VBS_BACKUP_FILE%" >nul 2>&1
if errorlevel 1 (
    echo [WARN] Existing Startup entry changed unexpectedly; keeping backup at: "%VBS_BACKUP_FILE%" >&2
    exit /b 0
)
rmdir /s /q "%VBS_BACKUP_DIR%" >nul 2>&1
set "VBS_BACKUP_DIR="
set "VBS_BACKUP_FILE="
exit /b 0

:cleanup_vbs_backup_force
if not defined VBS_BACKUP_DIR exit /b 0
if exist "%VBS_BACKUP_DIR%" rmdir /s /q "%VBS_BACKUP_DIR%" >nul 2>&1
set "VBS_BACKUP_DIR="
set "VBS_BACKUP_FILE="
exit /b 0

:rollback_failed_start
echo. >&2
echo [ERROR] Startup or readiness failed; rolling back incomplete registration... >&2
"%VENV_PYTHON%" "%APP_DIR%\lifecycle.py" stop-server --port %APP_PORT% --app-dir "%APP_DIR%" >nul 2>&1
if not "%HAS_PREVIOUS_VBS%"=="1" goto :rollback_first_install
if not defined VBS_BACKUP_FILE goto :rollback_logs
if not exist "%VBS_BACKUP_FILE%" goto :rollback_logs

set "CC_VBS_PATH=%STARTUP_VBS%"
set "CC_VBS_BACKUP=%VBS_BACKUP_FILE%"
set "CC_VBS_BACKUP_DIR=%VBS_BACKUP_DIR%"
"%VENV_PYTHON%" -c "import os; s=open(os.environ['CC_SELF_BAT'], encoding='utf-8').read().replace('\r\n','\n'); exec(s.split('# __C3_WIN_RESTORE_VBS_START__\n',1)[1].split('# __C3_WIN_RESTORE_VBS_END__',1)[0])"
if errorlevel 1 (
    echo [ROLLBACK ERROR] Failed to restore or verify Startup entry at "%STARTUP_VBS%". >&2
    echo [ROLLBACK ERROR] Original Startup backup preserved at: "%VBS_BACKUP_FILE%" >&2
    goto :rollback_logs
)
echo [ROLLBACK] Restored and verified previous Startup entry at: "%STARTUP_VBS%" >&2
call :cleanup_vbs_backup_force

"%VENV_PYTHON%" "%APP_DIR%\lifecycle.py" check-port --port %APP_PORT% --app-dir "%APP_DIR%" >nul 2>&1
if errorlevel 1 (
    echo [ROLLBACK WARN] Startup entry restored, but port %APP_PORT% is occupied; skipping automatic server restart. >&2
    goto :rollback_logs
)
"%VENV_PYTHON%" "%APP_DIR%\lifecycle.py" start-background --port %APP_PORT% --app-dir "%APP_DIR%" --data-dir "%DATA_DIR%" >nul 2>&1
if errorlevel 1 (
    echo [ROLLBACK WARN] Startup entry restored on disk, but automatic background restart did not succeed. >&2
    goto :rollback_logs
)
"%VENV_PYTHON%" "%APP_DIR%\lifecycle.py" wait-ready --url "%APP_URL%" --timeout %ROLLBACK_READY_TIMEOUT% >nul 2>&1
if errorlevel 1 (
    echo [ROLLBACK WARN] Startup entry restored and server started, but readiness check did not pass within %ROLLBACK_READY_TIMEOUT%s. >&2
) else (
    echo [ROLLBACK] Previous installation restarted and responded HTTP 200 at %APP_URL%. >&2
)
goto :rollback_logs

:rollback_first_install
if "%VBS_WRITTEN_BY_RUN%"=="1" (
    if exist "%STARTUP_VBS%" (
        del /f /q "%STARTUP_VBS%" >nul 2>&1
        echo [ROLLBACK] Removed newly generated Startup entry: "%STARTUP_VBS%" >&2
    )
)

:rollback_logs
if defined LOG_DIR (
    call :print_log_tail "%LOG_DIR%\commandcentre_err.log" "stderr log"
    call :print_log_tail "%LOG_DIR%\commandcentre.log" "stdout log"
    call :print_log_tail "%LOG_DIR%\app.log" "application log"
)
if defined DATA_DIR (
    echo         Your user database and configuration in "%DATA_DIR%" were left untouched. >&2
)
exit /b 0

:print_log_tail
if not exist "%~1" (
    echo         Log path: %~1 >&2
    exit /b 0
)
set "CC_LOG_P=%~1"
echo         --- Last lines of %~2: %~1 --- >&2
"%VENV_PYTHON%" -c "import os; lines=open(os.environ['CC_LOG_P'], encoding='utf-8', errors='replace').read().splitlines()[-15:]; [print('        ' + l) for l in lines]" 2>nul
exit /b 0

:finish_with_pause
if "%COMMAND_CENTRE_NO_PAUSE%"=="1" goto :end_no_pause
set "PAUSE_PY=%SYS_PYTHON%"
if not defined PAUSE_PY if defined VENV_PYTHON if exist "%VENV_PYTHON%" set "PAUSE_PY=%VENV_PYTHON%"
if not defined PAUSE_PY goto :end_no_pause
"%PAUSE_PY%" -c "import os, sys; sys.exit(0 if (sys.stdin.isatty() and '/c' in os.environ.get('CMDCMDLINE','').lower()) else 1)" >nul 2>&1
if not errorlevel 1 (
    echo.
    pause
)
:end_no_pause
exit /b %FINAL_EXIT%

:: -------------------- Embedded Verified Python Helpers (unreachable by cmd.exe) --------------------

# __C3_WIN_VERIFY_VBS_START__
import os
import stat
import sys

vbs_path = os.environ["CC_VBS_PATH"]
if os.path.islink(vbs_path):
    print(f"[ERROR] Existing Startup path is a symbolic link; refusing to overwrite: {vbs_path}", file=sys.stderr)
    raise SystemExit(1)
try:
    st = os.lstat(vbs_path)
    if hasattr(st, "st_file_attributes") and (st.st_file_attributes & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)):
        print(f"[ERROR] Existing Startup path is a reparse point; refusing to overwrite: {vbs_path}", file=sys.stderr)
        raise SystemExit(1)
    with open(vbs_path, "rb") as f:
        raw = f.read()
    text = raw.decode("utf-16") if raw.startswith((b"\xff\xfe", b"\xfe\xff")) else raw.decode("utf-8", errors="replace")
except OSError as exc:
    print(f"[ERROR] Cannot inspect existing Startup entry {vbs_path}: {exc}", file=sys.stderr)
    raise SystemExit(1)

if "lifecycle.py" not in text or "start-background" not in text:
    print(f"[ERROR] Refusing to overwrite unrecognized Startup file: {vbs_path}", file=sys.stderr)
    raise SystemExit(1)
raise SystemExit(0)
# __C3_WIN_VERIFY_VBS_END__

# __C3_WIN_PREFLIGHT_PORT_START__
import re
import subprocess
import sys

try:
    proc = subprocess.run(["netstat", "-ano", "-p", "TCP"], capture_output=True, text=True, timeout=5)
except Exception:
    raise SystemExit(0)

if proc.returncode != 0:
    raise SystemExit(0)

pids = []
for line in proc.stdout.splitlines():
    parts = line.split()
    if len(parts) < 5 or parts[0].upper() != "TCP":
        continue
    local_addr = parts[1]
    if not local_addr.endswith(":8000"):
        continue
    state = parts[3].upper()
    if state in ("LISTENING", "ABHÖREN", "ECOUTE") or "LISTEN" in state:
        if parts[-1].isdigit():
            pid = int(parts[-1])
            if pid > 0 and pid not in pids:
                pids.append(pid)

if not pids:
    raise SystemExit(0)

unrelated = []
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
    if "uvicorn" in cmd and "app:app" in cmd:
        raise SystemExit(0)
    unrelated.append(f"PID {pid}: {cmd or '<unknown process>'}")

print("[ERROR] Port 8000 is already occupied by another process:", file=sys.stderr)
for item in unrelated:
    print(f"        - {item}", file=sys.stderr)
print("        Command Centre requires exclusive use of 127.0.0.1:8000.", file=sys.stderr)
raise SystemExit(1)
# __C3_WIN_PREFLIGHT_PORT_END__

# __C3_WIN_BACKUP_VBS_START__
import hashlib
import json
import os
import stat
import sys
import tempfile

src_path = os.environ["CC_VBS_PATH"]
reparse_flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
if os.path.islink(src_path):
    print("[ERROR] Refusing to back up symlinked Startup entry.", file=sys.stderr)
    raise SystemExit(1)

st = os.lstat(src_path)
if hasattr(st, "st_file_attributes") and (st.st_file_attributes & reparse_flag):
    print("[ERROR] Refusing to back up reparse-point Startup entry.", file=sys.stderr)
    raise SystemExit(1)

with open(src_path, "rb") as f:
    raw = f.read()

text = raw.decode("utf-16") if raw.startswith((b"\xff\xfe", b"\xfe\xff")) else raw.decode("utf-8", errors="replace")
if "lifecycle.py" not in text or "start-background" not in text:
    print("[ERROR] Startup entry does not belong to Command Centre; refusing backup.", file=sys.stderr)
    raise SystemExit(1)

backup_dir = tempfile.mkdtemp(prefix="commandcentre_vbs_backup_")
try:
    os.chmod(backup_dir, 0o700)
except OSError:
    pass

dst_path = os.path.join(backup_dir, "CommandCentre.vbs")
with open(dst_path, "wb") as bf:
    bf.write(raw)
    bf.flush()
    os.fsync(bf.fileno())

meta = {
    "mode": stat.S_IMODE(st.st_mode),
    "file_attributes": int(getattr(st, "st_file_attributes", 0)),
    "sha256": hashlib.sha256(raw).hexdigest(),
}
meta_path = os.path.join(backup_dir, "meta.json")
with open(meta_path, "w", encoding="utf-8") as mf:
    json.dump(meta, mf)
    mf.flush()
    os.fsync(mf.fileno())

with open(dst_path, "rb") as vf:
    if vf.read() != raw:
        print("[ERROR] Backup byte verification failed.", file=sys.stderr)
        raise SystemExit(1)

print(backup_dir)
# __C3_WIN_BACKUP_VBS_END__

# __C3_WIN_RESTORE_VBS_START__
import ctypes
import hashlib
import json
import os
import stat
import sys
import uuid

dest_path = os.environ["CC_VBS_PATH"]
backup_file = os.environ["CC_VBS_BACKUP"]
backup_dir = os.environ.get("CC_VBS_BACKUP_DIR") or os.path.dirname(backup_file)
meta_path = os.path.join(backup_dir, "meta.json")
reparse_flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)

with open(backup_file, "rb") as bf:
    expected_bytes = bf.read()

expected_mode = None
expected_attrs = 0
if os.path.exists(meta_path):
    with open(meta_path, "r", encoding="utf-8") as mf:
        meta = json.load(mf)
    if meta.get("sha256") and hashlib.sha256(expected_bytes).hexdigest() != meta["sha256"]:
        print("[ROLLBACK ERROR] Startup backup checksum mismatch.", file=sys.stderr)
        raise SystemExit(1)
    expected_mode = meta.get("mode")
    expected_attrs = int(meta.get("file_attributes", 0))

parent_dir = os.path.dirname(os.path.abspath(dest_path))
if os.path.islink(parent_dir) or os.path.islink(dest_path):
    print("[ROLLBACK ERROR] Refusing restore into symbolic link path.", file=sys.stderr)
    raise SystemExit(1)

if os.path.lexists(dest_path):
    try:
        os.chmod(dest_path, 0o600)
        if os.name == "nt":
            ctypes.windll.kernel32.SetFileAttributesW(dest_path, 0x80)  # FILE_ATTRIBUTE_NORMAL
    except OSError:
        pass

staging = os.path.join(parent_dir, f".restore.{os.getpid()}.{uuid.uuid4().hex[:8]}.vbs")
try:
    with open(staging, "wb") as sf:
        sf.write(expected_bytes)
        sf.flush()
        os.fsync(sf.fileno())
    if expected_mode is not None:
        os.chmod(staging, int(expected_mode))
    os.replace(staging, dest_path)
    if expected_mode is not None:
        os.chmod(dest_path, int(expected_mode))
    if os.name == "nt" and expected_attrs:
        ctypes.windll.kernel32.SetFileAttributesW(dest_path, expected_attrs)
except Exception as exc:
    if os.path.lexists(staging):
        try:
            os.unlink(staging)
        except OSError:
            pass
    print(f"[ROLLBACK ERROR] Atomic VBS restore failed: {exc}", file=sys.stderr)
    raise SystemExit(1)

try:
    st_out = os.lstat(dest_path)
    if os.path.islink(dest_path) or (hasattr(st_out, "st_file_attributes") and (st_out.st_file_attributes & reparse_flag)):
        print("[ROLLBACK ERROR] Restored target became a link/reparse point.", file=sys.stderr)
        raise SystemExit(1)
    with open(dest_path, "rb") as df:
        if df.read() != expected_bytes:
            print("[ROLLBACK ERROR] Restored VBS byte verification failed.", file=sys.stderr)
            raise SystemExit(1)
except OSError as exc:
    print(f"[ROLLBACK ERROR] Could not verify restored VBS: {exc}", file=sys.stderr)
    raise SystemExit(1)
# __C3_WIN_RESTORE_VBS_END__
