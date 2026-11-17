import logging
import os
from datetime import date, datetime, timezone
from typing import Optional, Tuple

import aiosqlite

logger = logging.getLogger(__name__)

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DB_FILE = os.path.join(BASE_DIR, "command_center.db")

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

async def init_db():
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
        columns_to_ensure = [
            ("completed_at", "TEXT"),
            ("sort_order", "INTEGER DEFAULT 0"),
            ("category", "TEXT DEFAULT 'General'"),
            ("details", "TEXT"),
            ("due_date", "TEXT"),
            ("priority", "TEXT DEFAULT 'amber'"),
            ("status", "TEXT DEFAULT 'pending'")
        ]

        for col_name, col_type in columns_to_ensure:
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

        due_updates = []
        for row in raw_rows:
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
                    logger.warning(
                        "Normalising malformed due_date %r to NULL for task id=%s (title=%r)",
                        raw_due,
                        row["id"],
                        row["title"],
                    )
                    row["clean_due"] = None
                    due_updates.append((None, row["id"]))

        if due_updates:
            await db.executemany("UPDATE tasks SET due_date = ? WHERE id = ?", due_updates)

        completed_rows = [r for r in raw_rows if r["status"] == "completed"]
        active_rows = [r for r in raw_rows if r["status"] != "completed"]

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
        if order_updates:
            await db.executemany("UPDATE tasks SET sort_order = ? WHERE id = ?", order_updates)

        await db.commit()
