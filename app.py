import os
import uuid
from datetime import date, datetime, timedelta
from typing import List, Optional
from contextlib import asynccontextmanager

import aiosqlite
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel, Field, field_validator

import database
from database import (
    BASE_DIR,
    DB_FILE,
    init_db,
    normalize_due_date,
    normalize_priority,
    parse_config_app_name,
    task_group_key,
    write_config_app_name_atomic,
)

def get_app_name() -> str:
    """Reads configured app display name from DATA_DIR/.config.env first, falling back to legacy BASE_DIR/.config.env."""
    if os.path.exists(database.CONFIG_FILE):
        name = parse_config_app_name(database.CONFIG_FILE)
        return name.strip() if name and name.strip() else "My Command Centre"
    if os.path.exists(database.LEGACY_CONFIG_FILE):
        name = parse_config_app_name(database.LEGACY_CONFIG_FILE)
        return name.strip() if name and name.strip() else "My Command Centre"
    return "My Command Centre"

@asynccontextmanager
async def lifespan(app: FastAPI):
    await init_db()
    app.title = get_app_name()
    yield

app = FastAPI(title=get_app_name(), lifespan=lifespan)
templates = Jinja2Templates(directory=os.path.join(BASE_DIR, "templates"))

# Schemas
class TaskCreate(BaseModel):
    title: str = Field(..., min_length=1)
    category: str = Field(...)
    priority: str = Field(...)
    due_date: Optional[str] = None
    details: Optional[str] = None

    @field_validator("category", mode="before")
    @classmethod
    def validate_category(cls, v):
        if v is None or not isinstance(v, str) or not v.strip():
            raise ValueError("Please choose a category.")
        return v.strip()

    @field_validator("priority", mode="before")
    @classmethod
    def validate_priority(cls, v):
        if v is None or not isinstance(v, str) or not v.strip():
            raise ValueError("Please choose a priority.")
        cleaned = v.strip().lower()
        if cleaned not in ("red", "amber", "green"):
            raise ValueError("Please choose a priority.")
        return cleaned

    @field_validator("due_date", mode="before")
    @classmethod
    def validate_due_date(cls, v):
        return normalize_due_date(v)

class TaskUpdate(BaseModel):
    title: Optional[str] = None
    category: Optional[str] = None
    priority: Optional[str] = None
    status: Optional[str] = None
    due_date: Optional[str] = None
    details: Optional[str] = None
    sort_order: Optional[int] = None

    @field_validator("due_date", mode="before")
    @classmethod
    def validate_due_date(cls, v):
        return normalize_due_date(v)

class TaskReorder(BaseModel):
    task_ids: List[str]

class CategoryCreate(BaseModel):
    name: str = Field(..., min_length=1)
    color: str = Field(..., min_length=4)

class AppNameUpdate(BaseModel):
    name: str = Field(..., min_length=1)

class NoteUpdate(BaseModel):
    content: str

def calculate_directive_index(
    target_priority: Optional[str],
    target_due_date: Optional[str],
    active_tasks: list,
    insert_at_bottom: Optional[bool] = None,
) -> int:
    """
    Determines slot index within active_tasks based on:
    1. Dated tasks precede undated tasks.
    2. Dated tasks are ordered chronologically (earliest due_date first).
    3. Within the same deadline (or undated), priority order is High (red) -> Medium (amber) -> Low (green).
    4. Default intra-group insertion: bottom (FIFO) for dated tasks, top (LIFO) for undated tasks,
       unless overridden via insert_at_bottom.
    """
    target_key = task_group_key(target_priority, target_due_date)
    use_bottom = (target_key[0] == 0) if insert_at_bottom is None else insert_at_bottom

    matching_indices = [
        idx
        for idx, task in enumerate(active_tasks)
        if task_group_key(task.get("priority"), task.get("due_date")) == target_key
    ]
    if matching_indices:
        return matching_indices[-1] + 1 if use_bottom else matching_indices[0]

    for idx, task in enumerate(active_tasks):
        if task_group_key(task.get("priority"), task.get("due_date")) > target_key:
            return idx

    return len(active_tasks)


@app.post("/api/tasks")
async def add_task(payload: TaskCreate):
    task_id = str(uuid.uuid4())[:8]
    now = datetime.now().strftime("%Y-%m-%d %H:%M")
    p = normalize_priority(payload.priority)
    due = payload.due_date

    async with aiosqlite.connect(database.DB_FILE) as db:
        db.row_factory = aiosqlite.Row
        await db.execute("BEGIN IMMEDIATE;")
        try:
            cur_comp = await db.execute(
                "SELECT id FROM tasks WHERE status = 'completed' ORDER BY sort_order ASC, rowid ASC"
            )
            completed_ids = [r["id"] for r in await cur_comp.fetchall()]

            cur_act = await db.execute(
                "SELECT id, priority, due_date FROM tasks WHERE status != 'completed' ORDER BY sort_order ASC, rowid ASC"
            )
            active_tasks = [dict(r) for r in await cur_act.fetchall()]

            target_index = calculate_directive_index(p, due, active_tasks)

            new_active_ids = [t["id"] for t in active_tasks]
            new_active_ids.insert(target_index, task_id)

            all_ids = completed_ids + new_active_ids
            global_sort_order = len(completed_ids) + target_index

            await db.execute(
                """
                INSERT INTO tasks (id, title, category, priority, status, due_date, details, sort_order, created_at)
                VALUES (?, ?, ?, ?, 'pending', ?, ?, ?, ?)
                """,
                (task_id, payload.title, payload.category, p, due, payload.details, global_sort_order, now),
            )

            await db.executemany(
                "UPDATE tasks SET sort_order = ? WHERE id = ?",
                [(order_idx, t_id) for order_idx, t_id in enumerate(all_ids)],
            )

            await db.commit()
            return {"id": task_id, "status": "created", "sort_order": global_sort_order}
        except Exception:
            await db.rollback()
            raise


@app.patch("/api/tasks/{task_id}")
async def patch_task(task_id: str, payload: TaskUpdate):
    fields, values = [], []
    updates = payload.model_dump(exclude_unset=True)
    if "priority" in updates:
        updates["priority"] = normalize_priority(updates["priority"])

    async with aiosqlite.connect(database.DB_FILE) as db:
        db.row_factory = aiosqlite.Row
        await db.execute("BEGIN IMMEDIATE;")
        try:
            cursor = await db.execute("SELECT * FROM tasks WHERE id = ?", (task_id,))
            current_task = await cursor.fetchone()
            if not current_task:
                raise HTTPException(status_code=404, detail="Task not found")

            current_task = dict(current_task)
            current_priority = normalize_priority(current_task["priority"])
            try:
                current_due = normalize_due_date(current_task.get("due_date"))
            except ValueError:
                current_due = None
            current_status = current_task["status"]

            new_priority = updates.get("priority", current_priority)
            new_due = updates["due_date"] if "due_date" in updates else current_due
            new_status = updates.get("status", current_status)
            if new_status is None:
                new_status = current_status
                updates.pop("status", None)

            was_completed = current_status == "completed"
            now_completed = new_status == "completed"
            priority_changed = "priority" in updates and new_priority != current_priority
            date_changed = "due_date" in updates and new_due != current_due

            reindexing_needed = (
                (not was_completed and now_completed)
                or (was_completed and not now_completed)
                or (not was_completed and not now_completed and (priority_changed or date_changed))
            )

            if reindexing_needed:
                cur_comp = await db.execute(
                    "SELECT id FROM tasks WHERE status = 'completed' AND id != ? ORDER BY sort_order ASC, rowid ASC",
                    (task_id,),
                )
                other_completed_ids = [r["id"] for r in await cur_comp.fetchall()]

                cur_act = await db.execute(
                    "SELECT id, priority, due_date FROM tasks WHERE status != 'completed' AND id != ? ORDER BY sort_order ASC, rowid ASC",
                    (task_id,),
                )
                other_active = [dict(r) for r in await cur_act.fetchall()]
                other_active_ids = [t["id"] for t in other_active]

                if not was_completed and now_completed:
                    all_ids = [task_id] + other_completed_ids + other_active_ids
                else:
                    target_index = calculate_directive_index(
                        new_priority, new_due, other_active, insert_at_bottom=True
                    )
                    other_active_ids.insert(target_index, task_id)
                    all_ids = other_completed_ids + other_active_ids

                await db.executemany(
                    "UPDATE tasks SET sort_order = ? WHERE id = ?",
                    [(order_idx, t_id) for order_idx, t_id in enumerate(all_ids)],
                )

            for key, val in updates.items():
                if key == "status":
                    fields.append("status = ?")
                    values.append(val)
                    if not was_completed and now_completed:
                        fields.append("completed_at = ?")
                        values.append(datetime.now().strftime("%Y-%m-%d %H:%M:%S"))
                    elif was_completed and not now_completed:
                        fields.append("completed_at = NULL")
                elif key != "sort_order":
                    fields.append(f"{key} = ?")
                    values.append(val)

            if fields:
                values.append(task_id)
                await db.execute(f"UPDATE tasks SET {', '.join(fields)} WHERE id = ?", values)

            await db.commit()
            return {"status": "success"}
        except Exception:
            await db.rollback()
            raise

@app.get("/", response_class=HTMLResponse)
async def serve_dashboard(request: Request):
    app_title = get_app_name()
    return templates.TemplateResponse(
        request=request,
        name="index.html",
        context={"app_name": app_title}
    )

# Categories Endpoints
@app.get("/api/categories")
async def get_categories():
    async with aiosqlite.connect(database.DB_FILE) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute("SELECT * FROM categories ORDER BY name ASC") as cursor:
            rows = await cursor.fetchall()
            return [dict(r) for r in rows]

@app.post("/api/categories")
async def create_category(payload: CategoryCreate):
    cat_id = str(uuid.uuid4())[:8]
    clean_name = payload.name.strip()
    async with aiosqlite.connect(database.DB_FILE) as db:
        try:
            await db.execute("INSERT INTO categories (id, name, color) VALUES (?, ?, ?)", (cat_id, clean_name, payload.color))
            await db.commit()
            return {"id": cat_id, "name": clean_name, "color": payload.color}
        except aiosqlite.IntegrityError:
            raise HTTPException(status_code=400, detail="Category name already exists")

@app.delete("/api/categories/{cat_id}")
async def delete_category(cat_id: str):
    async with aiosqlite.connect(database.DB_FILE) as db:
        cursor = await db.execute("DELETE FROM categories WHERE id = ?", (cat_id,))
        await db.commit()
        if cursor.rowcount == 0:
            raise HTTPException(status_code=404, detail="Category not found")
        return {"status": "success"}

# Tasks Endpoints
@app.get("/api/tasks")
async def get_tasks():
    async with aiosqlite.connect(database.DB_FILE) as db:
        db.row_factory = aiosqlite.Row
        query = "SELECT * FROM tasks ORDER BY sort_order ASC, rowid ASC"
        async with db.execute(query) as cursor:
            rows = await cursor.fetchall()
            return [dict(r) for r in rows]

@app.post("/api/tasks/reorder")
async def reorder_tasks(payload: TaskReorder):
    submitted_ids = payload.task_ids

    async with aiosqlite.connect(database.DB_FILE) as db:
        db.row_factory = aiosqlite.Row
        await db.execute("BEGIN IMMEDIATE;")
        try:
            cursor = await db.execute(
                "SELECT id, status, priority, due_date FROM tasks ORDER BY sort_order ASC, rowid ASC"
            )
            existing_rows = [dict(r) for r in await cursor.fetchall()]
            task_map = {r["id"]: r for r in existing_rows}

            if len(submitted_ids) != len(existing_rows) or set(submitted_ids) != set(task_map.keys()):
                raise HTTPException(
                    status_code=400,
                    detail="Invalid or stale task list: IDs must match all existing tasks exactly once.",
                )

            expected_completed_ids = [r["id"] for r in existing_rows if r["status"] == "completed"]
            completed_count = len(expected_completed_ids)
            if submitted_ids[:completed_count] != expected_completed_ids:
                raise HTTPException(
                    status_code=400,
                    detail="Completed tasks must remain at the top in their existing order.",
                )

            submitted_active_keys = [
                task_group_key(task_map[tid]["priority"], task_map[tid].get("due_date"))
                for tid in submitted_ids[completed_count:]
            ]
            expected_active_keys = sorted(
                task_group_key(r["priority"], r.get("due_date"))
                for r in existing_rows
                if r["status"] != "completed"
            )
            if submitted_active_keys != expected_active_keys:
                raise HTTPException(
                    status_code=400,
                    detail="Reordering is only permitted within the same deadline and priority group.",
                )

            await db.executemany(
                "UPDATE tasks SET sort_order = ? WHERE id = ?",
                [(index, t_id) for index, t_id in enumerate(submitted_ids)],
            )
            await db.commit()
            return {"status": "reordered"}
        except Exception:
            await db.rollback()
            raise

async def _reindex_remaining_tasks(db: aiosqlite.Connection) -> None:
    """Re-indexes remaining tasks contiguously from 0 to N-1 preserving relative order."""
    cur_rem = await db.execute("SELECT id FROM tasks ORDER BY sort_order ASC, rowid ASC")
    remaining_ids = [r["id"] for r in await cur_rem.fetchall()]
    await db.executemany(
        "UPDATE tasks SET sort_order = ? WHERE id = ?",
        [(idx, t_id) for idx, t_id in enumerate(remaining_ids)],
    )

@app.delete("/api/tasks/{task_id}")
async def delete_task(task_id: str):
    async with aiosqlite.connect(database.DB_FILE) as db:
        db.row_factory = aiosqlite.Row
        await db.execute("BEGIN IMMEDIATE;")
        try:
            cursor = await db.execute("DELETE FROM tasks WHERE id = ?", (task_id,))
            if cursor.rowcount == 0:
                raise HTTPException(status_code=404, detail="Task not found")
            await _reindex_remaining_tasks(db)
            await db.commit()
            return {"status": "deleted"}
        except Exception:
            await db.rollback()
            raise

# End of Day Workflow Endpoints
@app.get("/api/eod-summary")
async def get_eod_summary():
    async with aiosqlite.connect(database.DB_FILE) as db:
        db.row_factory = aiosqlite.Row

        async with db.execute("SELECT * FROM tasks WHERE status = 'completed' ORDER BY sort_order ASC") as cur:
            completed_tasks = [dict(r) for r in await cur.fetchall()]

        tomorrow_str = (date.today() + timedelta(days=1)).isoformat()
        async with db.execute("SELECT * FROM tasks WHERE due_date = ? AND status != 'completed'", (tomorrow_str,)) as cur:
            due_tomorrow = [dict(r) for r in await cur.fetchall()]

        return {
            "completed": completed_tasks,
            "completed_count": len(completed_tasks),
            "due_tomorrow": due_tomorrow,
            "due_tomorrow_count": len(due_tomorrow)
        }

@app.post("/api/purge-completed")
async def purge_completed_tasks():
    async with aiosqlite.connect(database.DB_FILE) as db:
        db.row_factory = aiosqlite.Row
        await db.execute("BEGIN IMMEDIATE;")
        try:
            cursor = await db.execute("DELETE FROM tasks WHERE status = 'completed'")
            deleted_count = cursor.rowcount
            if deleted_count > 0:
                await _reindex_remaining_tasks(db)
            await db.commit()
            return {"status": "purged", "count": deleted_count}
        except Exception:
            await db.rollback()
            raise

@app.post("/api/settings/name")
async def update_app_name(payload: AppNameUpdate):
    try:
        clean_name = write_config_app_name_atomic(payload.name)
        app.title = clean_name
        return {"status": "success", "app_name": clean_name}
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

# Scratchpad Endpoints
@app.get("/api/notes")
async def get_notes():
    async with aiosqlite.connect(database.DB_FILE) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute("SELECT content, updated_at FROM notes WHERE id = 'default'") as cur:
            row = await cur.fetchone()
            return dict(row) if row else {"content": "", "updated_at": ""}

@app.put("/api/notes")
async def save_notes(payload: NoteUpdate):
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    async with aiosqlite.connect(database.DB_FILE) as db:
        await db.execute("UPDATE notes SET content = ?, updated_at = ? WHERE id = 'default'", (payload.content, now))
        await db.commit()
        return {"status": "saved", "updated_at": now}
