"""mcp_server.py — ZzzMemo tools for AI agents (MCP server and CLI)

The user writes raw lines ("entries") in the app; an agent later sorts them
into items of a kind (タスク, メモ, 欲しい物, ...). These tools wrap the v2 HTTP
API so an agent can do that sorting. The server holds no LLM: the thinking
happens in the agent.

Two ways to use the same tools:
  MCP server (needs `pip install mcp`):
      python mcp_server.py
  CLI, no extra packages (for slash commands, Codex, scripts):
      python mcp_server.py list                     # list tool names
      python mcp_server.py call list_unsorted '{}'
      python mcp_server.py call sort_entry '{"entry_id": "...", "kind": "タスク", "title": "..."}'

Configuration (environment variables):
  ZZZMEMO_BASE_URL   API base URL (default: https://zzzmemo.fly.dev)
  ZZZMEMO_API_KEY    the server's ZZZMEMO_API_KEY secret (sent as X-Api-Key)
  ZZZMEMO_ACTOR      name recorded in the change log (default: agent)

What an agent may do is decided by the server: it can add entries and items,
edit items, set an entry's state and undo those changes. A kind it adds stays
"proposed" until it is approved, in the app or with decide_proposal when the
user tells the agent to. Changing or deleting kinds directly and rewriting
what the user wrote are refused (HTTP 403).
"""

from __future__ import annotations

import base64
from datetime import datetime
import glob
import html
import json
import mimetypes
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Optional

BASE_URL = os.environ.get("ZZZMEMO_BASE_URL", "https://zzzmemo.fly.dev").rstrip("/")
API_KEY = os.environ.get("ZZZMEMO_API_KEY", "")
ACTOR = os.environ.get("ZZZMEMO_ACTOR", "agent")
# Windows' MIME table has no web fonts, so inlined fonts became application/octet-stream.
mimetypes.add_type("font/woff2", ".woff2")
mimetypes.add_type("font/woff", ".woff")
SYNC_MAX_BYTES = 5 * 1024 * 1024

TOOLS = []


def tool(fn):
    TOOLS.append(fn)
    return fn


def _req(method: str, path: str, body: Optional[dict] = None, query: Optional[dict] = None,
         raw: Optional[bytes] = None, binary: bool = False) -> Any:
    """Call the ZzzMemo HTTP API and return parsed JSON. `raw` sends bytes as
    is; `binary` returns the response bytes (a downloaded file)."""
    url = BASE_URL + urllib.parse.quote(path)
    if query:
        q = {k: v for k, v in query.items() if v is not None}
        if q:
            url += "?" + urllib.parse.urlencode(q)
    data = json.dumps(body).encode("utf-8") if body is not None else raw
    headers = {"Content-Type": "application/json" if raw is None else "application/octet-stream",
               "X-Actor": ACTOR}
    if API_KEY:
        headers["X-Api-Key"] = API_KEY
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            if binary:
                return resp.read()
            raw = resp.read().decode("utf-8")
            return json.loads(raw) if raw else {}
    except urllib.error.HTTPError as e:
        detail = e.read().decode("utf-8", "replace")
        try:
            detail = json.loads(detail).get("detail", detail)
        except (ValueError, AttributeError):
            pass
        raise RuntimeError(f"HTTP {e.code}: {detail}") from None
    except urllib.error.URLError as e:
        raise RuntimeError(f"cannot reach {BASE_URL}: {e.reason}") from None


def _out(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, indent=1)


def _entry(e: dict) -> dict:
    out = {k: e[k] for k in ("id", "body", "day", "state", "created_at")}
    if e.get("review"):
        out["review"] = e["review"]
    return out


def _item(i: dict, kinds: Optional[dict] = None) -> dict:
    out = {k: i[k] for k in ("id", "title", "status", "due", "fields", "body", "entry_id")}
    out["pinned"] = bool(i.get("pinned"))
    for k in ("file_at", "updated_at", "ack_at", "snooze_until", "agent_updated_at", "agent_actor", "stale_days"):
        if i.get(k) is not None:
            out[k] = i[k]
    if kinds is not None:
        out["kind"] = kinds.get(i["kind_id"], i["kind_id"])
    return out


def _kind_names() -> dict:
    return {k["id"]: k["name"] for k in _req("GET", "/api/kinds")["kinds"]}


def _drive_root() -> Optional[str]:
    env = os.environ.get("ZZZMEMO_DRIVE_ROOT", "").strip()
    if env:
        p = os.path.abspath(os.path.expanduser(env))
        return p if os.path.isdir(p) else None
    found = [p for p in sorted(glob.glob(os.path.expanduser("~/Library/CloudStorage/GoogleDrive-*/My Drive")))
             if os.path.isdir(p)]
    return found[0] if len(found) == 1 else None


def _drive_item_id(path: str) -> Optional[str]:
    try:
        r = subprocess.run(
            ["xattr", "-p", "com.google.drivefs.item-id#S", path],
            capture_output=True, text=True, timeout=5,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if r.returncode != 0:
        return None
    val = r.stdout.strip()
    return val or None


def _drive_url_for_path(path: str, wait_sec: int = 0) -> Optional[str]:
    deadline = time.monotonic() + max(0, wait_sec)
    while True:
        item_id = _drive_item_id(path)
        if item_id:
            if os.path.isdir(path):
                return f"https://drive.google.com/drive/folders/{item_id}"
            return f"https://drive.google.com/file/d/{item_id}/view"
        if time.monotonic() >= deadline:
            return None
        time.sleep(0.5)


def _display_path(path: str) -> str:
    home = os.path.abspath(os.path.expanduser("~"))
    ap = os.path.abspath(os.path.expanduser(path))
    if ap == home:
        return "~"
    if ap.startswith(home + os.sep):
        return "~" + ap[len(home):]
    return ap


# ── reading ───────────────────────────────────────────────────────────────────


@tool
def list_kinds() -> str:
    """List kinds (categories) with their fields. Only kinds whose status is
    "active" can hold items; "proposed" ones wait for the user's approval."""
    kinds = _req("GET", "/api/kinds")["kinds"]
    return _out([{k: x.get(k) for k in ("id", "name", "status", "fields", "proposed_fields")} for x in kinds])


@tool
def list_unsorted(limit: int = 200) -> str:
    """Lines the user wrote that no agent has sorted yet (state "new"), oldest
    day first. Each line's `day` is the day it was written for: resolve words
    like 明日 relative to that day, not to today."""
    entries = _req("GET", "/api/entries", query={"state": "new", "limit": limit})["entries"]
    entries.sort(key=lambda e: (e["day"], e["created_at"]))
    return _out([_entry(e) for e in entries])


@tool
def list_entries(day: Optional[str] = None, state: Optional[str] = None, limit: int = 200) -> str:
    """Lines the user wrote, filtered by day (YYYY-MM-DD) and/or state
    (new / done / review)."""
    entries = _req("GET", "/api/entries", query={"day": day, "state": state, "limit": limit})["entries"]
    return _out([_entry(e) for e in entries])


@tool
def list_items(kind: Optional[str] = None, status: str = "open", q: Optional[str] = None,
               due_before: Optional[str] = None) -> str:
    """List items. kind: name or id. status: open / done / trashed / all.
    q: text search in title and body. due_before: ISO date or datetime."""
    items = _req("GET", "/api/items", query={"kind": kind, "status": status, "q": q,
                                             "due_before": due_before})["items"]
    names = _kind_names()
    return _out([_item(i, names) for i in items])


@tool
def get_today() -> str:
    """Home screen summary: recent agent updates, pinned/recent reading items,
    due_soon, stale reminders, today's entries, and pending counts."""
    t = _req("GET", "/api/today")
    names = _kind_names()
    return _out({
        "day": t["day"],
        "updates": [_item(i, names) for i in t.get("updates", [])],
        "reading": [_item(i, names) for i in t.get("reading", [])],
        "due_soon": [_item(i, names) for i in t.get("due_soon", [])],
        "stale": [_item(i, names) for i in t.get("stale", [])],
        "entries": [_entry(e) for e in t.get("entries", [])],
        "unsorted_count": t.get("unsorted_count", 0),
        "open_task_count": t.get("open_task_count", len(t.get("open_tasks", []))),
        "open_tasks": [_item(i, names) for i in t.get("open_tasks", [])],
        "kinds_waiting_for_approval": t["review"],
    })


@tool
def recent_changes(limit: int = 20) -> str:
    """The change log, newest first. Use a log id with undo_change."""
    log = _req("GET", "/api/log", query={"limit": limit})["log"]
    out = []
    for entry in log:
        row = entry["after"] or entry["before"] or {}
        out.append({"id": entry["id"], "at": entry["at"], "actor": entry["actor"],
                    "table": entry["table_name"], "op": entry["op"],
                    "what": row.get("title") or row.get("body") or row.get("name"),
                    "undone": bool(entry["undone"])})
    return _out(out)


# ── writing ───────────────────────────────────────────────────────────────────


@tool
def sort_entry(entry_id: str, kind: str, title: str, due: Optional[str] = None,
               fields: Optional[dict] = None, body: str = "") -> str:
    """Turn one of the user's lines into an item and mark the line as sorted.
    kind: an active kind's name or id. due: ISO datetime such as
    2026-11-20T09:00:00 (use T00:00:00 when only the date is known), or omit.
    fields: values for the kind's fields only, e.g. {"重要度": "高"}."""
    item = _req("POST", "/api/items", {"kind": kind, "title": title, "due": due,
                                       "fields": fields or {}, "body": body, "entry_id": entry_id})
    _req("PATCH", f"/api/entries/{entry_id}", {"state": "done"})
    return _out({"item": _item(item), "entry": entry_id, "entry_state": "done"})


@tool
def mark_entry(entry_id: str, state: str, question: Optional[str] = None,
               options: Optional[list] = None) -> str:
    """Set a line's state without creating an item. state: "done" (nothing to
    file, e.g. a diary line), "review" (the user should decide), or "new".
    With "review", also give `question` (what the user must decide, naming the
    readings) and 2-4 `options`, each {"label": button text, "kind", "title",
    "due", "fields"} to file it as that item, or {"label"} alone to only mark
    the line sorted. The app shows them as buttons."""
    if state == "review" and not (question and options):
        raise ValueError('state "review" needs a question and 2-4 options')
    body: dict = {"state": state}
    if question or options:
        body["review"] = {"question": question, "options": options}
    return _out(_entry(_req("PATCH", f"/api/entries/{entry_id}", body)))


@tool
def choose_review_option(entry_id: str, index: int) -> str:
    """Carry out option `index` (0-based) of a line waiting in 判断待ち, as the
    app's button does. Use only when the user picked that option in the chat."""
    r = _req("POST", f"/api/entries/{entry_id}/choice", {"index": index})
    return _out({"entry": _entry(r["entry"]), "item": _item(r["item"]) if r["item"] else None})


@tool
def add_entries(text: str, day: Optional[str] = None) -> str:
    """Write lines on the user's behalf, one entry per line (day defaults to
    today). Use only when the user asks you to note something down."""
    return _out([_entry(e) for e in _req("POST", "/api/entries", {"body": text, "day": day})["entries"]])


@tool
def add_item(kind: str, title: str, due: Optional[str] = None,
             fields: Optional[dict] = None, body: str = "") -> str:
    """Create an item directly, not from a line (e.g. the user asked in chat)."""
    item = _req("POST", "/api/items", {"kind": kind, "title": title, "due": due,
                                       "fields": fields or {}, "body": body})
    return _out(_item(item))


@tool
def update_item(item_id: str, title: Optional[str] = None, status: Optional[str] = None,
                due: Optional[str] = None, clear_due: bool = False, kind: Optional[str] = None,
                fields: Optional[dict] = None, body: Optional[str] = None,
                pinned: Optional[bool] = None, file_at: Optional[str] = None) -> str:
    """Change an item. status: open / done / trashed. clear_due=true removes
    the due date. Changing kind drops the old kind's field values.
    pinned=true puts a file item at the top of the home screen's 資料 panel
    (the user's bookmarks use the same flag); body is also the user's memo.
    file_at (ISO date or time) is the date shown for a file item; add_file
    sets it from the file's modified time."""
    changes = {k: v for k, v in {"title": title, "status": status, "due": due, "kind": kind,
                                 "fields": fields, "body": body, "pinned": pinned,
                                 "file_at": file_at}.items() if v is not None}
    if clear_due:
        changes["due"] = None
    if not changes:
        raise RuntimeError("nothing to change")
    return _out(_item(_req("PATCH", f"/api/items/{item_id}", changes)))


@tool
def start_work_session(item_id: str, folder: str, brief: str) -> str:
    """On this Mac, start a background Claude Code session (`claude --bg`) that
    does one task too large for a sorting run: building or fixing something in
    `folder` (the task's topic folder). `brief` is self-contained: the goal in
    the user's words, the files, what done looks like. The session reports back
    into the item's body; a note with its id is added to the body now. Refused
    while another ZzzMemo session is working in the same folder."""
    from core import agent_runner

    item = _req("GET", f"/api/items/{item_id}")
    s = agent_runner.start_work_session(item_id, item["title"], folder, brief, os.path.abspath(__file__))
    note = (f"【Claudeが作業中 {datetime.now().date().isoformat()}】「{item['title']}」を別のセッションで進めています"
            f"（{s['cwd']}、id {s['id']}）。終わるとここに結果を書きます。")
    body = (item.get("body") or "").rstrip()
    _req("PATCH", f"/api/items/{item_id}", {"body": f"{body}\n\n{note}" if body else note})
    return _out(s)


@tool
def list_work_sessions() -> str:
    """The background sessions started for ZzzMemo tasks on this Mac, with their
    state (working / blocked = waiting for an answer / done)."""
    from core import agent_runner

    return _out(agent_runner.work_sessions())


@tool
def read_work_session(session_id: str) -> str:
    """What one of those sessions was asked (its brief) and its latest reply,
    as the app shows them when its row is opened."""
    from core import agent_runner

    return _out(agent_runner.work_session_detail(session_id))


@tool
def ack_item(item_id: str, ack: bool = True) -> str:
    """Mark an item acknowledged on the home screen (ack=true) or clear the
    acknowledgement (ack=false). Does not alter updated_at."""
    return _out(_item(_req("POST", f"/api/items/{item_id}/ack", {"ack": ack})))


@tool
def snooze_item(item_id: str, days: int = 7, until: Optional[str] = None,
                clear: bool = False) -> str:
    """Hide a stale reminder on the home screen for `days` days (default 7),
    until an ISO date `until` (YYYY-MM-DD), or clear with clear=true."""
    body: dict[str, Any] = {"days": days, "clear": clear}
    if until is not None:
        body["until"] = until
    return _out(_item(_req("POST", f"/api/items/{item_id}/snooze", body)))


# The server stores one file per item and serves it from an origin-less
# sandbox, so files next to the page (KaTeX, a shared stylesheet, 図/*.svg)
# would not load. add_file folds those local files into the page first.
_LOCAL = r"""(?!(?:[a-z][a-z0-9+.-]*:|//|#))([^"'<>]+)"""
_CSS_LINK = re.compile(r"""<link\b[^>]*\bhref=["']""" + _LOCAL + r"""["'][^>]*>""", re.I)
_SCRIPT = re.compile(r"""<script\b([^>]*)\bsrc=["']""" + _LOCAL + r"""["']([^>]*)>\s*</script>""", re.I)
_SRC = re.compile(r"""(<(?:img|source|image|video|audio)\b[^>]*\b(?:src|href)=["'])""" + _LOCAL + r"""(["'])""", re.I)
_CSS_URL = re.compile(r"""url\(\s*(["']?)""" + _LOCAL.replace("\"'", "\"')") + r"""\1\s*\)""", re.I)
# Every browser that runs the app reads woff2, so the woff/ttf fallbacks are dropped.
_FONT_FALLBACK = re.compile(r""",\s*url\([^)]*\.(?:woff|ttf|otf)["']?\)\s*format\([^)]*\)""", re.I)


def _local_file(base: str, ref: str) -> Optional[str]:
    p = os.path.normpath(os.path.join(base, urllib.parse.unquote(ref.split("#")[0].split("?")[0])))
    return p if os.path.isfile(p) else None


def _data_uri(p: str) -> str:
    mime = mimetypes.guess_type(p)[0] or "application/octet-stream"
    with open(p, "rb") as fh:
        return f"data:{mime};base64,{base64.b64encode(fh.read()).decode()}"


def _inline_css(css: str, base: str) -> str:
    if ".woff2" in css:
        css = _FONT_FALLBACK.sub("", css)

    def url(m):
        p = _local_file(base, m.group(2))
        return f'url("{_data_uri(p)}")' if p else m.group(0)
    return _CSS_URL.sub(url, css)


def _inline_assets(html: str, base: str) -> str:
    def link(m):
        p = _local_file(base, m.group(1))
        if not p or "stylesheet" not in m.group(0).lower():
            return m.group(0)
        with open(p, encoding="utf-8") as fh:
            css = _inline_css(fh.read(), os.path.dirname(p))
        return "<style>" + css.replace("</style", "<\\/style") + "</style>"

    def script(m):
        p = _local_file(base, m.group(2))
        if not p:
            return m.group(0)
        with open(p, encoding="utf-8") as fh:
            js = fh.read()
        return f"<script{m.group(1)}{m.group(3)}>" + js.replace("</script", "<\\/script") + "</script>"

    def src(m):
        p = _local_file(base, m.group(2))
        return m.group(1) + _data_uri(p) + m.group(3) if p else m.group(0)

    html = re.sub(r"(<style\b[^>]*>)(.*?)(</style>)",
                  lambda m: m.group(1) + _inline_css(m.group(2), base) + m.group(3), html, flags=re.S | re.I)
    return _SRC.sub(src, _SCRIPT.sub(script, _CSS_LINK.sub(link, html)))


@tool
def add_file(path: str, title: str, kind: str = "資料", fields: Optional[dict] = None,
             body: str = "", allow_large: bool = False) -> str:
    """Upload a local file (recommended <= 5 MB; hard cap 25 MB with allow_large=true)
    the user should read, such as a research report or an English script, and file it
    as an item of a kind with a "file" field. Accepted: HTML, PDF, PNG/JPEG/GIF/WebP
    images, Word (.docx), Markdown (.md) and plain text (.txt). If an open item of that
    kind already has this title, its file is replaced; otherwise a new item is created."""
    path = os.path.expanduser(path)
    # checked before uploading, so a refused item leaves no stray file behind
    k, file_field = _file_kind(kind)
    size = os.path.getsize(path)
    if not allow_large and size > SYNC_MAX_BYTES:
        mb = size / (1024 * 1024)
        raise RuntimeError(
            f"{os.path.basename(path)} is {mb:.1f} MB (> 5 MB). "
            "Use add_external_file(copy_to_drive=True) for Google Drive storage, "
            "or pass allow_large=True to upload directly (max 25 MB)."
        )
    file_id, file_at = _upload(path)
    values = {**(fields or {}), file_field: file_id}
    storage_field = next((f for f in k["fields"] if f["type"] == "choice" and f["name"] == "保管先"), None)
    if storage_field and "ZzzMemo" in (storage_field.get("options") or []):
        values.setdefault("保管先", "ZzzMemo")
    same = [i for i in _req("GET", "/api/items", query={"kind": k["id"], "q": title})["items"]
            if i["title"] == title]
    if same:
        changes = {"fields": values, "file_at": file_at}
        if body:
            changes["body"] = body
        item = _req("PATCH", f"/api/items/{same[0]['id']}", changes)
        return _out({"replaced": True, "item": _item(item)})
    item = _req("POST", "/api/items", {"kind": k["id"], "title": title, "fields": values, "body": body,
                                       "file_at": file_at})
    return _out({"replaced": False, "item": _item(item)})


def _copy_to_drive(src: str, subdir: Optional[str] = None) -> str:
    root = _drive_root()
    if not root:
        raise RuntimeError("Google Drive folder not found; set ZZZMEMO_DRIVE_ROOT or pass a path inside Google Drive")
    rel = os.path.join("Save", "ZzzMemo", subdir) if subdir else os.path.join("Save", "ZzzMemo")
    dest_dir = os.path.join(root, rel)
    os.makedirs(dest_dir, exist_ok=True)
    base = os.path.basename(src)
    dest = os.path.join(dest_dir, base)
    if os.path.exists(dest):
        if os.path.getsize(dest) == os.path.getsize(src) and int(os.path.getmtime(dest)) == int(os.path.getmtime(src)):
            return dest
        stem, ext = os.path.splitext(base)
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        dest = os.path.join(dest_dir, f"{stem}_{stamp}{ext}")
    shutil.copy2(src, dest)
    return dest


@tool
def add_external_file(path: Optional[str] = None, title: Optional[str] = None, url: Optional[str] = None,
                      storage: Optional[str] = None, kind: str = "資料", fields: Optional[dict] = None,
                      body: str = "", copy_to_drive: bool = False, drive_subdir: Optional[str] = None,
                      wait_for_drive_url: int = 10) -> str:
    """Register a Google Drive or local file in ZzzMemo without uploading the binary to Fly.io.
    If `path` is inside Google Drive (or copy_to_drive=true copies it to My Drive/Save/ZzzMemo),
    reads the Drive item id from macOS DriveFS xattr (`com.google.drivefs.item-id#S`) and fills
    the kind's `url` field, `保管先`, and `ローカルパス` when present."""
    if not path and not url:
        raise RuntimeError("specify path or url")
    k = _kind(kind)
    if k["status"] != "active":
        raise RuntimeError(f"kind '{k['name']}' is {k['status']}; the user must approve it in the app first")
    target_path = None
    file_at = None
    if path:
        p = os.path.abspath(os.path.expanduser(path))
        if not os.path.exists(p):
            raise RuntimeError(f"not found: {path}")
        target_path = _copy_to_drive(p, drive_subdir) if copy_to_drive else p
        file_at = _file_at(target_path)
        root = _drive_root()
        in_drive = bool(root and os.path.commonpath([target_path, root]) == root)
        if storage is None:
            storage = "Google Drive" if in_drive else "ローカル"
        if url is None and in_drive:
            url = _drive_url_for_path(target_path, wait_sec=wait_for_drive_url if copy_to_drive else 0)
        if not title:
            title = os.path.splitext(os.path.basename(target_path))[0].replace("_", " ")
    else:
        if storage is None and url and re.match(r"^https://(drive|docs)\.google\.com/", url):
            storage = "Google Drive"
        if not title:
            title = url

    values = dict(fields or {})
    url_field = next((f["name"] for f in k["fields"] if f["type"] == "url"), None)
    if url:
        if not url_field:
            raise RuntimeError(f"kind '{k['name']}' has no url field; propose one with propose_kind_change")
        values.setdefault(url_field, url)
    if target_path:
        path_field = next((f["name"] for f in k["fields"] if f["type"] == "text" and f["name"] == "ローカルパス"), None)
        if path_field:
            values.setdefault(path_field, _display_path(target_path))
    if storage:
        storage_field = next((f for f in k["fields"] if f["type"] == "choice" and f["name"] == "保管先"), None)
        if storage_field and storage in (storage_field.get("options") or []):
            values.setdefault("保管先", storage)

    same = [i for i in _req("GET", "/api/items", query={"kind": k["id"], "q": title})["items"]
            if i["title"] == title]
    if same:
        changes: dict[str, Any] = {"fields": values}
        if file_at:
            changes["file_at"] = file_at
        if body:
            changes["body"] = body
        item = _req("PATCH", f"/api/items/{same[0]['id']}", changes)
        replaced = True
    else:
        item = _req("POST", "/api/items", {"kind": k["id"], "title": title, "fields": values,
                                           "body": body, "file_at": file_at})
        replaced = False
    return _out({"replaced": replaced, "item": _item(item),
                 "drive_url_pending": bool(storage == "Google Drive" and not url)})


@tool
def export_document(item_id: str, path: str) -> str:
    """Save an item's written document (a kind with a "document" field, written
    in the app's editor as Markdown) as a Word file (.docx) at a local path.
    The same file as the app's Word button. To read or change the text itself,
    use list_items / update_item with the document field's name."""
    path = os.path.expanduser(path)
    data = _req("GET", f"/api/items/{item_id}/document.docx", binary=True)
    with open(path, "wb") as fh:
        fh.write(data)
    return _out({"saved": path, "bytes": len(data)})


def _file_kind(kind: str) -> tuple:
    """The active kind named `kind` and the name of its file field."""
    k = next((x for x in _req("GET", "/api/kinds")["kinds"] if kind in (x["id"], x["name"])), None)
    if k is None:
        raise RuntimeError(f"unknown kind '{kind}'")
    if k["status"] != "active":
        raise RuntimeError(f"kind '{k['name']}' is {k['status']}; the user must approve it in the app first")
    file_field = next((f["name"] for f in k["fields"] if f["type"] == "file"), None)
    if file_field is None:
        raise RuntimeError(f"kind '{k['name']}' has no file field; propose one with propose_kind")
    return k, file_field


def _file_at(path: str) -> str:
    # the document's date in the app: when the file was last changed here
    return datetime.fromtimestamp(os.path.getmtime(path)).isoformat(timespec="seconds")


def _upload(path: str) -> tuple:
    """Upload a local file; return (file id, file_at)."""
    with open(path, "rb") as fh:
        data = fh.read()
    if path.lower().endswith((".html", ".htm")):
        data = _inline_assets(data.decode("utf-8"), os.path.dirname(path)).encode("utf-8")
    uploaded = _req("POST", "/api/files", query={"name": os.path.basename(path)}, raw=data)
    return uploaded["id"], _file_at(path)


# What sync_folder last sent, per server and folder, so an unchanged file is
# not uploaded again and a deleted one can be found. Outside the repository.
SYNC_STATE = os.path.expanduser(os.environ.get("ZZZMEMO_SYNC_STATE", "~/.local/state/zzzmemo/sync.json"))
_TITLE = re.compile(r"<title\b[^>]*>(.*?)</title>", re.I | re.S)
_META = re.compile(r"<meta\b[^>]*>", re.I)


def _title_and_category(path: str) -> tuple:
    """The page's <title> (else the file name) and its zzzmemo-category mark."""
    stem = os.path.splitext(os.path.basename(path))[0]
    if not path.lower().endswith((".html", ".htm")):
        return stem.replace("_", " "), None
    with open(path, encoding="utf-8", errors="replace") as fh:
        page = fh.read()
    t = _TITLE.search(page)
    title = " ".join(html.unescape(t.group(1)).split()) if t else ""
    category = None
    for m in _META.finditer(page):
        if re.search(r"""\bname=["']zzzmemo-category["']""", m.group(0), re.I):
            c = re.search(r"""\bcontent=["']([^"']*)["']""", m.group(0), re.I)
            category = html.unescape(c.group(1)).strip() if c else None
    return title or stem.replace("_", " "), category


@tool
def sync_folder(folder: str = "~/myLife/reports", kind: str = "資料",
                default_category: str = "調べごと", max_bytes: int = SYNC_MAX_BYTES) -> str:
    """Bring the HTML and PDF files directly in a local folder (<= 5 MB by default)
    into a kind with a file field (default: ~/myLife/reports into 資料). Safe to run
    again: unchanged files are skipped and oversized files are listed in `too_large`."""
    folder = os.path.abspath(os.path.expanduser(folder))
    try:
        with open(SYNC_STATE, encoding="utf-8") as fh:
            state = json.load(fh)
    except FileNotFoundError:
        state = {}
    seen = state.setdefault(BASE_URL, {}).setdefault(folder, {})
    local = {}
    for name in sorted(os.listdir(folder)):
        stem, ext = os.path.splitext(name)
        ext = ext.lower()
        if not os.path.isfile(os.path.join(folder, name)) or ext not in (".html", ".htm", ".pdf"):
            continue
        if ext == ".pdf" and any(os.path.isfile(os.path.join(folder, stem + e)) for e in (".html", ".htm")):
            continue
        local[name] = os.path.join(folder, name)
    done = {"added": [], "replaced": [], "retitled": [], "marked_done": [],
            "skipped": [], "too_large": [], "unchanged": 0}
    items = k = file_field = choice = storage_field = None  # fetched only when something changed

    def load():
        nonlocal items, k, file_field, choice, storage_field
        if items is None:
            k, file_field = _file_kind(kind)
            choice = next((f for f in k["fields"] if f["type"] == "choice"), None)
            storage_field = next((f for f in k["fields"] if f["type"] == "choice" and f["name"] == "保管先"
                                  and "ZzzMemo" in (f.get("options") or [])), None)
            items = {i["id"]: i for i in _req("GET", "/api/items", query={"kind": k["id"], "status": "all"})["items"]}

    def save():
        os.makedirs(os.path.dirname(SYNC_STATE), exist_ok=True)
        with open(SYNC_STATE, "w", encoding="utf-8") as fh:
            json.dump(state, fh, ensure_ascii=False, indent=1)

    for name, path in local.items():
        prev = seen.get(name)
        mtime, size = _file_at(path), os.path.getsize(path)
        if prev and not prev.get("gone") and prev["mtime"] == mtime and prev["size"] == size:
            done["unchanged"] += 1
            continue
        if size > max_bytes:
            done["too_large"].append({"name": name, "mb": round(size / (1024 * 1024), 2)})
            continue
        title, category = _title_and_category(path)
        if category == "skip":
            done["skipped"].append(name)
            continue
        load()
        item = items.get(prev["item"]) if prev else None
        if item is None and not prev:
            claimed = {v["item"] for v in seen.values()}  # two pages with one <title> stay apart
            item = next((i for i in items.values() if i["title"] == title and i["status"] != "trashed"
                         and i["id"] not in claimed), None)
            if item and item.get("file_at") == mtime:
                # uploaded before by hand (add_file): only remember it
                seen[name] = {"item": item["id"], "mtime": mtime, "size": size, "title": title}
                save()
                done["unchanged"] += 1
                continue
        file_id, file_at = _upload(path)
        if item:
            changes = {"fields": {file_field: file_id}, "file_at": file_at}
            # follow a <title> changed here, not a title the user changed in the app
            if prev and prev.get("title") != title and item["title"] == prev.get("title"):
                changes["title"] = title
                done["retitled"].append(title)
            item = _req("PATCH", f"/api/items/{item['id']}", changes)
            done["replaced"].append(item["title"])
        else:
            values = {file_field: file_id}
            if choice:
                options = choice.get("options") or []
                pick = category if category in options else default_category
                if pick in options:
                    values[choice["name"]] = pick
            if storage_field:
                values[storage_field["name"]] = "ZzzMemo"
            item = _req("POST", "/api/items", {"kind": k["id"], "title": title, "fields": values,
                                               "file_at": file_at})
            done["added"].append(title)
        seen[name] = {"item": item["id"], "mtime": file_at, "size": size, "title": title}
        save()  # after each file, so a later failure does not upload this one again

    for name, prev in seen.items():
        if name in local or prev.get("gone"):
            continue
        load()
        item = items.get(prev["item"])
        if item and item["status"] == "open":
            _req("PATCH", f"/api/items/{item['id']}", {"status": "done"})
            done["marked_done"].append(item["title"])
        prev["gone"] = True
        save()
    return _out(done)


@tool
def propose_kind(name: str, fields: Optional[list] = None) -> str:
    """Propose a new kind. It stays "proposed" until it is approved (in the
    app, or with decide_proposal when the user tells you to), so mark the lines that need it as "review" in the meantime.
    fields: [{"name": "著者", "type": "text"}, {"name": "状態", "type":
    "choice", "options": ["未読", "読了"]}]; types: text, date, choice,
    number, bool, file (a file uploaded with add_file), document (a text
    written in the app's editor, Markdown; see export_document), url (an external HTTP/HTTPS link)."""
    k = _req("POST", "/api/kinds", {"name": name, "fields": fields or []})
    return _out({key: k[key] for key in ("id", "name", "status", "fields")})


@tool
def propose_kind_change(kind: str, fields: list) -> str:
    """Propose a new field list for an existing kind, e.g. more options for a
    choice field. Pass the whole list, not only the changes. The kind keeps
    its current fields until the proposal is approved (in the app, or with
    decide_proposal when the user tells you to).
    Keep every option that items already use."""
    k = _req("POST", f"/api/kinds/{_kind(kind)['id']}/proposal", {"fields": fields})
    return _out({key: k[key] for key in ("id", "name", "fields", "proposed_fields")})


def _kind(kind: str) -> dict:
    k = next((x for x in _req("GET", "/api/kinds")["kinds"] if kind in (x["id"], x["name"])), None)
    if k is None:
        raise RuntimeError(f"unknown kind '{kind}'")
    return k


@tool
def list_proposals() -> str:
    """What waits for a decision: kinds an agent proposed, and proposed
    changes to a kind's fields (with the current fields beside them). The same
    list the app shows in 確認."""
    out = []
    for k in _req("GET", "/api/kinds")["kinds"]:
        if k["status"] == "proposed":
            out.append({"kind": k["name"], "what": "new kind", "fields": k["fields"]})
        elif k.get("proposed_fields") is not None:
            out.append({"kind": k["name"], "what": "change fields", "now": k["fields"],
                        "proposed": k["proposed_fields"]})
    return _out(out)


@tool
def decide_proposal(kind: str, approve: bool) -> str:
    """Approve (approve=true) or reject what waits on a kind: the kind itself
    if it was proposed, otherwise its proposed field change. Do this only when
    the user has told you to in the conversation (e.g. "承認して"), never for
    your own proposal on your own judgment. The change log records you."""
    k = _req("POST", f"/api/kinds/{_kind(kind)['id']}/decision", {"approve": approve})
    return _out({key: k[key] for key in ("id", "name", "status", "fields", "proposed_fields")})


@tool
def set_main_kind(kind: str, main: bool) -> str:
    """Make a kind one of the big cards in 一覧 (main=true) or move it under
    ほかの種類 (main=false). A display preference; change it when the user asks."""
    k = _req("POST", f"/api/kinds/{_kind(kind)['id']}/main", {"main": main})
    return _out({key: k[key] for key in ("id", "name", "main")})


@tool
def undo_change(log_id: int) -> str:
    """Undo one change from recent_changes. Refused if the row changed again
    afterwards (undo the later change first) or if it is a change to kinds."""
    return _out(_req("POST", f"/api/log/{log_id}/undo"))


@tool
def classify_file(path: str, apply: bool = False, rules_path: Optional[str] = None) -> str:
    """Classify a local file using the auto-classification rules (JSON) and
    optionally file/update it in ZzzMemo without approval when apply=true."""
    from core import classifier

    rules = classifier.load_rules(rules_path)
    if not apply:
        return _out(classifier.classify_path(path, rules=rules))
    client = classifier.HttpApiClient(base_url=BASE_URL, api_key=API_KEY, actor=ACTOR)
    return _out(classifier.apply_classification(path, rules=rules, api_client=client))


@tool
def scan_watched_folders(rules_path: Optional[str] = None, dry_run: bool = False,
                         all_folders: bool = True) -> str:
    """Scan watched folders in the rules file and apply automatic
    classification (or preview with dry_run=true)."""
    from core import classifier

    rules = classifier.load_rules(rules_path)
    client = classifier.HttpApiClient(base_url=BASE_URL, api_key=API_KEY, actor=ACTOR)
    return _out(classifier.scan_folders(
        rules=rules, api_client=client, only_sync_on_start=not all_folders, dry_run=dry_run
    ))


# ── entry point ───────────────────────────────────────────────────────────────


def _load_env_file(path: Optional[str] = None) -> None:
    """Populate ZZZMEMO_* env vars from ~/.zzzmemo_env if not already set."""
    global BASE_URL, API_KEY, ACTOR
    p = os.path.expanduser(path or "~/.zzzmemo_env")
    if os.path.isfile(p):
        with open(p, encoding="utf-8", errors="replace") as fh:
            for raw in fh:
                line = raw.strip()
                if not line or line.startswith("#"):
                    continue
                if line.startswith("export "):
                    line = line[7:].strip()
                if "=" not in line:
                    continue
                key, val = line.split("=", 1)
                key, val = key.strip(), val.strip()
                if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
                    val = val[1:-1]
                if key and key not in os.environ:
                    os.environ[key] = val
    BASE_URL = os.environ.get("ZZZMEMO_BASE_URL", BASE_URL).rstrip("/")
    API_KEY = os.environ.get("ZZZMEMO_API_KEY", API_KEY)
    ACTOR = os.environ.get("ZZZMEMO_ACTOR", ACTOR)


def _cli(argv: list) -> int:
    global ACTOR
    args_list = list(argv)
    if len(args_list) >= 3 and args_list[1] == "--actor":
        ACTOR = args_list[2]
        args_list = [args_list[0], *args_list[3:]]
    by_name = {f.__name__: f for f in TOOLS}
    if len(args_list) < 2:
        print("usage: mcp_server.py [--actor <name>] [list | call <tool> '<json args>']", file=sys.stderr)
        return 2
    if args_list[1] == "list":
        for f in TOOLS:
            print(f"{f.__name__}: {(f.__doc__ or '').strip().splitlines()[0]}")
        return 0
    if args_list[1] != "call" or len(args_list) < 3 or args_list[2] not in by_name:
        print("usage: mcp_server.py [--actor <name>] [list | call <tool> '<json args>']", file=sys.stderr)
        return 2
    args = json.loads(args_list[3]) if len(args_list) > 3 else {}
    try:
        print(by_name[args_list[2]](**args))
    except RuntimeError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    _load_env_file()
    if len(sys.argv) > 1:
        sys.exit(_cli(sys.argv))
    import functools

    try:  # mcp 2.x renamed FastMCP to MCPServer
        from mcp.server.mcpserver import MCPServer as Server
        from mcp.server.mcpserver.exceptions import ToolError
    except ImportError:
        from mcp.server.fastmcp import FastMCP as Server
        from mcp.server.fastmcp.exceptions import ToolError

    def _passing_errors(fn):
        # Without ToolError the client only sees "Error executing tool";
        # the agent needs the server's reason (e.g. which field value is wrong).
        @functools.wraps(fn)
        def wrapper(*args, **kwargs):
            try:
                return fn(*args, **kwargs)
            except RuntimeError as e:
                raise ToolError(str(e)) from None
        return wrapper

    mcp = Server("ZzzMemo")
    for f in TOOLS:
        mcp.tool()(_passing_errors(f))
    mcp.run()
