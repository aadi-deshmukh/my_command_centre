import asyncio
import contextlib
from dataclasses import dataclass
import errno
import gc
import logging
import logging.handlers
import ntpath
import os
import posixpath
import re
import sqlite3
import sys
import threading
import time
import uuid
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Dict, Mapping, Optional, Set, Tuple

import aiosqlite

try:
    import fcntl
except ImportError:  # pragma: no cover - non-POSIX platforms (Windows)
    fcntl = None  # type: ignore[assignment]

try:
    import msvcrt
except ImportError:  # pragma: no cover - POSIX platforms
    msvcrt = None  # type: ignore[assignment]

logger = logging.getLogger(__name__)

APP_FOLDER_NAME = "CommandCentre"
DATA_DIR_ENV_VAR = "COMMAND_CENTRE_DATA_DIR"
DB_FILENAME = "command_center.db"
CONFIG_FILENAME = ".config.env"
LOG_FILENAME = "app.log"
LOCK_FILENAME = ".migration.lock"

ROLLING_BACKUP_PREFIX = "command_center_backup_"
PRE_MIGRATION_BACKUP_PREFIX = "command_center_pre_migration_"
BACKUP_INTERVAL_SECONDS = 24 * 60 * 60
ROLLING_BACKUP_RETENTION = 10
LOG_MAX_BYTES = 5 * 1024 * 1024
LOG_BACKUP_COUNT = 3
LOCK_TIMEOUT_SECONDS = 30.0

REQUIRED_TABLES = ("categories", "tasks", "notes")
TASK_COLUMNS_TO_ENSURE = (
    ("completed_at", "TEXT"),
    ("sort_order", "INTEGER DEFAULT 0"),
    ("category", "TEXT DEFAULT 'General'"),
    ("details", "TEXT"),
    ("due_date", "TEXT"),
    ("priority", "TEXT DEFAULT 'amber'"),
    ("status", "TEXT DEFAULT 'pending'"),
)

_IN_PROCESS_LOCK = threading.Lock()
_SIDECAR_LOCK = threading.Lock()
_ACTIVE_PRESERVED_CONNECTIONS: Dict[str, int] = {}
_ENV_VAR_PATTERN = re.compile(r"%([A-Za-z0-9_]+)%|\$\{([A-Za-z0-9_]+)\}|\$([A-Za-z0-9_]+)")


def _expand_path_vars(raw_path: str, env: Optional[Mapping[str, str]], is_windows: bool) -> str:
    """Expands ~ and environment variables safely across POSIX and Windows path conventions."""
    path_val = raw_path
    if env is None:
        return os.path.expandvars(os.path.expanduser(path_val))

    if path_val == "~" or path_val.startswith("~/") or (is_windows and path_val.startswith("~\\")):
        home = env.get("USERPROFILE") or env.get("HOME")
        if home:
            path_val = home + path_val[1:]
        else:
            path_val = os.path.expanduser(path_val)

    def _replace(match: re.Match) -> str:
        var_name = match.group(1) or match.group(2) or match.group(3)
        if var_name in env:
            return env[var_name]
        return match.group(0)

    return _ENV_VAR_PATTERN.sub(_replace, path_val)


def resolve_data_dir(
    env: Optional[Mapping[str, str]] = None,
    platform: Optional[str] = None,
    os_name: Optional[str] = None,
) -> str:
    """
    Resolves persistent user DATA_DIR with precedence:
    1. COMMAND_CENTRE_DATA_DIR environment variable (if set and non-empty).
    2. macOS: ~/Library/Application Support/CommandCentre
    3. Windows: %LOCALAPPDATA%\\CommandCentre (fallback: ~/AppData/Local/CommandCentre)
    4. Linux/Other POSIX: $XDG_DATA_HOME/CommandCentre (fallback: ~/.local/share/CommandCentre)
    """
    active_env = os.environ if env is None else env
    active_platform = sys.platform if platform is None else platform
    active_os_name = os.name if os_name is None else os_name
    is_windows = active_os_name == "nt" or active_platform == "win32"
    path_mod = ntpath if is_windows else posixpath

    override = active_env.get(DATA_DIR_ENV_VAR, "").strip().strip("\"'")
    if override:
        expanded = _expand_path_vars(override, env, is_windows=is_windows)
        if is_windows and os.name != "nt":
            return ntpath.normpath(expanded)
        return os.path.abspath(expanded)

    if active_platform == "darwin":
        base = _expand_path_vars("~/Library/Application Support", env, is_windows=False)
    elif is_windows:
        local_app_data = active_env.get("LOCALAPPDATA", "").strip().strip("\"'")
        if local_app_data:
            base = _expand_path_vars(local_app_data, env, is_windows=True)
        else:
            home_dir = (
                active_env.get("USERPROFILE", "").strip()
                or (env.get("HOME", "").strip() if env is not None else "")
                or os.path.expanduser("~")
            )
            base = ntpath.join(home_dir, "AppData", "Local")
    else:
        xdg_data = active_env.get("XDG_DATA_HOME", "").strip().strip("\"'")
        if xdg_data:
            base = _expand_path_vars(xdg_data, env, is_windows=False)
        else:
            base = _expand_path_vars("~/.local/share", env, is_windows=False)

    joined = path_mod.join(base, APP_FOLDER_NAME)
    if is_windows and os.name != "nt":
        return ntpath.normpath(joined)
    return os.path.abspath(joined)


BASE_DIR = os.path.dirname(os.path.abspath(__file__))
LEGACY_DB_FILE = os.path.join(BASE_DIR, DB_FILENAME)
LEGACY_CONFIG_FILE = os.path.join(BASE_DIR, CONFIG_FILENAME)
DATA_DIR = resolve_data_dir()
DB_FILE = os.path.join(DATA_DIR, DB_FILENAME)
CONFIG_FILE = os.path.join(DATA_DIR, CONFIG_FILENAME)
LOG_DIR = os.path.join(DATA_DIR, "logs")
BACKUP_DIR = os.path.join(DATA_DIR, "backups")


def refresh_data_paths(
    data_dir: Optional[str] = None,
    base_dir: Optional[str] = None,
) -> str:
    """Recomputes centralised path constants from the active environment or overrides."""
    global BASE_DIR, LEGACY_DB_FILE, LEGACY_CONFIG_FILE
    global DATA_DIR, DB_FILE, CONFIG_FILE, LOG_DIR, BACKUP_DIR

    if base_dir is not None:
        BASE_DIR = os.path.abspath(base_dir)
    LEGACY_DB_FILE = os.path.join(BASE_DIR, DB_FILENAME)
    LEGACY_CONFIG_FILE = os.path.join(BASE_DIR, CONFIG_FILENAME)

    DATA_DIR = os.path.abspath(data_dir) if data_dir is not None else resolve_data_dir()
    DB_FILE = os.path.join(DATA_DIR, DB_FILENAME)
    CONFIG_FILE = os.path.join(DATA_DIR, CONFIG_FILENAME)
    LOG_DIR = os.path.join(DATA_DIR, "logs")
    BACKUP_DIR = os.path.join(DATA_DIR, "backups")
    return DATA_DIR


def ensure_data_dirs() -> None:
    """Creates DATA_DIR, LOG_DIR, and BACKUP_DIR idempotently with private per-user permissions."""
    for directory in (DATA_DIR, LOG_DIR, BACKUP_DIR):
        os.makedirs(directory, mode=0o700, exist_ok=True)
        if os.name == "posix":
            try:
                os.chmod(directory, 0o700)
            except OSError:
                pass


def configure_logging() -> str:
    """Configures an idempotent UTF-8 rotating file handler in DATA_DIR/logs/app.log."""
    ensure_data_dirs()
    log_file = os.path.abspath(os.path.join(LOG_DIR, LOG_FILENAME))
    root_logger = logging.getLogger()

    for handler in list(root_logger.handlers):
        if getattr(handler, "_cc_rotating_log_handler", False):
            existing_path = os.path.abspath(getattr(handler, "baseFilename", ""))
            if existing_path == log_file:
                return log_file
            root_logger.removeHandler(handler)
            try:
                handler.close()
            except Exception:
                pass

    file_handler = logging.handlers.RotatingFileHandler(
        log_file,
        maxBytes=LOG_MAX_BYTES,
        backupCount=LOG_BACKUP_COUNT,
        encoding="utf-8",
    )
    file_handler._cc_rotating_log_handler = True  # type: ignore[attr-defined]
    file_handler.setLevel(logging.INFO)
    file_handler.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s"))
    root_logger.addHandler(file_handler)

    if root_logger.level == logging.NOTSET or root_logger.level > logging.INFO:
        root_logger.setLevel(logging.INFO)
    if logger.level == logging.NOTSET or logger.level > logging.INFO:
        logger.setLevel(logging.INFO)
    return log_file


def _try_acquire_os_lock(fd: int) -> bool:
    """Attempts a non-blocking OS advisory file lock on an open descriptor."""
    if os.name == "posix" and fcntl is not None:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except OSError as exc:
            if exc.errno in (errno.EACCES, errno.EAGAIN, errno.EWOULDBLOCK):
                return False
            raise
    if os.name == "nt" and msvcrt is not None:
        try:
            if os.fstat(fd).st_size == 0:
                os.lseek(fd, 0, os.SEEK_SET)
                os.write(fd, b"\0")
            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            return True
        except OSError:
            return False
    return True


def _release_os_lock(fd: int) -> None:
    """Releases an OS advisory file lock on an open descriptor."""
    try:
        if os.name == "posix" and fcntl is not None:
            fcntl.flock(fd, fcntl.LOCK_UN)
        elif os.name == "nt" and msvcrt is not None:
            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
    except OSError:
        pass


@contextlib.contextmanager
def migration_lock(timeout: float = LOCK_TIMEOUT_SECONDS):
    """Synchronous cross-platform OS advisory lock coordinating migration across processes/threads."""
    ensure_data_dirs()
    lock_path = os.path.join(DATA_DIR, LOCK_FILENAME)
    deadline = time.monotonic() + timeout
    if not _IN_PROCESS_LOCK.acquire(timeout=timeout):
        raise TimeoutError(f"Timed out acquiring in-process migration lock for {DATA_DIR}")
    fd: Optional[int] = None
    try:
        fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
        while not _try_acquire_os_lock(fd):
            if time.monotonic() >= deadline:
                raise TimeoutError(f"Timed out acquiring OS migration lock: {lock_path}")
            time.sleep(0.02)
        yield
    finally:
        if fd is not None:
            _release_os_lock(fd)
            try:
                os.close(fd)
            except OSError:
                pass
        _IN_PROCESS_LOCK.release()


@contextlib.asynccontextmanager
async def async_migration_lock(timeout: float = LOCK_TIMEOUT_SECONDS):
    """Async-safe cross-platform OS advisory lock that yields cleanly without blocking the event loop."""
    ensure_data_dirs()
    lock_path = os.path.join(DATA_DIR, LOCK_FILENAME)
    deadline = time.monotonic() + timeout

    while not _IN_PROCESS_LOCK.acquire(blocking=False):
        if time.monotonic() >= deadline:
            raise TimeoutError(f"Timed out acquiring in-process migration lock for {DATA_DIR}")
        await asyncio.sleep(0.01)

    fd: Optional[int] = None
    try:
        fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
        while not _try_acquire_os_lock(fd):
            if time.monotonic() >= deadline:
                raise TimeoutError(f"Timed out acquiring OS migration lock: {lock_path}")
            await asyncio.sleep(0.02)
        yield
    finally:
        if fd is not None:
            _release_os_lock(fd)
            try:
                os.close(fd)
            except OSError:
                pass
        _IN_PROCESS_LOCK.release()


def _parse_app_name_from_text(raw_text: str) -> Optional[str]:
    """Extracts APP_DISPLAY_NAME from configuration text without mutating existing conventions."""
    for line in raw_text.splitlines():
        if line.startswith("APP_DISPLAY_NAME="):
            raw_val = line.strip().split("=", 1)[1].strip()
            if len(raw_val) >= 2 and raw_val[0] == raw_val[-1] and raw_val[0] in ('"', "'"):
                return raw_val[1:-1]
            return raw_val.strip("\"'")
    return None


def parse_config_app_name(config_path: str) -> Optional[str]:
    """Reads APP_DISPLAY_NAME from a .config.env file if present."""
    if not os.path.exists(config_path):
        return None
    try:
        with open(config_path, "r", encoding="utf-8", errors="replace") as f:
            return _parse_app_name_from_text(f.read())
    except OSError:
        return None


def _fsync_file(file_obj) -> None:
    file_obj.flush()
    os.fsync(file_obj.fileno())


def _fsync_path(file_path: str) -> None:
    with open(file_path, "rb") as f:
        os.fsync(f.fileno())


def write_config_app_name_atomic(name: str) -> str:
    """Validates and atomically writes APP_DISPLAY_NAME to DATA_DIR/.config.env."""
    clean_name = name.replace("\r", "").replace("\n", "").strip()
    if not clean_name:
        raise ValueError("Application display name must not be empty.")
    ensure_data_dirs()
    staging_cfg = os.path.join(
        DATA_DIR, f"{CONFIG_FILENAME}.tmp.{os.getpid()}.{uuid.uuid4().hex[:8]}"
    )
    try:
        with open(staging_cfg, "w", encoding="utf-8") as f:
            f.write(f'APP_DISPLAY_NAME="{clean_name}"\n')
            _fsync_file(f)
        if parse_config_app_name(staging_cfg) != clean_name:
            raise RuntimeError("Configuration verification failed after staging write.")
        os.replace(staging_cfg, CONFIG_FILE)
        return clean_name
    except Exception:
        if os.path.exists(staging_cfg):
            try:
                os.remove(staging_cfg)
            except OSError:
                pass
        raise


def migrate_config_if_needed() -> bool:
    """Safely migrates BASE_DIR/.config.env to DATA_DIR/.config.env without exposing values in logs."""
    staging_cfg = os.path.join(DATA_DIR, f"{CONFIG_FILENAME}.migrating")
    if os.path.exists(staging_cfg):
        try:
            os.remove(staging_cfg)
        except OSError as exc:
            logger.warning("Could not remove stale config staging file %s: %s", staging_cfg, exc)

    if os.path.abspath(LEGACY_CONFIG_FILE) == os.path.abspath(CONFIG_FILE):
        return False

    if os.path.exists(CONFIG_FILE):
        return False

    if not os.path.exists(LEGACY_CONFIG_FILE):
        return False

    try:
        with open(LEGACY_CONFIG_FILE, "r", encoding="utf-8", errors="replace") as src:
            raw_text = src.read()
        legacy_name = _parse_app_name_from_text(raw_text)
        if legacy_name is None or not legacy_name.strip():
            logger.warning(
                "Legacy configuration at %s does not define a valid APP_DISPLAY_NAME; skipping migration.",
                LEGACY_CONFIG_FILE,
            )
            return False

        clean_name = legacy_name.replace("\r", "").replace("\n", "").strip()
        with open(staging_cfg, "w", encoding="utf-8") as dst:
            dst.write(f'APP_DISPLAY_NAME="{clean_name}"\n')
            _fsync_file(dst)

        if parse_config_app_name(staging_cfg) != clean_name:
            raise RuntimeError("Staged configuration verification failed.")

        os.replace(staging_cfg, CONFIG_FILE)
        logger.info("Migrated legacy configuration file to %s", CONFIG_FILE)
        return True
    except Exception as exc:
        if os.path.exists(staging_cfg):
            try:
                os.remove(staging_cfg)
            except OSError:
                pass
        logger.error("Failed migrating legacy configuration to %s: %s", CONFIG_FILE, exc)
        raise RuntimeError(f"Configuration migration failed: {exc}") from exc


@dataclass(frozen=True)
class _FileIdentity:
    exists: bool
    dev: int = 0
    ino: int = 0
    size: int = 0
    mtime_ns: int = 0


def _capture_file_identity(path: str) -> _FileIdentity:
    """Snapshots existence, inode identity, size, and mtime_ns for safe sidecar verification."""
    try:
        st = os.stat(path)
        return _FileIdentity(
            exists=True,
            dev=st.st_dev,
            ino=st.st_ino,
            size=st.st_size,
            mtime_ns=st.st_mtime_ns,
        )
    except FileNotFoundError:
        return _FileIdentity(exists=False)
    except OSError:
        return _FileIdentity(exists=True)


def _has_in_process_open_fd(target_dev_inos: Set[Tuple[int, int]]) -> Optional[bool]:
    """
    Checks whether the current process holds any open file descriptor matching target_dev_inos.
    Returns True/False when FD enumeration is supported, or None if unavailable on this platform.
    """
    if not target_dev_inos:
        return False
    for fd_dir in ("/dev/fd", "/proc/self/fd"):
        if os.path.isdir(fd_dir):
            try:
                dir_stat = os.stat(fd_dir)
                entries = os.listdir(fd_dir)
            except OSError:
                return None
            for entry in entries:
                if not entry.isdigit():
                    continue
                try:
                    st = os.fstat(int(entry))
                except OSError:
                    continue
                if st.st_dev == dir_stat.st_dev and st.st_ino == dir_stat.st_ino:
                    continue
                if (st.st_dev, st.st_ino) in target_dev_inos:
                    return True
            return False
    return None


def _cleanup_transient_shm_if_safe(
    abs_db_path: str,
    initial_db: _FileIdentity,
    initial_wal: _FileIdentity,
    shm_path: str,
    observed_shm: _FileIdentity,
) -> None:
    """
    Removes an -shm sidecar only when it did not exist initially, our connection created it,
    no in-process handle or cross-process lock references the database/SHM, and DB/WAL are unchanged.
    """
    cur_shm = _capture_file_identity(shm_path)
    if not cur_shm.exists:
        return

    # Fail safe if the DB or WAL file changed identity/size/mtime concurrently.
    cur_db = _capture_file_identity(abs_db_path)
    cur_wal = _capture_file_identity(abs_db_path + "-wal")
    if (
        not cur_db.exists
        or (cur_db.dev, cur_db.ino, cur_db.size, cur_db.mtime_ns)
        != (initial_db.dev, initial_db.ino, initial_db.size, initial_db.mtime_ns)
    ):
        logger.warning("Preserving SHM sidecar %s because source DB changed concurrently.", shm_path)
        return
    if initial_wal.exists != cur_wal.exists or (
        initial_wal.exists
        and (cur_wal.dev, cur_wal.ino, cur_wal.size, cur_wal.mtime_ns)
        != (initial_wal.dev, initial_wal.ino, initial_wal.size, initial_wal.mtime_ns)
    ):
        logger.warning("Preserving SHM sidecar %s because WAL sidecar changed concurrently.", shm_path)
        return

    if not observed_shm.exists or (
        (cur_shm.dev, cur_shm.ino) != (observed_shm.dev, observed_shm.ino)
    ):
        logger.warning("Preserving SHM sidecar %s because SHM identity changed concurrently.", shm_path)
        return

    with _SIDECAR_LOCK:
        if _ACTIVE_PRESERVED_CONNECTIONS.get(abs_db_path, 0) > 0:
            logger.warning("Preserving SHM sidecar %s due to active in-process reader context.", shm_path)
            return

    # Run GC before FD inspection so closed/unreferenced connections release their descriptors.
    gc.collect()
    target_inodes = {(initial_db.dev, initial_db.ino), (cur_shm.dev, cur_shm.ino)}
    if initial_wal.exists:
        target_inodes.add((initial_wal.dev, initial_wal.ino))

    if os.name == "posix":
        has_fd = _has_in_process_open_fd(target_inodes)
        if has_fd is None or has_fd:
            logger.warning("Preserving SHM sidecar %s due to open in-process descriptor or unknown FD state.", shm_path)
            return

    if os.name == "posix" and fcntl is not None:
        db_fd: Optional[int] = None
        shm_fd: Optional[int] = None
        locked_db = False
        locked_shm = False
        try:
            db_fd = os.open(abs_db_path, os.O_RDWR)
            shm_fd = os.open(shm_path, os.O_RDWR)
            st_shm_fd = os.fstat(shm_fd)
            if (st_shm_fd.st_dev, st_shm_fd.st_ino) != (cur_shm.dev, cur_shm.ino):
                logger.warning("Preserving SHM sidecar %s after SHM inode changed before locking.", shm_path)
                return

            # Acquire exclusive POSIX F_SETLK locks on both DB and SHM to ensure zero concurrent SQLite users.
            fcntl.lockf(db_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            locked_db = True
            fcntl.lockf(shm_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            locked_shm = True

            # Re-verify file identities while holding both exclusive locks before unlinking SHM.
            final_shm = _capture_file_identity(shm_path)
            if not final_shm.exists or (final_shm.dev, final_shm.ino) != (cur_shm.dev, cur_shm.ino):
                return
            os.remove(shm_path)
        except OSError as exc:
            logger.warning(
                "Could not safely remove transient SHM sidecar %s (preserving it): %s",
                shm_path,
                exc,
            )
        finally:
            if shm_fd is not None:
                if locked_shm:
                    try:
                        fcntl.lockf(shm_fd, fcntl.LOCK_UN)
                    except OSError:
                        pass
                try:
                    os.close(shm_fd)
                except OSError:
                    pass
            if db_fd is not None:
                if locked_db:
                    try:
                        fcntl.lockf(db_fd, fcntl.LOCK_UN)
                    except OSError:
                        pass
                try:
                    os.close(db_fd)
                except OSError:
                    pass
        return

    if os.name == "nt" and msvcrt is not None:
        shm_fd = None
        locked = False
        try:
            shm_fd = os.open(shm_path, os.O_RDWR)
            os.lseek(shm_fd, 0, os.SEEK_SET)
            msvcrt.locking(shm_fd, msvcrt.LK_NBLCK, 1)
            locked = True
        except OSError as exc:
            logger.warning(
                "Preserving transient SHM sidecar %s due to active concurrent handle: %s",
                shm_path,
                exc,
            )
            return
        finally:
            if shm_fd is not None:
                if locked:
                    try:
                        os.lseek(shm_fd, 0, os.SEEK_SET)
                        msvcrt.locking(shm_fd, msvcrt.LK_UNLCK, 1)
                    except OSError:
                        pass
                try:
                    os.close(shm_fd)
                except OSError:
                    pass
        try:
            os.remove(shm_path)
        except OSError as exc:
            logger.warning("Could not remove transient SHM sidecar %s: %s", shm_path, exc)
        return

    logger.warning("Preserving SHM sidecar %s because safe locking is unavailable.", shm_path)


@contextlib.contextmanager
def _open_sqlite_preserving_sidecars(db_path: str):
    """
    Context manager opening a SQLite database without checkpointing or leaving behind transient
    SHM files when inspecting or backing up a WAL database whose SHM did not initially exist.
    """
    abs_path = os.path.abspath(db_path)
    wal_path = abs_path + "-wal"
    shm_path = abs_path + "-shm"

    initial_db = _capture_file_identity(abs_path)
    initial_wal = _capture_file_identity(wal_path)
    initial_shm = _capture_file_identity(shm_path)

    with _SIDECAR_LOCK:
        _ACTIVE_PRESERVED_CONNECTIONS[abs_path] = _ACTIVE_PRESERVED_CONNECTIONS.get(abs_path, 0) + 1

    conn: Optional[sqlite3.Connection] = None
    observed_shm = _FileIdentity(exists=False)
    try:
        if initial_wal.exists or initial_shm.exists:
            uri = f"{Path(abs_path).as_uri()}?mode=ro"
            conn = sqlite3.connect(uri, uri=True, timeout=30.0)
        else:
            conn = sqlite3.connect(abs_path, timeout=30.0)
        yield conn
    finally:
        if conn is not None:
            if not initial_shm.exists:
                observed_shm = _capture_file_identity(shm_path)
            try:
                conn.close()
            except sqlite3.Error:
                pass
            conn = None

        with _SIDECAR_LOCK:
            remaining = _ACTIVE_PRESERVED_CONNECTIONS.get(abs_path, 1) - 1
            if remaining <= 0:
                _ACTIVE_PRESERVED_CONNECTIONS.pop(abs_path, None)
            else:
                _ACTIVE_PRESERVED_CONNECTIONS[abs_path] = remaining

        if not initial_shm.exists and os.path.exists(shm_path):
            _cleanup_transient_shm_if_safe(
                abs_path,
                initial_db=initial_db,
                initial_wal=initial_wal,
                shm_path=shm_path,
                observed_shm=observed_shm,
            )


def _verify_sqlite_integrity(db_path: str, preserve_sidecars: bool = False) -> None:
    """Verifies non-zero size, valid SQLite header, and PRAGMA integrity_check == 'ok'."""
    if not os.path.exists(db_path):
        raise RuntimeError(f"Database file does not exist: {db_path}")
    if os.path.getsize(db_path) == 0:
        raise RuntimeError(f"Database file is 0 bytes (empty or truncated): {db_path}")

    try:
        if preserve_sidecars:
            with _open_sqlite_preserving_sidecars(db_path) as conn:
                conn.execute("SELECT count(*) FROM sqlite_master;").fetchone()
                integrity_rows = conn.execute("PRAGMA integrity_check;").fetchall()
                if integrity_rows != [("ok",)]:
                    raise RuntimeError(
                        f"PRAGMA integrity_check failed for {db_path}: {integrity_rows}"
                    )
        else:
            conn = sqlite3.connect(db_path, timeout=30.0)
            try:
                conn.execute("SELECT count(*) FROM sqlite_master;").fetchone()
                integrity_rows = conn.execute("PRAGMA integrity_check;").fetchall()
                if integrity_rows != [("ok",)]:
                    raise RuntimeError(
                        f"PRAGMA integrity_check failed for {db_path}: {integrity_rows}"
                    )
            finally:
                try:
                    conn.close()
                except sqlite3.Error:
                    pass
    except sqlite3.Error as exc:
        raise RuntimeError(f"Database integrity check failed for {db_path}: {exc}") from exc


def _get_existing_table_counts(conn: sqlite3.Connection) -> Dict[str, int]:
    """Returns row counts for whichever of ('tasks', 'categories', 'notes') exist in the database."""
    existing_tables = {
        row[0]
        for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name IN ('tasks', 'categories', 'notes')"
        ).fetchall()
    }
    counts: Dict[str, int] = {}
    for table_name in ("tasks", "categories", "notes"):
        if table_name in existing_tables:
            counts[table_name] = conn.execute(f"SELECT COUNT(*) FROM {table_name}").fetchone()[0]
    return counts


def _cleanup_db_artifacts(base_path: str) -> None:
    """Removes a database file and any associated SQLite sidecars if present."""
    for suffix in ("", "-wal", "-shm", "-journal"):
        candidate = base_path + suffix
        if os.path.exists(candidate):
            try:
                os.remove(candidate)
            except OSError as exc:
                logger.warning("Failed removing temporary database artifact %s: %s", candidate, exc)


def _generate_backup_path(prefix: str) -> str:
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    candidate = os.path.join(BACKUP_DIR, f"{prefix}{stamp}.db")
    counter = 1
    while os.path.exists(candidate):
        candidate = os.path.join(BACKUP_DIR, f"{prefix}{stamp}_{counter:02d}.db")
        counter += 1
    return candidate


def _create_verified_backup(source_db_path: str, prefix: str) -> str:
    """Creates a verified, self-contained SQLite backup in BACKUP_DIR via SQLite's online backup API."""
    ensure_data_dirs()
    final_path = _generate_backup_path(prefix)
    staging_path = f"{final_path}.tmp.{os.getpid()}.{uuid.uuid4().hex[:6]}"
    _cleanup_db_artifacts(staging_path)

    dst_conn: Optional[sqlite3.Connection] = None
    try:
        with _open_sqlite_preserving_sidecars(source_db_path) as src_conn:
            dst_conn = sqlite3.connect(staging_path, timeout=30.0)
            src_conn.backup(dst_conn)
            dst_conn.execute("PRAGMA journal_mode = DELETE;")
            dst_conn.commit()
    except Exception as exc:
        if dst_conn is not None:
            try:
                dst_conn.close()
            except Exception:
                pass
            dst_conn = None
        _cleanup_db_artifacts(staging_path)
        logger.error("Online backup failed for %s: %s", source_db_path, exc)
        raise RuntimeError(f"Failed creating database backup from {source_db_path}: {exc}") from exc
    finally:
        if dst_conn is not None:
            try:
                dst_conn.close()
            except Exception:
                pass

    try:
        _verify_sqlite_integrity(staging_path)
        _fsync_path(staging_path)
        os.replace(staging_path, final_path)
        logger.info("Created verified database backup at %s", final_path)
        return final_path
    except Exception as exc:
        _cleanup_db_artifacts(staging_path)
        logger.error("Staged backup integrity verification failed for %s: %s", final_path, exc)
        raise RuntimeError(f"Backup verification failed for {final_path}: {exc}") from exc


def create_pre_migration_backup() -> str:
    """Creates the permanent pre-migration snapshot in BACKUP_DIR."""
    return _create_verified_backup(DB_FILE, PRE_MIGRATION_BACKUP_PREFIX)


def _database_has_user_data(db_path: str) -> bool:
    """Checks whether an existing DB_FILE already holds user schema/rows needing backup protection."""
    if not os.path.exists(db_path) or os.path.getsize(db_path) == 0:
        return False
    try:
        with _open_sqlite_preserving_sidecars(db_path) as conn:
            counts = _get_existing_table_counts(conn)
            return any(counts.values())
    except sqlite3.Error as exc:
        raise RuntimeError(f"Could not inspect database contents for backup check: {exc}") from exc


def _list_rolling_backups() -> list:
    if not os.path.isdir(BACKUP_DIR):
        return []
    rolling = []
    for entry in os.listdir(BACKUP_DIR):
        if entry.startswith(ROLLING_BACKUP_PREFIX) and entry.endswith(".db"):
            full_path = os.path.join(BACKUP_DIR, entry)
            if os.path.isfile(full_path):
                rolling.append(full_path)
    rolling.sort(key=lambda p: (os.path.getmtime(p), os.path.basename(p)), reverse=True)
    return rolling


def _prune_rolling_backups(retention: int = ROLLING_BACKUP_RETENTION) -> None:
    rolling = _list_rolling_backups()
    for stale_path in rolling[retention:]:
        try:
            os.remove(stale_path)
            logger.info("Pruned expired rolling backup: %s", stale_path)
        except OSError as exc:
            logger.warning("Could not remove old rolling backup %s: %s", stale_path, exc)


def create_rolling_backup_if_due(
    retention: int = ROLLING_BACKUP_RETENTION,
    interval_seconds: float = BACKUP_INTERVAL_SECONDS,
    *,
    migrated: bool = False,
) -> Optional[str]:
    """
    Creates a verified rolling backup when due:
    - Routine startups create a backup at most once every 24h when DB_FILE contains user data.
    - Existing installations with pending schema migrations or task data normalisation bypass
      the 24h throttle to take an immediate backup beforehand (unless already backed up in Step 7).
    """
    if not os.path.exists(DB_FILE) or os.path.getsize(DB_FILE) == 0:
        return None

    has_user_data = _database_has_user_data(DB_FILE)
    requires_change = _startup_requires_schema_or_data_change(DB_FILE)

    if not has_user_data and not requires_change:
        return None

    if requires_change and not migrated:
        logger.info(
            "Pending startup schema or data normalisation detected for %s; creating immediate pre-mutation backup.",
            DB_FILE,
        )
    else:
        existing = _list_rolling_backups()
        if existing:
            age_seconds = time.time() - os.path.getmtime(existing[0])
            if age_seconds < interval_seconds:
                return None

    backup_path = _create_verified_backup(DB_FILE, ROLLING_BACKUP_PREFIX)
    _prune_rolling_backups(retention=retention)
    return backup_path


def migrate_or_validate_database() -> bool:
    """
    Validates an existing DATA_DIR/command_center.db or safely migrates BASE_DIR/command_center.db
    using SQLite's online backup API, returning True if a migration took place.
    """
    staging_db = os.path.join(DATA_DIR, f"{DB_FILENAME}.migrating")
    _cleanup_db_artifacts(staging_db)

    if os.path.abspath(LEGACY_DB_FILE) == os.path.abspath(DB_FILE):
        if os.path.exists(DB_FILE):
            _verify_sqlite_integrity(DB_FILE, preserve_sidecars=True)
        return False

    # Case 1: Destination DB_FILE already exists -> authoritative, never overwrite.
    if os.path.exists(DB_FILE):
        _verify_sqlite_integrity(DB_FILE, preserve_sidecars=True)
        return False

    # Case 2: Neither destination nor legacy DB exists -> fresh install.
    if not os.path.exists(LEGACY_DB_FILE):
        return False

    # Case 3: Legacy DB exists and destination DB does not -> verify & migrate safely.
    if os.path.getsize(LEGACY_DB_FILE) == 0:
        msg = (
            f"Legacy database at {LEGACY_DB_FILE} is 0 bytes; refusing to treat this as a fresh "
            "installation. Legacy source file has been preserved untouched."
        )
        logger.error(msg)
        raise RuntimeError(msg)

    _verify_sqlite_integrity(LEGACY_DB_FILE, preserve_sidecars=True)

    dst_conn: Optional[sqlite3.Connection] = None
    src_counts: Dict[str, int] = {}
    try:
        with _open_sqlite_preserving_sidecars(LEGACY_DB_FILE) as src_conn:
            src_counts = _get_existing_table_counts(src_conn)
            dst_conn = sqlite3.connect(staging_db, timeout=30.0)
            src_conn.backup(dst_conn)
            dst_conn.execute("PRAGMA journal_mode = DELETE;")
            dst_conn.commit()
    except Exception as exc:
        if dst_conn is not None:
            try:
                dst_conn.close()
            except Exception:
                pass
            dst_conn = None
        _cleanup_db_artifacts(staging_db)
        logger.error("Database migration backup failed from %s: %s", LEGACY_DB_FILE, exc)
        raise RuntimeError(f"Database migration failed: {exc}") from exc
    finally:
        if dst_conn is not None:
            try:
                dst_conn.close()
            except Exception:
                pass

    verify_conn: Optional[sqlite3.Connection] = None
    try:
        _verify_sqlite_integrity(staging_db)
        verify_conn = sqlite3.connect(staging_db, timeout=30.0)
        dst_counts = _get_existing_table_counts(verify_conn)
        verify_conn.close()
        verify_conn = None

        if dst_counts != src_counts:
            raise RuntimeError(
                f"Migrated database row counts {dst_counts} do not match legacy source counts {src_counts}"
            )

        _fsync_path(staging_db)
        os.replace(staging_db, DB_FILE)
        logger.info("Successfully migrated legacy database to %s", DB_FILE)
        return True
    except Exception as exc:
        if verify_conn is not None:
            try:
                verify_conn.close()
            except Exception:
                pass
        _cleanup_db_artifacts(staging_db)
        logger.error("Database migration verification failed: %s", exc)
        raise RuntimeError(f"Database migration verification failed: {exc}") from exc


PRIORITY_ORDER = {"red": 1, "amber": 2, "green": 3}


def normalize_priority(priority: Optional[str]) -> str:
    """Normalises task priority to 'red', 'amber', or 'green' (defaulting unknown/missing to 'amber')."""
    if isinstance(priority, str):
        cleaned = priority.strip().lower()
        if cleaned in PRIORITY_ORDER:
            return cleaned
    return "amber"


def normalize_due_date(val: Optional[str]) -> Optional[str]:
    """Validates and normalises due_date to ISO YYYY-MM-DD or None."""
    if val is None:
        return None
    if not isinstance(val, str):
        raise ValueError("due_date must be a string in YYYY-MM-DD format or null")
    cleaned = val.strip()
    if not cleaned:
        return None
    if (
        len(cleaned) != 10
        or cleaned[4] != "-"
        or cleaned[7] != "-"
        or not (
            cleaned[:4].isascii()
            and cleaned[:4].isdigit()
            and cleaned[5:7].isascii()
            and cleaned[5:7].isdigit()
            and cleaned[8:10].isascii()
            and cleaned[8:10].isdigit()
        )
    ):
        raise ValueError("due_date must be in YYYY-MM-DD format")
    parsed = date.fromisoformat(cleaned)
    return parsed.isoformat()


def parse_completed_at(val: Optional[str]) -> Optional[datetime]:
    """Parses completion timestamps (minute, second, or ISO formats) and normalises to UTC."""
    if val is None or not isinstance(val, str):
        return None
    cleaned = val.strip()
    if not cleaned:
        return None
    parsed = None
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M"):
        try:
            parsed = datetime.strptime(cleaned, fmt)
            break
        except ValueError:
            continue
    if parsed is None:
        try:
            parsed = datetime.fromisoformat(cleaned)
        except ValueError:
            return None
    try:
        return parsed.astimezone(timezone.utc)
    except (ValueError, OverflowError, OSError):
        return None


def task_group_key(priority: Optional[str], due_date: Optional[str]) -> Tuple[int, str, int]:
    """Returns canonical sort key (is_undated, clean_due_date, priority_rank) for active tasks."""
    p_rank = PRIORITY_ORDER[normalize_priority(priority)]
    clean_due = due_date.strip() if isinstance(due_date, str) and due_date.strip() else ""
    is_undated = 0 if clean_due else 1
    return (is_undated, clean_due, p_rank)

def _compute_startup_task_updates(raw_rows: list, *, log_warnings: bool = False) -> Tuple[list, list]:
    """
    Computes (due_updates, order_updates) identically for both pre-flight inspection
    and startup task due-date / sort_order normalisation.
    """
    working_rows = [dict(r) for r in raw_rows]
    due_updates = []
    for row in working_rows:
        raw_due = row["due_date"]
        if raw_due is None:
            row["clean_due"] = None
        elif isinstance(raw_due, str) and raw_due.strip() == "":
            row["clean_due"] = None
            due_updates.append((None, row["id"]))
        else:
            try:
                clean_due = normalize_due_date(raw_due)
                row["clean_due"] = clean_due
                if clean_due != raw_due:
                    due_updates.append((clean_due, row["id"]))
            except ValueError:
                if log_warnings:
                    logger.warning(
                        "Normalising malformed due_date %r to NULL for task id=%s (title=%r)",
                        raw_due,
                        row["id"],
                        row["title"],
                    )
                row["clean_due"] = None
                due_updates.append((None, row["id"]))

    completed_rows = [r for r in working_rows if r["status"] == "completed"]
    active_rows = [r for r in working_rows if r["status"] != "completed"]

    def completed_sort_key(r: dict):
        dt = parse_completed_at(r.get("completed_at"))
        sort_ord = r["sort_order"] if isinstance(r.get("sort_order"), int) else 0
        if dt is not None:
            return (0, -dt.timestamp(), sort_ord, -r["rowid"])
        return (1, 0.0, sort_ord, -r["rowid"])

    def active_sort_key(r: dict):
        sort_ord = r["sort_order"] if isinstance(r.get("sort_order"), int) else 0
        return (task_group_key(r.get("priority"), r.get("clean_due")), sort_ord, r["rowid"])

    completed_rows.sort(key=completed_sort_key)
    active_rows.sort(key=active_sort_key)

    ordered_rows = completed_rows + active_rows
    order_updates = [
        (idx, r["id"])
        for idx, r in enumerate(ordered_rows)
        if r.get("sort_order") != idx
    ]
    return due_updates, order_updates


def _startup_requires_schema_or_data_change(db_path: str) -> bool:
    """
    Read-only pre-flight check mirroring _initialise_and_normalise_schema() to detect
    whether startup would create tables/columns, insert baseline seed data, or mutate
    task due_date / sort_order values. Fails safely by raising RuntimeError on any error.
    """
    if not os.path.exists(db_path) or os.path.getsize(db_path) == 0:
        return False

    try:
        with _open_sqlite_preserving_sidecars(db_path) as conn:
            conn.row_factory = sqlite3.Row

            existing_tables = {
                row[0]
                for row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' AND name IN ('categories', 'tasks', 'notes')"
                ).fetchall()
            }
            if existing_tables != set(REQUIRED_TABLES):
                return True

            existing_task_cols = {
                row[1] for row in conn.execute("PRAGMA table_info(tasks)").fetchall()
            }
            if any(col_name not in existing_task_cols for col_name, _ in TASK_COLUMNS_TO_ENSURE):
                return True

            if conn.execute("SELECT id FROM notes WHERE id = 'default'").fetchone() is None:
                return True

            cat_count = conn.execute("SELECT COUNT(*) FROM categories").fetchone()[0]
            if cat_count == 0:
                return True

            raw_rows = [
                dict(r)
                for r in conn.execute(
                    "SELECT id, title, priority, status, due_date, sort_order, completed_at, rowid FROM tasks"
                ).fetchall()
            ]
            due_updates, order_updates = _compute_startup_task_updates(raw_rows, log_warnings=False)
            return bool(due_updates or order_updates)
    except Exception as exc:
        logger.error("Pre-flight startup mutation inspection failed for %s: %s", db_path, exc)
        raise RuntimeError(f"Pre-flight startup mutation inspection failed for {db_path}: {exc}") from exc


async def _initialise_and_normalise_schema() -> None:
    """Steps 9-11: Open DB_FILE in WAL mode, ensure schema/seed data, and normalise task ordering."""
    async with aiosqlite.connect(DB_FILE) as db:
        await db.execute("PRAGMA journal_mode = WAL;")

        # 1. Categories Table (Dynamic with colours)
        await db.execute("""
            CREATE TABLE IF NOT EXISTS categories (
                id TEXT PRIMARY KEY,
                name TEXT NOT NULL UNIQUE,
                color TEXT NOT NULL
            );
        """)

        # 2. Tasks Table
        await db.execute("""
            CREATE TABLE IF NOT EXISTS tasks (
                id TEXT PRIMARY KEY,
                title TEXT NOT NULL,
                category TEXT DEFAULT 'General',
                priority TEXT DEFAULT 'amber',
                status TEXT DEFAULT 'pending',
                due_date TEXT,
                details TEXT,
                sort_order INTEGER DEFAULT 0,
                created_at TEXT NOT NULL,
                completed_at TEXT
            );
        """)

        # Safe Column Migrations for existing databases
        for col_name, col_type in TASK_COLUMNS_TO_ENSURE:
            try:
                await db.execute(f"ALTER TABLE tasks ADD COLUMN {col_name} {col_type};")
            except Exception:
                # Column already exists in table
                pass

        # 3. Scratchpad Table
        await db.execute("""
            CREATE TABLE IF NOT EXISTS notes (
                id TEXT PRIMARY KEY,
                content TEXT DEFAULT '',
                updated_at TEXT NOT NULL
            );
        """)

        # Seed initial note if missing
        cursor = await db.execute("SELECT id FROM notes WHERE id = 'default'")
        if not await cursor.fetchone():
            await db.execute(
                "INSERT INTO notes (id, content, updated_at) VALUES ('default', '', datetime('now'))"
            )

        # Seed baseline categories if empty
        cursor = await db.execute("SELECT COUNT(*) FROM categories")
        count = (await cursor.fetchone())[0]
        if count == 0:
            defaults = [
                ("c1", "Deep Work", "#6366f1"),   # Indigo
                ("c2", "Strategy", "#0ea5e9"),    # Sky
                ("c3", "Operations", "#10b981"),  # Emerald
                ("c4", "Personal", "#ec4899"),    # Pink
                ("c5", "Admin", "#8b5cf6")        # Purple
            ]
            await db.executemany("INSERT INTO categories (id, name, color) VALUES (?, ?, ?)", defaults)

        await db.commit()

        # 4. Startup Task Due-Date & Ordering Normalisation
        db.row_factory = aiosqlite.Row
        cursor = await db.execute(
            "SELECT id, title, priority, status, due_date, sort_order, completed_at, rowid FROM tasks"
        )
        raw_rows = [dict(r) for r in await cursor.fetchall()]

        due_updates, order_updates = _compute_startup_task_updates(raw_rows, log_warnings=True)

        if due_updates:
            await db.executemany("UPDATE tasks SET due_date = ? WHERE id = ?", due_updates)

        if order_updates:
            await db.executemany("UPDATE tasks SET sort_order = ? WHERE id = ?", order_updates)

        await db.commit()


async def init_db() -> None:
    """
    Executes the persistent-data startup sequence:
    1. Resolve DATA_DIR (respecting COMMAND_CENTRE_DATA_DIR if set).
    2. Create required directories (DATA_DIR, LOG_DIR, BACKUP_DIR).
    3. Configure rotating file logging in DATA_DIR/logs/app.log.
    4. Acquire cross-platform migration coordination lock.
    5. Migrate legacy .config.env if necessary.
    6. Migrate legacy command_center.db or validate existing destination DB_FILE.
    7. Create required pre-migration backup snapshot when a migration occurred.
    8. Create immediate pre-mutation backup if startup will alter schema/data, otherwise rolling backup (>= 24h).
    9. Open application DB_FILE connection with WAL mode enabled.
    10. Perform existing schema initialisation and safe column migrations.
    11. Perform existing startup due-date and task-order normalisation.
    12. Release migration coordination lock (automatic on exiting async_migration_lock).
    """
    # Step 1: Resolve DATA_DIR
    if os.environ.get(DATA_DIR_ENV_VAR, "").strip():
        refresh_data_paths()

    # Step 2: Create required directories
    ensure_data_dirs()

    # Step 3: Configure logging
    configure_logging()

    # Steps 4-12: Coordinate migration, backups, schema init, and normalisation under lock
    async with async_migration_lock():
        # Step 5: Migrate configuration if necessary
        migrate_config_if_needed()

        # Step 6: Migrate legacy DB or validate existing destination DB
        migrated = migrate_or_validate_database()

        # Step 7: Create required pre-migration backup before any schema/data mutation
        if migrated:
            try:
                create_pre_migration_backup()
            except Exception:
                # Roll back newly promoted DB_FILE so next startup retries migration cleanly
                _cleanup_db_artifacts(DB_FILE)
                raise

        # Step 8: Create immediate pre-mutation backup or 24h rolling startup backup when due
        create_rolling_backup_if_due(migrated=migrated)

        # Steps 9-11: Open DB connection, initialise schema, and normalise task ordering
        await _initialise_and_normalise_schema()
