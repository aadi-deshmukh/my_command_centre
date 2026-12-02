# My Command Centre

A lightweight, local-first personal task manager and rich-text scratchpad for macOS, Windows, and Linux.

My Command Centre combines a priority-tiered directive list with an autosaving rich-text scratchpad in a local web workspace served at `http://127.0.0.1:8000/` (`http://localhost:8000`). Persistent user data is stored outside the application source folder in a per-user `DATA_DIR`, and per-user installers allow Command Centre to run cleanly in the background without requiring administrator privileges or keeping a terminal window open.

## Features

- **Executive Directive Deck** — Organise tasks by High, Medium, and Low priority using colour-coded tiers, chronological due-date ordering, and category tags.
- **Rich-Text Scratchpad** — Capture ideas, notes, and working documents in an integrated editor with autosave, multi-level lists, and code blocks.
- **Personalised Branding** — Set your preferred workspace title during initial setup, or rename it directly from the homepage at any time.
- **End-of-Day Audit** — Generate a summary of tasks completed that day, clear completed directives from the active list, and surface tasks due tomorrow.
- **Centralised Local-First Persistence (`DATA_DIR`)** — Stores your SQLite database, settings, logs, and automated database backups in your operating system's standard user data directory, separate from repository source files.
- **Cross-Platform Lifecycle & Installers** — Automated per-user setup and removal for macOS (`install.command` / `install.sh`, `launchd`) and Windows (`install.bat`, per-user Startup folder).
- **Safe Uninstallation** — Preserves all persistent user data by default, verifies startup entries and process identity before removal/shutdown, and restricts destructive wipes to an explicit `DELETE` confirmation over known application-owned files.

## System Requirements & Platform Status

| Requirement | Details |
|---|---|
| Operating Systems | **macOS** (LaunchAgent background service), **Windows 10/11** (Startup folder background launch), **Linux** (manual developer startup) |
| Python | **Python 3.12 or newer** with the standard library `venv` module and `pip` |
| Privileges | Standard user account (administrator / `sudo` privileges are **not** required) |
| Network Port | Exclusive access to **`127.0.0.1:8000`** on the local machine |
| Browser | Modern web browser (such as Safari, Microsoft Edge, Google Chrome, or Firefox) |

### Validation Status Note

- **macOS (`install.command`, `install.sh`, `uninstall.command`, `uninstall.sh`):** Implemented and verified across syntax checks and isolated end-to-end sandbox tests using mocked `launchctl` / `open` shims and local HTTP servers; live native GUI `launchd` cutover validation remains pending.
- **Windows (`install.bat`, `uninstall.bat`):** Implemented and verified via structural batch validation, extracted Python safety/rollback execution tests, and mocked `netstat` / PowerShell / `taskkill` / NTFS reparse-point checks under macOS; live native execution under Windows `cmd.exe`, `pythonw.exe`, and `CommandCentre.vbs` sign-in startup remains pending validation on Windows 10/11.

## Tech Stack

| Component | Technologies |
|---|---|
| Backend | Python 3.12+, FastAPI, Uvicorn |
| Lifecycle & Process Management | Shared `lifecycle.py` CLI |
| Database | SQLite, `aiosqlite` |
| Frontend | Vanilla JavaScript, Tailwind CSS |
| Rich-Text Editing | Quill.js |
| Interactive UI | SortableJS |
| Templates | Jinja2 |

## Installation

### 1. Get the Application Source

Download and extract the source archive to a permanent folder of your choice, or clone the repository:

```bash
git clone https://github.com/aadi-deshmukh/my_command_centre.git
cd my_command_centre
```

> Do **not** run installers as Administrator or with `sudo`. Both installers operate entirely within your user account.

### macOS

1. Make sure Python 3.12 or newer is installed.
2. **Recommended (Finder):** Double-click `install.command` in the `my_command_centre` folder.
   - Or run directly from Terminal inside the folder:
     ```bash
     chmod +x install.sh uninstall.sh install.command uninstall.command
     ./install.sh
     ```
3. On a first-time install (when no existing configuration is found), you can optionally enter your name and workspace title, or press Enter to use `My Command Centre`.
4. The installer validates Python 3.12+, creates `.venv` if needed, installs exact pinned dependencies from `requirements.txt`, resolves `DATA_DIR`, stops any previously running verified server for this installation, writes a validated per-user LaunchAgent plist (`~/Library/LaunchAgents/com.<user>.commandcentre.plist`), bootstraps it via `launchctl`, waits until `http://127.0.0.1:8000/` responds HTTP `200`, and opens your default browser automatically.
5. **Optional Safari Dock shortcut:** Once open in Safari, choose **File → Add to Dock…** for a standalone app window.

### Windows

1. Install Python 3.12 or newer from python.org and enable **"Add python.exe to PATH"** during Python setup.
2. Double-click `install.bat` in File Explorer, or run from Command Prompt / PowerShell inside the extracted folder:
   ```powershell
   .\install.bat
   ```
3. On a first-time install, optionally enter your name and workspace title (or press Enter for `My Command Centre`).
4. The installer creates `.venv`, installs exact pinned dependencies from `requirements.txt`, resolves `DATA_DIR`, creates a windowless per-user Startup launcher (`%APPDATA%\Microsoft\Windows\Start Menu\Programs\Startup\CommandCentre.vbs`), launches the background server via `pythonw.exe` without leaving a console window open, waits for HTTP `200` readiness at `http://127.0.0.1:8000/`, and opens your default browser.
5. **Optional Desktop/Taskbar app shortcut:** In Microsoft Edge or Google Chrome, use the browser menu (**Apps → Install this site as an app** or **Save and share → Install page as app**) to pin it as a desktop app.

### Expected Preflight Behaviour

- **Missing or outdated Python:** Both installers check for Python 3.12+ (with `venv`) before modifying startup registrations or configuration and exit cleanly with download instructions if missing or too old.
- **Port `8000` already in use:** Command Centre binds strictly to `127.0.0.1:8000`. If an unrelated application is listening on port `8000`, the installer reports the conflicting process and aborts safely without terminating it or changing your startup setup.

## How to Use Command Centre

Once running, open [http://127.0.0.1:8000/](http://127.0.0.1:8000/) (or [http://localhost:8000](http://localhost:8000)) in your browser. Command Centre is built around two workspaces: your directive deck and your scratchpad.

### 1. Manage Your Directives

- **Add tasks** as priorities arise.
- **Set priorities** across High, Medium, and Low tiers.
- **Assign category tags** to group tasks by project or context.
- **Set due dates** to keep upcoming deadlines ordered and visible.
- **Update and complete tasks** directly as work progresses.

### 2. Use the Scratchpad

- Capture notes, checklists, and longer working documents in the integrated Quill.js editor.
- Structure notes with headings, nested lists, formatting, and code blocks.
- Edits autosave locally without needing manual save actions.

### 3. Personalise Your Workspace

During first-time installation, enter your name and workspace title. You can rename the workspace later at any time directly from the homepage title without reinstalling.

### 4. Run Your End-of-Day Audit

Clicking the **End-of-Day** button:
1. Summarises tasks you completed during the day.
2. Clears completed tasks from your active directive deck.
3. Highlights upcoming tasks due tomorrow.

## Updating and Repairing

Updates and repairs are manual rather than unattended: download or pull the updated application source files into your Command Centre folder, then re-run the installer (`install.command` / `./install.sh` on macOS, or `install.bat` on Windows).

What happens during a reinstall/update:
- **Persistent data and branding preserved:** Existing `DATA_DIR` contents (database, backups, logs) and `DATA_DIR/.config.env` are preserved silently without re-prompting or overwriting with defaults. Do **not** manually delete your `DATA_DIR` before updating.
- **Virtual environment reuse or repair:** If `.venv` is already a valid Python 3.12+ environment, it is reused and updated from `requirements.txt`; if missing or broken, it is recreated automatically.
- **Safe service replacement:** Only a verified existing Command Centre server for that installation is stopped; existing startup files (`LaunchAgent` plist on macOS or `CommandCentre.vbs` on Windows) are backed up before replacement, updated atomically in place without duplicates, restarted, and verified via HTTP `200` readiness. If an update fails to start or become ready, the installer restores the verified previous startup entry rather than leaving an existing installation unregistered.

## Data Storage and Persistence (`DATA_DIR`)

User data is stored outside the repository/application directory in `DATA_DIR`:

| Platform | Default `DATA_DIR` |
|---|---|
| macOS | `~/Library/Application Support/CommandCentre` |
| Windows | `%LOCALAPPDATA%\CommandCentre` |
| Linux / Other POSIX | `$XDG_DATA_HOME/CommandCentre` (or `~/.local/share/CommandCentre` if `XDG_DATA_HOME` is unset) |

You can override this location by setting the `COMMAND_CENTRE_DATA_DIR` environment variable before running the installer or application. Installers propagate an active `COMMAND_CENTRE_DATA_DIR` into the LaunchAgent / Startup `.vbs` launcher.

### Contents of `DATA_DIR`

| Path inside `DATA_DIR` | Purpose |
|---|---|
| `command_center.db` (+ `-wal` / `-shm`) | SQLite database holding tasks, categories, and notes |
| `.config.env` | Workspace branding (`APP_DISPLAY_NAME`) |
| `logs/app.log` (rotated, plus `commandcentre.log` / `commandcentre_err.log`) | Application and background service logs |
| `backups/` | Verified SQLite snapshots: 24-hour rolling backups (`command_center_backup_*.db`, keeping up to 10) and immediate pre-migration backups (`command_center_pre_migration_*.db`) prior to schema/normalisation changes |
| `server.pid` / `.migration.lock` | Verifiable background process record and cross-process startup lock |

### Legacy Migration Behaviour

If an older installation left `command_center.db` (and any `-wal`/`-shm` sidecars) or `.config.env` in the repository directory, Command Centre automatically migrates them into `DATA_DIR` when `DATA_DIR` does not yet contain those files. Original legacy files in the repository directory are **preserved** (never automatically deleted) as a safety copy.

## Uninstallation

Run the uninstaller from the Command Centre folder:
- **macOS:** Double-click `uninstall.command` in Finder, or run `./uninstall.sh` in Terminal.
- **Windows:** Double-click `uninstall.bat` in File Explorer, or run `.\uninstall.bat` in PowerShell / Command Prompt.

### Option 1: Default Uninstall (Preserves All User Data)

Pressing Enter or choosing `1` performs the safe default uninstall:
- Verifies ownership of the per-user startup entry (`~/Library/LaunchAgents/com.<user>.commandcentre.plist` on macOS or `%APPDATA%\Microsoft\Windows\Start Menu\Programs\Startup\CommandCentre.vbs` on Windows) before unloading/removing it; unrecognized startup files are refused and left untouched.
- Stops only a process verified by `lifecycle.py stop-server` as belonging to this installation; unrelated listeners on port `8000` are never terminated.
- **Preserves `DATA_DIR`** (database, `.config.env`, backups, logs) and any legacy files in the application folder so reinstalling later restores your workspace intact.

### Option 2: Complete Wipe (`DELETE` Confirmation Required)

Choosing `2` prompts you with the exact resolved `DATA_DIR` path and asks you to type `DELETE` (exact uppercase match, no surrounding spaces) to confirm an irreversible wipe:
- Deletes `DATA_DIR`, `.venv`, `__pycache__`, and only the explicitly identified Command Centre-owned legacy files in the application directory:
  - `command_center.db`, `command_center.db-wal`, `command_center.db-shm`, `command_center.db-journal`
  - `.config.env`
  - `commandcentre.log`, `commandcentre_err.log`
- **Intentionally preserves** repository source files and any unrelated user-created files or folders in the application directory (such as other `.db`, `.sqlite3`, or `.log` files), and reports preserved unrecognized files clearly.
- Refuses deletion if `DATA_DIR` or any existing ancestor component resolves through a symlink or Windows junction/reparse point, resolves outside its permitted destination, or targets protected directories (`/` or drive roots, user home/profile directories, `Desktop`/`Documents`/`Downloads`, system directories, or the application directory). Never traverses into external symlink or junction targets.

## Troubleshooting

| Issue | What to Check / How to Resolve |
|---|---|
| **Python missing or older than 3.12** | Install Python 3.12+ (with `venv`). On Windows, ensure **Add python.exe to PATH** is selected and avoid the Windows Store alias stub. Re-run the installer afterwards. |
| **Port `8000` already in use** | Check which application is listening on `127.0.0.1:8000` (e.g. another local dev server), stop that process, and re-run the installer. Installers refuse to overwrite or kill unrelated processes. |
| **Dependency installation fails** | Confirm internet access (or an offline package index if configured) and re-run the installer; no startup registration is written if `requirements.txt` installation fails. |
| **Server fails to become ready** | Inspect `DATA_DIR/logs/commandcentre_err.log`, `commandcentre.log`, and `app.log`. On failed updates, the installer attempts to restore your previous LaunchAgent / `CommandCentre.vbs` automatically. |
| **Browser does not open automatically** | Wait a few seconds and open `http://127.0.0.1:8000/` (or `http://localhost:8000/`) manually in your browser. |
| **Startup integration not working** | **macOS:** verify `~/Library/LaunchAgents/com.<user>.commandcentre.plist` exists and inspect `launchctl print gui/$(id -u)/com.<user>.commandcentre`. **Windows:** verify `CommandCentre.vbs` exists in `%APPDATA%\Microsoft\Windows\Start Menu\Programs\Startup` and run `install.bat` to repair if needed. |
| **Interrupted update or crash** | Persistent data in `DATA_DIR` is never deleted by failed installs or rollbacks. Check `DATA_DIR/logs/`, fix the underlying environment issue (such as freeing port `8000`), and re-run the installer. |

## Developer Setup

To run Command Centre directly from source during development without registering login startup items:

1. **Create a virtual environment and install dependencies:**
   - macOS / Linux:
     ```bash
     python3 -m venv .venv
     source .venv/bin/activate
     python -m pip install -r requirements.txt
     ```
   - Windows (PowerShell):
     ```powershell
     py -3.12 -m venv .venv
     .\.venv\Scripts\Activate.ps1
     python -m pip install -r requirements.txt
     ```
2. **Start the development server locally:**
   ```bash
   uvicorn app:app --host 127.0.0.1 --port 8000
   ```
   Optionally set `COMMAND_CENTRE_DATA_DIR` in your shell to isolate development test data from your personal workspace:
   - macOS / Linux: `export COMMAND_CENTRE_DATA_DIR=/path/to/dev-data`
   - Windows PowerShell: `$env:COMMAND_CENTRE_DATA_DIR="C:\path\to\dev-data"`
3. **Architecture & Lifecycle Responsibilities:**
   - `app.py` — FastAPI application, HTTP routes, request validation, and runtime logging initialisation (`app.log`).
   - `database.py` — Cross-platform `DATA_DIR` resolution, SQLite schema initialisation and normalisation, cross-process `.migration.lock` coordination, one-way legacy DB/config migration, and verified rolling/pre-migration SQLite backups.
   - `lifecycle.py` — Shared cross-platform lifecycle CLI (`resolve-paths`, `get-app-name`, `set-app-name`, `check-port`, `status`, `start-background`, `stop-server`, `wait-ready`, `write-macos-plist`, `write-windows-startup-vbs`) used by the platform installers and uninstallers.

## Project Structure

| File or Directory | Purpose |
|---|---|
| `app.py` | FastAPI web application and API/UI routes |
| `database.py` | `DATA_DIR` path resolution, SQLite persistence, migration, and verified backups |
| `lifecycle.py` | Shared cross-platform process, configuration, readiness, and startup management CLI |
| `templates/` | Jinja2 HTML frontend templates (`index.html`) |
| `requirements.txt` | Pinned Python dependencies |
| `install.command` | Double-clickable macOS Finder wrapper forwarding to `install.sh` |
| `install.sh` | macOS installer, updater, and `launchd` LaunchAgent manager |
| `uninstall.command` | Double-clickable macOS Finder wrapper forwarding to `uninstall.sh` |
| `uninstall.sh` | macOS safe uninstaller (data-preserving default + verified `DELETE` wipe) |
| `install.bat` | Windows installer, updater, Startup VBS generator, and background server launcher |
| `uninstall.bat` | Windows safe uninstaller (data-preserving default + verified `DELETE` wipe) |
| `README.md` | User and developer documentation |
