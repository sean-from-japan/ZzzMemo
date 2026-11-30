"""web/routers/api.py — /api/entries, /api/kinds, /api/items, /api/files, /files,
/api/today, /api/log

Who is calling decides what is allowed:
- A request with an `X-Actor` header or the internal API key is an agent.
  Agents may add entries and items, edit items and set an entry's state.
  A kind an agent adds starts as `proposed` and waits for the user's approval.
- Anything else is the user (browser session), who may do everything.
"""

from __future__ import annotations

import json
import re
import secrets
import urllib.parse
from pathlib import Path
from typing import Any, Literal, Optional

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import FileResponse, Response
from pydantic import BaseModel

from core import db, documents
from web import deps

router = APIRouter()


def _actor(request: Request) -> str:
    name = request.headers.get("X-Actor", "").strip()
    if name and name not in ("human", "system"):
        return name[:40]
    key = request.headers.get("X-Api-Key", "")
    if deps.INTERNAL_API_KEY and key and secrets.compare_digest(key, deps.INTERNAL_API_KEY):
        return "api"
    return "human"


def _user_only(actor: str) -> None:
    if actor != "human":
        raise HTTPException(403, "this change needs the user's approval in the app")


def _call(fn, *args):
    try:
        return fn(*args)
    except db.NotFound as e:
        raise HTTPException(404, f"not found: {e}")
    except db.Invalid as e:
        raise HTTPException(400, str(e))
    except db.Conflict as e:
        raise HTTPException(409, str(e))
    except db.Forbidden as e:
        raise HTTPException(403, str(e))


# ── schemas ───────────────────────────────────────────────────────────────────


class EntryIn(BaseModel):
    body: str
    day: Optional[str] = None


class EntryPatch(BaseModel):
    body: Optional[str] = None
    day: Optional[str] = None
    state: Optional[Literal["new", "done", "review"]] = None
    review: Optional[dict[str, Any]] = None


class Choice(BaseModel):
    index: int


class KindIn(BaseModel):
    name: str
    fields: list[dict[str, Any]] = []


class KindPatch(BaseModel):
    name: Optional[str] = None
    fields: Optional[list[dict[str, Any]]] = None
    status: Optional[Literal["active", "proposed", "rejected"]] = None
    # the user clears a proposal (null) when approving or rejecting it
    proposed_fields: Optional[list[dict[str, Any]]] = None
    # a main kind gets a big button in 一覧; the others sit in a separate row
    main: Optional[bool] = None


class KindProposal(BaseModel):
    fields: list[dict[str, Any]]


class ItemIn(BaseModel):
    kind: str
    title: str
    body: str = ""
    fields: dict[str, Any] = {}
    due: Optional[str] = None
    entry_id: Optional[str] = None
    file_at: Optional[str] = None


class ItemPatch(BaseModel):
    kind: Optional[str] = None
    title: Optional[str] = None
    body: Optional[str] = None
    fields: Optional[dict[str, Any]] = None
    due: Optional[str] = None
    status: Optional[Literal["open", "done", "trashed"]] = None
    pinned: Optional[bool] = None
    file_at: Optional[str] = None


def _changes(model: BaseModel) -> dict:
    """Fields the caller actually sent; an explicit null (e.g. due) is kept."""
    return model.model_dump(exclude_unset=True)


# ── entries ───────────────────────────────────────────────────────────────────


@router.get("/api/entries")
def get_entries(day: Optional[str] = None, state: Optional[str] = None, limit: int = 200):
    return {"entries": _call(db.list_entries, day, state, limit)}


@router.post("/api/entries")
def post_entries(body: EntryIn, request: Request):
    actor = _actor(request)
    source = "web" if actor == "human" else "api"
    return {"entries": _call(db.add_entries, body.body, actor, source, body.day)}


@router.patch("/api/entries/{entry_id}")
def patch_entry(entry_id: str, body: EntryPatch, request: Request):
    actor = _actor(request)
    changes = _changes(body)
    if set(changes) - {"state", "review"}:
        _user_only(actor)
    return _call(db.update_entry, entry_id, changes, actor)


# Picking one of the choices an agent left works the same from the app's
# buttons and from an agent (CLI or MCP); agents do it only when the user
# tells them to, and the log records who chose.
@router.post("/api/entries/{entry_id}/choice")
def post_entry_choice(entry_id: str, body: Choice, request: Request):
    return _call(db.choose_review, entry_id, body.index, _actor(request))


@router.delete("/api/entries/{entry_id}")
def delete_entry(entry_id: str, request: Request):
    actor = _actor(request)
    _user_only(actor)
    _call(db.delete_entry, entry_id, actor)
    return {"ok": True}


# ── kinds ─────────────────────────────────────────────────────────────────────


@router.get("/api/kinds")
def get_kinds(status: Optional[str] = None):
    return {"kinds": _call(db.list_kinds, status)}


@router.post("/api/kinds")
def post_kind(body: KindIn, request: Request):
    actor = _actor(request)
    status = "active" if actor == "human" else "proposed"
    return _call(db.add_kind, body.name, body.fields, actor, status)


@router.patch("/api/kinds/{kind_id}")
def patch_kind(kind_id: str, body: KindPatch, request: Request):
    actor = _actor(request)
    _user_only(actor)
    return _call(db.update_kind, kind_id, _changes(body), actor)


# An agent cannot change a kind, but it can propose new fields for one (for
# example more choices for 分類). The user approves or rejects it in the app.
@router.post("/api/kinds/{kind_id}/proposal")
def post_kind_proposal(kind_id: str, body: KindProposal, request: Request):
    return _call(db.update_kind, kind_id, {"proposed_fields": body.fields}, _actor(request))


class Decision(BaseModel):
    approve: bool


# Approving or rejecting a proposal works the same from the app and from an
# agent (CLI or MCP), so nothing depends on the screen; agents do it only when
# the user tells them to, and the log records who decided.
@router.post("/api/kinds/{kind_id}/decision")
def post_kind_decision(kind_id: str, body: Decision, request: Request):
    return _call(db.decide_kind, kind_id, body.approve, _actor(request))


class MainKind(BaseModel):
    main: bool


@router.post("/api/kinds/{kind_id}/main")
def post_main_kind(kind_id: str, body: MainKind, request: Request):
    return _call(db.set_main_kind, kind_id, body.main, _actor(request))


@router.delete("/api/kinds/{kind_id}")
def delete_kind(kind_id: str, request: Request):
    actor = _actor(request)
    _user_only(actor)
    _call(db.delete_kind, kind_id, actor)
    return {"ok": True}


# ── items ─────────────────────────────────────────────────────────────────────


@router.get("/api/items")
def get_items(kind: Optional[str] = None, status: Optional[str] = "open",
              q: Optional[str] = None, due_before: Optional[str] = None, limit: int = 500):
    # status=all lists every status
    st = None if status == "all" else status
    return {"items": _call(db.list_items, kind, st, q, due_before, limit)}


@router.get("/api/items/{item_id}")
def get_item(item_id: str):
    return _call(db.get_item, item_id)


@router.post("/api/items")
def post_item(body: ItemIn, request: Request):
    return _call(db.add_item, body.model_dump(), _actor(request))


@router.post("/api/items/{item_id}/opened")
def post_opened(item_id: str):
    _call(db.mark_opened, item_id)
    return {"ok": True}


class AckBody(BaseModel):
    ack: bool = True


@router.post("/api/items/{item_id}/ack")
def post_ack(item_id: str, body: AckBody, request: Request):
    return _call(db.ack_item, item_id, _actor(request), body.ack)


class SnoozeBody(BaseModel):
    days: int = 7
    until: Optional[str] = None
    clear: bool = False


@router.post("/api/items/{item_id}/snooze")
def post_snooze(item_id: str, body: SnoozeBody, request: Request):
    return _call(db.snooze_item, item_id, _actor(request), body.days, body.until, body.clear)


@router.patch("/api/items/{item_id}")
def patch_item(item_id: str, body: ItemPatch, request: Request):
    return _call(db.update_item, item_id, _changes(body), _actor(request))


# ── files ─────────────────────────────────────────────────────────────────────

# A stored HTML page runs in a sandbox with no origin: its scripts work (step
# buttons, slide paging) but cannot read the session cookie or call /api.
_HTML_HEADERS = {
    "Content-Security-Policy": "sandbox allow-scripts allow-popups allow-popups-to-escape-sandbox",
    "X-Content-Type-Options": "nosniff",
    "Cache-Control": "private, no-cache",
}
# Pages cut into `.slide` blocks get previous/next buttons, as in the class app.
# Inlined: a sandboxed page has no origin, and some browsers block its requests.
_PAGER = (b"<script>" + (Path(__file__).parent.parent / "static" / "slide_paging.js").read_bytes()
          + b"</script>")
_STORAGE = (Path(__file__).parent.parent / "static" / "page_storage.js").read_text().strip()
_HEAD = re.compile(rb"<head(?:\s[^>]*)?>", re.I)
_HTML = re.compile(rb"<html(?:\s[^>]*)?>", re.I)


def _storage_script(file_id: str) -> bytes:
    """localStorage for the page, filled with what it saved last time."""
    item_id = db.item_for_file(file_id)
    data = db.get_page_state(item_id) if item_id else {}
    # "<" escaped so a saved value cannot close the script tag
    args = json.dumps([item_id, data], ensure_ascii=False).replace("<", "\\u003c")
    return f"<script>{_STORAGE}.apply(null, {args});</script>".encode()


class PageState(BaseModel):
    data: dict[str, Any]


# Only the app's reading screen saves a page's state; agents cannot overwrite
# what the user typed into a page.
@router.put("/api/items/{item_id}/page-state")
def put_page_state(item_id: str, body: PageState, request: Request):
    _user_only(_actor(request))
    _call(db.set_page_state, item_id, body.data)
    return {"ok": True}


@router.post("/api/files")
async def post_file(request: Request, name: str):
    # The body is the raw file, so agents can upload without multipart encoding.
    size = int(request.headers.get("content-length") or 0)
    if size > db.MAX_FILE_BYTES:
        raise HTTPException(400, f"file is larger than {db.MAX_FILE_BYTES // (1024 * 1024)} MB")
    file_id = _call(db.save_file, await request.body(), name)
    return {"id": file_id, "url": f"/files/{file_id}"}


# Pages made from Word, Markdown and text files, and written documents, need
# no scripts of their own except the two lines below.
_PAGE_HEADERS = {**_HTML_HEADERS, "Content-Security-Policy": "sandbox"}
_PLAIN_HEADERS = {"X-Content-Type-Options": "nosniff", "Cache-Control": "private, no-cache"}


def _attachment(name: str) -> dict:
    return {**_PLAIN_HEADERS, "Content-Disposition": f"attachment; filename*=UTF-8''{urllib.parse.quote(name)}"}


def _title_of(file_id: str) -> str:
    item_id = db.item_for_file(file_id)
    return db.get_item(item_id)["title"] if item_id else file_id


# /files/{id} shows the file; ?download=1 gives the stored file as it is,
# named after its item, e.g. the original .docx of a Word file shown as a page.
@router.get("/files/{file_id}")
def get_file(file_id: str, download: bool = False):
    path = _call(db.file_path, file_id)
    ext = path.suffix.lstrip(".")
    if download:
        return FileResponse(str(path), media_type=db.FILE_TYPES[ext],
                            headers=_attachment(f"{_title_of(file_id)}.{ext}"))
    if ext in db.PAGE_TYPES:
        return Response(documents.file_page(path.read_bytes(), ext, _title_of(file_id)),
                        media_type="text/html; charset=utf-8", headers=_PAGE_HEADERS)
    if ext != "html":  # PDF and images: Chrome shows neither inside a sandbox
        return FileResponse(str(path), media_type=db.FILE_TYPES[ext], headers=_PLAIN_HEADERS)
    data = path.read_bytes()
    i = data.lower().rfind(b"</body>")
    data = data[:i] + _PAGER + data[i:] if i >= 0 else data + _PAGER
    # before the page's own scripts, which may read localStorage at once
    m = _HEAD.search(data) or _HTML.search(data)
    at = m.end() if m else 0
    data = data[:at] + _storage_script(file_id) + data[at:]
    return Response(data, media_type=db.FILE_TYPES[ext], headers=_HTML_HEADERS)


# A written document as a page. The editor's preview follows the text's
# scroll position (a message from the app); ?print=1 opens the print dialog,
# where the browser saves it as a PDF.
_FOLLOW = ('<script>addEventListener("message",function(e){var r=e.data&&e.data.zzzScroll;'
           'if(typeof r==="number")scrollTo(0,r*(document.documentElement.scrollHeight-innerHeight))});</script>')
_PRINT = '<script>addEventListener("load",function(){print()});</script>'


@router.get("/api/items/{item_id}/document")
def get_document(item_id: str, print: bool = False):
    title, text = _call(db.item_document, item_id)
    headers = {**_HTML_HEADERS, "Content-Security-Policy": "sandbox allow-scripts allow-modals"}
    return Response(documents.page(title, documents.markdown_html(text), _PRINT if print else _FOLLOW),
                    media_type="text/html; charset=utf-8", headers=headers)


@router.get("/api/items/{item_id}/document.docx")
def get_document_docx(item_id: str):
    title, text = _call(db.item_document, item_id)
    return Response(documents.docx_bytes(title, text), media_type=db.FILE_TYPES["docx"],
                    headers=_attachment(f"{title}.docx"))


# ── today / log ───────────────────────────────────────────────────────────────


@router.get("/api/today")
def get_today(days_ahead: int = 3, update_days: int = 7, stale_days: int = 14, stale_limit: int = 5):
    return db.today(days_ahead=days_ahead, update_days=update_days,
                    stale_days=stale_days, stale_limit=stale_limit)


@router.get("/api/log")
def get_log(limit: int = 100):
    return {"log": db.list_log(limit)}


@router.post("/api/log/{log_id}/undo")
def post_undo(log_id: int, request: Request):
    actor = _actor(request)
    return _call(db.undo, log_id, actor, actor != "human")
