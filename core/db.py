"""core/db.py — storage: entries, kinds, items and the change log.

Every write goes through `_write`, which records the before/after row in
`change_log` so that any change (by the user or an agent) can be undone.
There is no in-memory copy: each call reads SQLite.
"""

from __future__ import annotations

import io
import json
import os
import re
import sqlite3
import urllib.parse
import uuid
import zipfile
from contextlib import contextmanager
from datetime import date, datetime, timedelta
from pathlib import Path

from core import documents

# ZZZMEMO_DB points a local dev server at a copy (see dev.py); files live beside it.
DB_FILE = Path(os.environ.get("ZZZMEMO_DB") or Path(__file__).parent.parent / "data" / "qcatch.db")

ENTRY_STATES = {"new", "done", "review"}
KIND_STATUSES = {"active", "proposed", "rejected"}
ITEM_STATUSES = {"open", "done", "trashed"}
# "document": a text written in the app's editor (Markdown), shown as a page
# and exported as a Word file
FIELD_TYPES = {"text", "date", "choice", "number", "bool", "file", "document", "url"}
MAX_DOCUMENT_BYTES = 1024 * 1024
SYNC_MAX_BYTES = 5 * 1024 * 1024

# Files (reports, scripts) live next to the DB, not in it: the change log keeps
# whole rows, so a file inside a row would be copied into the log on every edit.
# A stored file is never rewritten; a new version is a new file id.
FILE_TYPES = {
    "html": "text/html; charset=utf-8", "pdf": "application/pdf",
    "png": "image/png", "jpg": "image/jpeg", "gif": "image/gif", "webp": "image/webp",
    "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    "md": "text/markdown; charset=utf-8", "txt": "text/plain; charset=utf-8",
}
# Word, Markdown and text files are shown as pages made from them (core/documents.py)
PAGE_TYPES = {"docx", "md", "txt"}
_SAME_TYPE = {"htm": "html", "jpeg": "jpg", "markdown": "md"}
# first bytes of each binary type, so a renamed file is refused
_MAGIC = {"pdf": (b"%PDF-",), "png": (b"\x89PNG\r\n\x1a\n",), "jpg": (b"\xff\xd8\xff",),
          "gif": (b"GIF87a", b"GIF89a"), "docx": (b"PK\x03\x04",)}
MAX_FILE_BYTES = 25 * 1024 * 1024
_FILE_ID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\.(" + "|".join(FILE_TYPES) + r")$")

_SCHEMA = """
CREATE TABLE IF NOT EXISTS entries (
    id TEXT PRIMARY KEY,
    body TEXT NOT NULL,
    day TEXT NOT NULL,
    created_at TEXT NOT NULL,
    source TEXT NOT NULL DEFAULT 'web',
    state TEXT NOT NULL DEFAULT 'new'
);
CREATE INDEX IF NOT EXISTS entries_day ON entries(day);

CREATE TABLE IF NOT EXISTS kinds (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL UNIQUE,
    fields TEXT NOT NULL DEFAULT '[]',
    status TEXT NOT NULL DEFAULT 'active',
    created_at TEXT NOT NULL,
    created_by TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS items (
    id TEXT PRIMARY KEY,
    kind_id TEXT NOT NULL REFERENCES kinds(id),
    title TEXT NOT NULL,
    body TEXT NOT NULL DEFAULT '',
    fields TEXT NOT NULL DEFAULT '{}',
    status TEXT NOT NULL DEFAULT 'open',
    due TEXT,
    entry_id TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    completed_at TEXT
);
CREATE INDEX IF NOT EXISTS items_kind ON items(kind_id, status);

-- When the user last opened an item's file. Not in change_log: opening is not
-- a change to undo, and it would bury real changes in the log.
CREATE TABLE IF NOT EXISTS opened (
    item_id TEXT PRIMARY KEY,
    at TEXT NOT NULL
);

-- What a page saved in its localStorage (answers in a workbook, checked
-- boxes). Not in change_log: a page saves on every keystroke.
CREATE TABLE IF NOT EXISTS page_state (
    item_id TEXT PRIMARY KEY,
    data TEXT NOT NULL,
    at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS change_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    at TEXT NOT NULL,
    actor TEXT NOT NULL,
    table_name TEXT NOT NULL,
    row_id TEXT NOT NULL,
    op TEXT NOT NULL,
    before TEXT,
    after TEXT,
    undone INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS change_log_row ON change_log(table_name, row_id);
"""

_IMPORTANCE = {"name": "重要度", "type": "choice", "options": ["高", "中", "低"]}
_CATEGORY = {
    "name": "分類",
    "type": "choice",
    "options": ["仕事", "プライベート", "買い物", "学習", "その他"],
}
DEFAULT_KINDS = [
    ("タスク", [_IMPORTANCE, _CATEGORY]),
    ("メモ", []),
    ("欲しい物", []),
    ("チェックリスト", []),
]

_JSON_COLS = {"fields", "proposed_fields", "review"}
# Columns added after the first release. Rows in older log entries lack them,
# so undo fills these defaults in before comparing or restoring.
_ADDED_COLS = {
    # file_at: when the item's file was last changed before it was uploaded
    # (its modified time on the agent's machine), shown as the document's date
    "items": {
        "pinned": ("INTEGER NOT NULL DEFAULT 0", 0),
        "file_at": ("TEXT", None),
        "agent_updated_at": ("TEXT", None),
        "ack_at": ("TEXT", None),
        "snooze_until": ("TEXT", None),
    },
    "kinds": {"proposed_fields": ("TEXT", None), "main": ("INTEGER NOT NULL DEFAULT 0", 0)},
    # review: when an agent leaves a line for the user to decide, the question
    # and the choices it offers; `chosen` is added once the user picks one
    "entries": {"review": ("TEXT", None)},
}
_TABLES = {"entries", "kinds", "items"}


class NotFound(Exception):
    pass


class Invalid(Exception):
    pass


class Conflict(Exception):
    pass


class Forbidden(Exception):
    pass


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def _conn() -> sqlite3.Connection:
    DB_FILE.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(DB_FILE))
    conn.execute("PRAGMA journal_mode=WAL")
    conn.row_factory = sqlite3.Row
    return conn


@contextmanager
def _tx():
    """One transaction: commit on success, roll back on error, always close."""
    conn = _conn()
    try:
        with conn:
            yield conn
    finally:
        conn.close()


def _row(r: sqlite3.Row | None) -> dict | None:
    if r is None:
        return None
    d = dict(r)
    for k in _JSON_COLS & d.keys():
        d[k] = json.loads(d[k]) if d[k] is not None else None
    return d


def _get(conn: sqlite3.Connection, table: str, row_id: str) -> dict:
    d = _row(conn.execute(f"SELECT * FROM {table} WHERE id=?", (row_id,)).fetchone())
    if d is None:
        raise NotFound(f"{table}/{row_id}")
    return d


def _write(conn, actor: str, table: str, op: str, before: dict | None, after: dict | None) -> None:
    """Apply one insert/update/delete and record it in change_log."""
    assert table in _TABLES
    row = after if after is not None else before
    if after is not None:
        stored = {k: json.dumps(v, ensure_ascii=False) if k in _JSON_COLS else v for k, v in after.items()}
        cols = ",".join(stored)
        conn.execute(
            f"INSERT OR REPLACE INTO {table} ({cols}) VALUES ({','.join('?' * len(stored))})",
            tuple(stored.values()),
        )
    else:
        conn.execute(f"DELETE FROM {table} WHERE id=?", (before["id"],))
    conn.execute(
        "INSERT INTO change_log (at, actor, table_name, row_id, op, before, after) VALUES (?,?,?,?,?,?,?)",
        (
            _now(),
            actor,
            table,
            row["id"],
            op,
            json.dumps(before, ensure_ascii=False) if before is not None else None,
            json.dumps(after, ensure_ascii=False) if after is not None else None,
        ),
    )


def init() -> None:
    with _tx() as conn:
        conn.executescript(_SCHEMA)
        added = set()
        for table, cols in _ADDED_COLS.items():
            have = {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}
            for col, (decl, _) in cols.items():
                if col not in have:
                    conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} {decl}")
                    added.add((table, col))
        # Once, when `main` arrives: タスク and kinds holding files become the
        # main kinds (the big buttons in 一覧); the user can change it there.
        if ("kinds", "main") in added:
            for r in conn.execute("SELECT * FROM kinds").fetchall():
                k = _row(r)
                if k["name"] == "タスク" or any(f.get("type") == "file" for f in k["fields"]):
                    _write(conn, "system", "kinds", "update", k, {**k, "main": 1})
        if conn.execute("SELECT COUNT(*) FROM kinds").fetchone()[0] == 0:
            for name, fields in DEFAULT_KINDS:
                _write(conn, "system", "kinds", "create", None, {
                    "id": str(uuid.uuid4()), "name": name, "fields": fields,
                    "status": "active", "created_at": _now(), "created_by": "system",
                    "main": 1 if name == "タスク" else 0,
                })


# ── entries ───────────────────────────────────────────────────────────────────


def add_entries(text: str, actor: str, source: str = "web", day: str | None = None) -> list[dict]:
    """Store each non-empty line of `text` as one entry."""
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    if not lines:
        raise Invalid("empty entry")
    day = day or date.today().isoformat()
    _check_day(day)
    out = []
    with _tx() as conn:
        for ln in lines:
            e = {"id": str(uuid.uuid4()), "body": ln, "day": day,
                 "created_at": _now(), "source": source, "state": "new"}
            _write(conn, actor, "entries", "create", None, e)
            out.append(e)
    return out


def list_entries(day: str | None = None, state: str | None = None, limit: int = 200) -> list[dict]:
    sql, args = "SELECT * FROM entries WHERE 1=1", []
    if day:
        sql += " AND day=?"
        args.append(day)
    if state:
        sql += " AND state=?"
        args.append(state)
    sql += " ORDER BY day DESC, created_at, rowid LIMIT ?"
    args.append(limit)
    with _tx() as conn:
        return [_row(r) for r in conn.execute(sql, args)]


def update_entry(entry_id: str, changes: dict, actor: str) -> dict:
    if "state" in changes and changes["state"] not in ENTRY_STATES:
        raise Invalid(f"state must be one of {sorted(ENTRY_STATES)}")
    if "body" in changes and not str(changes["body"]).strip():
        raise Invalid("empty entry")
    if "day" in changes:
        _check_day(changes["day"])
    with _tx() as conn:
        # a line left for the user carries the question and its choices, or the
        # review screen would show it with nothing to press
        if changes.get("state") == "review" and changes.get("review") is None:
            raise Invalid("state review needs a review: a question and 2 to 4 options")
        if changes.get("review") is not None:
            changes = {**changes, "review": _check_review(conn, changes["review"])}
        before = _get(conn, "entries", entry_id)
        after = {**before, **changes}
        _write(conn, actor, "entries", "update", before, after)
    return after


def _check_review(conn, r) -> dict:
    """A question and 2-4 choices. A choice with `kind` files the line as an
    item of that kind; one without only marks the line sorted."""
    if not isinstance(r, dict) or not str(r.get("question") or "").strip():
        raise Invalid("review needs a question")
    opts = r.get("options")
    if not isinstance(opts, list) or not 2 <= len(opts) <= 4:
        raise Invalid("review needs 2 to 4 options")
    out = []
    for o in opts:
        if not isinstance(o, dict) or not str(o.get("label") or "").strip():
            raise Invalid("each option needs a label")
        if set(o) - {"label", "kind", "title", "due", "fields", "body"}:
            raise Invalid(f"unknown keys in option: {sorted(set(o) - {'label', 'kind', 'title', 'due', 'fields', 'body'})}")
        if o.get("kind"):
            if not str(o.get("title") or "").strip():
                raise Invalid("an option that files an item needs a title")
            _check_values(_resolve_kind(conn, o["kind"]), o.get("fields") or {})
            _check_due(o.get("due"))
        elif set(o) - {"label"}:
            raise Invalid("an option without a kind takes only a label")
        out.append(o)
    return {"question": r["question"].strip(), "options": out}


def choose_review(entry_id: str, index: int, actor: str) -> dict:
    """Carry out one of the choices an agent left on a line: file the item it
    describes (if any) and mark the line sorted, in one transaction."""
    with _tx() as conn:
        before = _get(conn, "entries", entry_id)
        r = before.get("review")
        if before["state"] != "review" or not r:
            raise Invalid("this line is not waiting for a decision")
        if not 0 <= index < len(r["options"]):
            raise Invalid("no such option")
        o = r["options"][index]
        item = None
        if o.get("kind"):
            item = _add_item(conn, {**o, "entry_id": entry_id}, actor)
        after = {**before, "state": "done", "review": {**r, "chosen": index}}
        _write(conn, actor, "entries", "update", before, after)
    return {"entry": after, "item": item}


def delete_entry(entry_id: str, actor: str) -> None:
    with _tx() as conn:
        _write(conn, actor, "entries", "delete", _get(conn, "entries", entry_id), None)


# ── kinds ─────────────────────────────────────────────────────────────────────


def _check_fields_def(fields: list) -> None:
    names = set()
    for f in fields:
        if not isinstance(f, dict) or not f.get("name"):
            raise Invalid("each field needs a name")
        if f.get("type") not in FIELD_TYPES:
            raise Invalid(f"field type must be one of {sorted(FIELD_TYPES)}")
        if f["type"] == "choice" and not f.get("options"):
            raise Invalid(f"choice field '{f['name']}' needs options")
        # optional: a short icon (an emoji) per option, shown with the option
        icons = f.get("icons")
        if icons is not None and not (
            f["type"] == "choice" and isinstance(icons, dict)
            and all(k in f["options"] and isinstance(v, str) and 0 < len(v) <= 8 for k, v in icons.items())
        ):
            raise Invalid(f"icons of '{f['name']}' must map its options to short strings")
        if f["name"] in names:
            raise Invalid(f"duplicate field '{f['name']}'")
        names.add(f["name"])


def list_kinds(status: str | None = None) -> list[dict]:
    with _tx() as conn:
        if status:
            rows = conn.execute("SELECT * FROM kinds WHERE status=? ORDER BY created_at", (status,))
        else:
            rows = conn.execute("SELECT * FROM kinds ORDER BY created_at")
        return [_row(r) for r in rows]


def add_kind(name: str, fields: list, actor: str, status: str) -> dict:
    name = name.strip()
    if not name:
        raise Invalid("kind name is empty")
    _check_fields_def(fields)
    k = {"id": str(uuid.uuid4()), "name": name, "fields": fields,
         "status": status, "created_at": _now(), "created_by": actor, "proposed_fields": None}
    with _tx() as conn:
        if conn.execute("SELECT 1 FROM kinds WHERE name=?", (name,)).fetchone():
            raise Conflict(f"kind '{name}' already exists")
        _write(conn, actor, "kinds", "create", None, k)
    return k


def update_kind(kind_id: str, changes: dict, actor: str) -> dict:
    if "status" in changes and changes["status"] not in KIND_STATUSES:
        raise Invalid(f"status must be one of {sorted(KIND_STATUSES)}")
    if "fields" in changes:
        _check_fields_def(changes["fields"])
    if changes.get("proposed_fields") is not None:
        _check_fields_def(changes["proposed_fields"])
    with _tx() as conn:
        before = _get(conn, "kinds", kind_id)
        after = {**before, **changes}
        _write(conn, actor, "kinds", "update", before, after)
    return after


def decide_kind(kind_id: str, approve: bool, actor: str) -> dict:
    """Approve or reject what is waiting on a kind: the kind itself when it was
    proposed, otherwise a proposed change to its fields. The user does this in
    確認; an agent may do it when the user tells it to. The log keeps who."""
    with _tx() as conn:
        before = _get(conn, "kinds", kind_id)
        if before["status"] == "proposed":
            after = {**before, "status": "active" if approve else "rejected"}
        elif before["proposed_fields"] is not None:
            after = {**before, "proposed_fields": None}
            if approve:
                _check_fields_def(before["proposed_fields"])
                after["fields"] = before["proposed_fields"]
        else:
            raise Conflict(f"nothing is waiting on '{before['name']}'")
        _write(conn, actor, "kinds", "update", before, after)
    return after


def set_main_kind(kind_id: str, main: bool, actor: str) -> dict:
    """Whether a kind gets a big card in 一覧 (a display preference)."""
    with _tx() as conn:
        before = _get(conn, "kinds", kind_id)
        after = {**before, "main": int(bool(main))}
        _write(conn, actor, "kinds", "update", before, after)
    return after


def delete_kind(kind_id: str, actor: str) -> None:
    with _tx() as conn:
        before = _get(conn, "kinds", kind_id)
        if conn.execute("SELECT 1 FROM items WHERE kind_id=? LIMIT 1", (kind_id,)).fetchone():
            raise Conflict("kind still has items")
        _write(conn, actor, "kinds", "delete", before, None)


# ── items ─────────────────────────────────────────────────────────────────────


def _check_day(s: str) -> None:
    try:
        date.fromisoformat(s)
    except (TypeError, ValueError):
        raise Invalid(f"not a date: {s!r}")


def _check_due(s: str | None) -> None:
    if s is None:
        return
    try:
        datetime.fromisoformat(s)
    except (TypeError, ValueError):
        raise Invalid(f"not a date/time: {s!r}")


def _check_values(kind: dict, values: dict) -> None:
    defs = {f["name"]: f for f in kind["fields"]}
    for name, v in values.items():
        f = defs.get(name)
        if f is None:
            raise Invalid(f"kind '{kind['name']}' has no field '{name}'")
        if v is None:
            continue
        t = f["type"]
        ok = (
            (t == "text" and isinstance(v, str))
            or (t == "number" and isinstance(v, (int, float)) and not isinstance(v, bool))
            or (t == "bool" and isinstance(v, bool))
            or (t == "choice" and v in f["options"])
        )
        if t == "date" and isinstance(v, str):
            _check_day(v)
            ok = True
        if t == "file" and isinstance(v, str):
            file_path(v)
            ok = True
        if t == "document" and isinstance(v, str):
            if len(v.encode()) > MAX_DOCUMENT_BYTES:
                raise Invalid(f"document '{name}' is larger than 1 MB")
            ok = True
        if t == "url" and isinstance(v, str):
            p = urllib.parse.urlparse(v)
            if p.scheme in ("http", "https") and p.netloc:
                ok = True
        if not ok:
            raise Invalid(f"bad value for field '{name}' ({t}): {v!r}")


def _resolve_kind(conn, kind: str) -> dict:
    """Accept a kind id or a kind name; only active kinds can hold items."""
    r = conn.execute("SELECT * FROM kinds WHERE id=? OR name=?", (kind, kind)).fetchone()
    if r is None:
        raise Invalid(f"unknown kind '{kind}'")
    k = _row(r)
    if k["status"] != "active":
        raise Invalid(f"kind '{k['name']}' is {k['status']}, not active")
    return k


def list_items(kind: str | None = None, status: str | None = "open", q: str | None = None,
               due_before: str | None = None, limit: int = 500) -> list[dict]:
    sql = ("SELECT items.*, opened.at AS opened_at FROM items JOIN kinds ON kinds.id=items.kind_id"
           " LEFT JOIN opened ON opened.item_id=items.id WHERE 1=1")
    args: list = []
    if kind:
        sql += " AND (kinds.id=? OR kinds.name=?)"
        args += [kind, kind]
    if status:
        sql += " AND items.status=?"
        args.append(status)
    if q:
        sql += " AND (items.title LIKE ? OR items.body LIKE ?)"
        args += [f"%{q}%", f"%{q}%"]
    if due_before:
        sql += " AND items.due IS NOT NULL AND items.due < ?"
        args.append(due_before)
    sql += " ORDER BY items.due IS NULL, items.due, items.created_at LIMIT ?"
    args.append(limit)
    with _tx() as conn:
        return [_row(r) for r in conn.execute(sql, args)]


def get_item(item_id: str) -> dict:
    with _tx() as conn:
        return _get(conn, "items", item_id)


def item_document(item_id: str) -> tuple[str, str]:
    """The title and the text of an item's written document."""
    with _tx() as conn:
        item = _get(conn, "items", item_id)
        kind = _get(conn, "kinds", item["kind_id"])
    f = next((f for f in kind["fields"] if f["type"] == "document"), None)
    if f is None:
        raise Invalid(f"kind '{kind['name']}' has no document field")
    return item["title"], item["fields"].get(f["name"]) or ""


def _check_time(s: str | None) -> None:
    if s is None:
        return
    try:
        datetime.fromisoformat(s)
    except (TypeError, ValueError):
        raise Invalid(f"not a date or time: {s!r}")


def add_item(data: dict, actor: str) -> dict:
    with _tx() as conn:
        return _add_item(conn, data, actor)


def _add_item(conn, data: dict, actor: str) -> dict:
    title = (data.get("title") or "").strip()
    if not title:
        raise Invalid("title is empty")
    values = data.get("fields") or {}
    _check_due(data.get("due"))
    _check_time(data.get("file_at"))
    kind = _resolve_kind(conn, data.get("kind") or "")
    _check_values(kind, values)
    if data.get("entry_id"):
        _get(conn, "entries", data["entry_id"])
    now = _now()
    it = {"id": str(uuid.uuid4()), "kind_id": kind["id"], "title": title,
          "body": data.get("body") or "", "fields": values, "status": "open",
          "due": data.get("due"), "entry_id": data.get("entry_id"),
          "created_at": now, "updated_at": now, "completed_at": None, "pinned": 0,
          "file_at": data.get("file_at"),
          "agent_updated_at": now if actor not in ("human", "system") else None,
          "ack_at": None, "snooze_until": None}
    _write(conn, actor, "items", "create", None, it)
    return it


def update_item(item_id: str, changes: dict, actor: str) -> dict:
    if "status" in changes and changes["status"] not in ITEM_STATUSES:
        raise Invalid(f"status must be one of {sorted(ITEM_STATUSES)}")
    if "title" in changes and not str(changes["title"]).strip():
        raise Invalid("title is empty")
    _check_due(changes.get("due"))
    _check_time(changes.get("file_at"))
    if "pinned" in changes:
        changes = {**changes, "pinned": int(bool(changes["pinned"]))}
    with _tx() as conn:
        before = _get(conn, "items", item_id)
        after = {**before, **{k: v for k, v in changes.items() if k != "kind"}}
        if "kind" in changes:
            after["kind_id"] = _resolve_kind(conn, changes["kind"])["id"]
        kind = _get(conn, "kinds", after["kind_id"])
        if "kind" in changes and after["kind_id"] != before["kind_id"]:
            # values of the old kind's fields do not carry over; the log keeps them
            after["fields"] = changes.get("fields") or {}
        elif "fields" in changes:
            after["fields"] = {**before["fields"], **changes["fields"]}
        _check_values(kind, after["fields"])
        now = _now()
        if after["status"] == "done" and before["status"] != "done":
            after["completed_at"] = now
        elif after["status"] != "done":
            after["completed_at"] = None
        if actor not in ("human", "system") and after["status"] == "open":
            if any(after.get(k) != before.get(k) for k in ("title", "body", "fields", "due", "file_at", "kind_id")):
                after["agent_updated_at"] = now
        after["updated_at"] = now
        _write(conn, actor, "items", "update", before, after)
    return after


def ack_item(item_id: str, actor: str, ack: bool = True) -> dict:
    """Mark an item acknowledged on the home screen (or clear the mark).
    Does not touch updated_at so stale-item age stays accurate."""
    with _tx() as conn:
        before = _get(conn, "items", item_id)
        after = {**before, "ack_at": _now() if ack else None}
        _write(conn, actor, "items", "update", before, after)
    return after


def snooze_item(item_id: str, actor: str, days: int = 7, until: str | None = None, clear: bool = False) -> dict:
    """Hide a stale reminder until `until` (or `days` ahead). Does not touch updated_at."""
    if clear:
        target = None
    elif until is not None:
        _check_day(until)
        target = until
    else:
        if isinstance(days, bool) or not isinstance(days, int) or not (1 <= days <= 365):
            raise Invalid("days must be between 1 and 365")
        target = (date.today() + timedelta(days=days)).isoformat()
    with _tx() as conn:
        before = _get(conn, "items", item_id)
        after = {**before, "snooze_until": target}
        _write(conn, actor, "items", "update", before, after)
    return after


# ── files ─────────────────────────────────────────────────────────────────────


def _files_dir() -> Path:
    return DB_FILE.parent / "files"


def save_file(data: bytes, filename: str) -> str:
    """Store a file and return its new id (uuid + extension)."""
    ext = Path(filename).suffix.lower().lstrip(".")
    ext = _SAME_TYPE.get(ext, ext)
    if ext not in FILE_TYPES:
        raise Invalid(f"only {', '.join(sorted(FILE_TYPES))} files are accepted")
    if not data:
        raise Invalid("empty file")
    if len(data) > MAX_FILE_BYTES:
        raise Invalid(f"file is larger than {MAX_FILE_BYTES // (1024 * 1024)} MB")
    head = data[:2048].lstrip(b"\xef\xbb\xbf \t\r\n").lower()
    if ext in _MAGIC and not data.startswith(_MAGIC[ext]):
        raise Invalid(f"not a {ext} file")
    if ext == "webp" and not (data[:4] == b"RIFF" and data[8:12] == b"WEBP"):
        raise Invalid("not a webp file")
    if ext == "docx":
        try:
            with zipfile.ZipFile(io.BytesIO(data)) as z:
                z.getinfo("word/document.xml")
        except (zipfile.BadZipFile, KeyError):
            raise Invalid("not a Word (.docx) file")
    if ext in ("md", "txt"):
        if b"\x00" in data:
            raise Invalid("not a text file (UTF-8 or Shift_JIS)")
        try:
            documents.decode_text(data)
        except UnicodeDecodeError:
            raise Invalid("not a text file (UTF-8 or Shift_JIS)")
    if ext == "html" and not head.startswith((b"<!doctype html", b"<html")):
        raise Invalid("not an HTML document (must start with <!DOCTYPE html> or <html>)")
    file_id = f"{uuid.uuid4()}.{ext}"
    d = _files_dir()
    d.mkdir(parents=True, exist_ok=True)
    tmp = d / (file_id + ".part")
    tmp.write_bytes(data)
    tmp.rename(d / file_id)
    return file_id


def file_path(file_id: str) -> Path:
    if not isinstance(file_id, str) or not _FILE_ID.match(file_id):
        raise Invalid(f"not a file id: {file_id!r}")
    p = _files_dir() / file_id
    if not p.is_file():
        raise NotFound(f"files/{file_id}")
    return p


# ── today / log ───────────────────────────────────────────────────────────────


def mark_opened(item_id: str) -> None:
    with _tx() as conn:
        _get(conn, "items", item_id)
        conn.execute("INSERT OR REPLACE INTO opened (item_id, at) VALUES (?, ?)", (item_id, _now()))


MAX_PAGE_STATE_BYTES = 1024 * 1024


def item_for_file(file_id: str) -> str | None:
    """The id of an item whose field holds this file, or None."""
    with _tx() as conn:
        for r in conn.execute("SELECT id, fields FROM items WHERE fields LIKE ? ORDER BY status='open' DESC",
                              (f'%"{file_id}"%',)):
            if file_id in json.loads(r["fields"]).values():
                return r["id"]
    return None


def get_page_state(item_id: str) -> dict:
    with _tx() as conn:
        r = conn.execute("SELECT data FROM page_state WHERE item_id=?", (item_id,)).fetchone()
    return json.loads(r["data"]) if r else {}


def set_page_state(item_id: str, data: dict) -> None:
    if not all(isinstance(k, str) and isinstance(v, str) for k, v in data.items()):
        raise Invalid("page state keys and values must be strings")
    text = json.dumps(data, ensure_ascii=False)
    if len(text.encode()) > MAX_PAGE_STATE_BYTES:
        raise Invalid("page state is larger than 1 MB")
    with _tx() as conn:
        _get(conn, "items", item_id)
        conn.execute("INSERT OR REPLACE INTO page_state (item_id, data, at) VALUES (?, ?, ?)",
                     (item_id, text, _now()))


def reading(limit: int = 6) -> list[dict]:
    """Open items that hold a file, document, URL, or local path: pinned first,
    then the most recently opened, then the newest. Each row carries `opened_at`."""
    read_fields: dict[str, list[str]] = {}
    for k in list_kinds("active"):
        names = [f["name"] for f in k["fields"]
                 if f["type"] in ("file", "document", "url")
                 or (f["type"] == "text" and f["name"] == "ローカルパス")]
        if any(f["type"] in ("file", "document", "url") for f in k["fields"]):
            read_fields[k["id"]] = names
    ids = list(read_fields)
    if not ids:
        return []
    with _tx() as conn:
        rows = conn.execute(
            "SELECT items.*, opened.at AS opened_at FROM items LEFT JOIN opened ON opened.item_id=items.id"
            f" WHERE items.status='open' AND items.kind_id IN ({','.join('?' * len(ids))})"
            " ORDER BY items.pinned DESC, opened.at IS NULL, opened.at DESC, items.created_at DESC",
            ids,
        )
        items = [_row(r) for r in rows]
    return [i for i in items if any(i["fields"].get(n) for n in read_fields[i["kind_id"]])][:limit]


def recent_agent_updates(days: int = 7, limit: int = 8) -> list[dict]:
    """Open items created or updated by an agent within `days` days that have
    not been acknowledged since that update."""
    cutoff = (datetime.now() - timedelta(days=days)).isoformat(timespec="seconds")
    sql = """
    WITH latest_agent AS (
        SELECT row_id, at, actor,
               ROW_NUMBER() OVER (PARTITION BY row_id ORDER BY id DESC) AS rn
        FROM change_log
        WHERE table_name='items'
          AND actor NOT IN ('human', 'system')
          AND undone=0
          AND (
              op='create'
              OR (op='update' AND COALESCE(json_extract(before, '$.updated_at'), '') != COALESCE(json_extract(after, '$.updated_at'), ''))
          )
    )
    SELECT items.*, opened.at AS opened_at,
           COALESCE(items.agent_updated_at, latest_agent.at) AS eff_agent_at,
           COALESCE(latest_agent.actor, 'agent') AS agent_actor
    FROM items
    LEFT JOIN opened ON opened.item_id = items.id
    LEFT JOIN latest_agent ON latest_agent.row_id = items.id AND latest_agent.rn = 1
    WHERE items.status = 'open'
      AND COALESCE(items.agent_updated_at, latest_agent.at) IS NOT NULL
      AND COALESCE(items.agent_updated_at, latest_agent.at) >= ?
      AND (items.ack_at IS NULL OR items.ack_at < COALESCE(items.agent_updated_at, latest_agent.at))
      -- the folder watcher's routine re-syncs are not news; new files show under 資料
      AND COALESCE(latest_agent.actor, '') != 'auto-classifier'
    ORDER BY eff_agent_at DESC, items.updated_at DESC
    LIMIT ?
    """
    with _tx() as conn:
        rows = conn.execute(sql, (cutoff, limit)).fetchall()
    out = []
    for r in rows:
        d = _row(r)
        d["agent_updated_at"] = d.pop("eff_agent_at")
        out.append(d)
    return out


def stale_items(stale_days: int = 14, due_horizon: str | None = None, limit: int = 5,
                kinds: tuple[str, ...] = ("タスク", "メモ", "欲しい物")) -> list[dict]:
    """Open items of `kinds` with no update for `stale_days` days, excluding items
    already in due_soon or snoozed past today."""
    if not kinds:
        return []
    cutoff = (datetime.now() - timedelta(days=stale_days)).isoformat(timespec="seconds")
    today_str = date.today().isoformat()
    placeholders = ",".join("?" * len(kinds))
    sql = (
        "SELECT items.*, opened.at AS opened_at FROM items"
        " JOIN kinds ON kinds.id = items.kind_id"
        " LEFT JOIN opened ON opened.item_id = items.id"
        f" WHERE items.status = 'open' AND kinds.name IN ({placeholders})"
        " AND items.updated_at < ?"
        " AND (items.snooze_until IS NULL OR items.snooze_until <= ?)"
    )
    args: list = [*kinds, cutoff, today_str]
    if due_horizon:
        sql += " AND (items.due IS NULL OR items.due >= ?)"
        args.append(due_horizon)
    sql += " ORDER BY items.updated_at ASC LIMIT ?"
    args.append(limit)
    now_dt = datetime.now()
    with _tx() as conn:
        rows = conn.execute(sql, args).fetchall()
    out = []
    for r in rows:
        d = _row(r)
        try:
            upd = datetime.fromisoformat(d["updated_at"])
            d["stale_days"] = max(0, (now_dt.date() - upd.date()).days)
        except (TypeError, ValueError):
            d["stale_days"] = stale_days
        out.append(d)
    return out


def today(days_ahead: int = 3, update_days: int = 7, stale_days: int = 14, stale_limit: int = 5) -> dict:
    d = date.today()
    horizon = (d + timedelta(days=days_ahead + 1)).isoformat()
    open_tasks = list_items(kind="タスク", status="open")
    return {
        "day": d.isoformat(),
        "entries": list_entries(day=d.isoformat()),
        "unsorted_count": len(list_entries(state="new")),
        "updates": recent_agent_updates(days=update_days),
        "due_soon": list_items(status="open", due_before=horizon),
        "stale": stale_items(stale_days=stale_days, due_horizon=horizon, limit=stale_limit),
        "open_tasks": open_tasks,
        "open_task_count": len(open_tasks),
        "reading": reading(),
        "review": len(list_kinds(status="proposed"))
        + sum(1 for k in list_kinds("active") if k["proposed_fields"] is not None),
    }


def list_log(limit: int = 100) -> list[dict]:
    with _tx() as conn:
        rows = conn.execute("SELECT * FROM change_log ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        d["before"] = json.loads(d["before"]) if d["before"] else None
        d["after"] = json.loads(d["after"]) if d["after"] else None
        out.append(d)
    return out


def undo(log_id: int, actor: str, by_agent: bool = False) -> dict:
    """Revert one change, provided the row has not been changed since."""
    with _tx() as conn:
        r = conn.execute("SELECT * FROM change_log WHERE id=?", (log_id,)).fetchone()
        if r is None:
            raise NotFound(f"log/{log_id}")
        if r["undone"]:
            raise Conflict("already undone")
        if r["table_name"] not in _TABLES:
            raise Invalid("cannot undo this change")
        if by_agent and r["table_name"] == "kinds":
            raise Forbidden("only the user can undo a change to kinds")
        table, row_id = r["table_name"], r["row_id"]
        before = json.loads(r["before"]) if r["before"] else None
        after = json.loads(r["after"]) if r["after"] else None
        defaults = {c: d for c, (_, d) in _ADDED_COLS.get(table, {}).items()}
        before = {**defaults, **before} if before is not None else None
        after = {**defaults, **after} if after is not None else None
        current = _row(conn.execute(f"SELECT * FROM {table} WHERE id=?", (row_id,)).fetchone())
        if current != after:
            raise Conflict("the row was changed after this; undo the later change first")
        if table == "kinds" and before is None and conn.execute(
            "SELECT 1 FROM items WHERE kind_id=? LIMIT 1", (row_id,)
        ).fetchone():
            raise Conflict("kind still has items")
        _write(conn, actor, table, "undo", current, before)
        conn.execute("UPDATE change_log SET undone=1 WHERE id=?", (log_id,))
    return {"undone": log_id, "table": table, "row_id": row_id}
