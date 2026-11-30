"""core/classifier.py — rule-based automatic classification and local folder watcher.

Classifies newly created or edited files without requiring per-item approval,
deciding both their category (分類) and storage target (ZzzMemo / Google Drive /
local), and enforces the read allowlist for the Mac local proxy server.
"""

from __future__ import annotations

from collections import deque
from copy import deepcopy
from datetime import datetime
import json
import os
from pathlib import Path
import threading
import time
from typing import Any, Callable, Optional

from core import db
import mcp_server

DEFAULT_RULES: dict[str, Any] = {
    "kind": "資料",
    "default_category": "調べごと",
    "max_upload_bytes": db.SYNC_MAX_BYTES,
    "debounce_seconds": 2.0,
    "ignore_names": [".DS_Store", "Thumbs.db"],
    "ignore_dirs": [
        ".git", ".venv", "venv", "node_modules", "__pycache__",
        ".pytest_cache", "_アーカイブ", "_生成スクリプト", "_共通", ".handoff",
    ],
    "extensions": [
        ".html", ".htm", ".pdf", ".docx", ".md", ".txt",
        ".png", ".jpg", ".jpeg", ".gif", ".webp",
        ".pptx", ".xlsx", ".csv", ".mp3", ".m4a", ".mp4",
    ],
    "browse_roots": [],
    "folders": [],
}

_TEMP_SUFFIXES = (".part", ".tmp", ".crdownload")


def default_rules_path() -> Path:
    return Path(os.path.expanduser(os.environ.get("ZZZMEMO_RULES") or "~/.config/zzzmemo/rules.json"))


def load_rules(rules_path: Optional[str | Path] = None) -> dict[str, Any]:
    path = Path(os.path.expanduser(str(rules_path))) if rules_path else default_rules_path()
    rules = deepcopy(DEFAULT_RULES)
    if path.is_file():
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            for k, v in data.items():
                if v is not None:
                    rules[k] = v
    return rules


def _is_under(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root)
        return True
    except ValueError:
        return False


def allowed_roots(rules: Optional[dict[str, Any]] = None) -> list[Path]:
    """Directories from which the local proxy may read or open files."""
    rules = rules or load_rules()
    raw: list[str] = []
    for f in rules.get("folders", []):
        if isinstance(f, dict) and f.get("path"):
            raw.append(str(f["path"]))
    for r in rules.get("browse_roots", []):
        if r:
            raw.append(str(r))
    droot = mcp_server._drive_root()
    if droot:
        raw.append(droot)
    roots: list[Path] = []
    seen: set[Path] = set()
    for entry in raw:
        p = Path(os.path.expanduser(entry)).resolve()
        if p not in seen:
            seen.add(p)
            roots.append(p)
    return roots


def path_in_allowed_roots(path: str | Path, roots: list[Path],
                          ignore_dirs: Optional[list[str]] = None) -> Optional[Path]:
    """Return resolved Path if `path` lies inside `roots` without hidden/ignored parts."""
    if not path:
        return None
    try:
        p = Path(os.path.expanduser(str(path))).resolve()
    except OSError:
        return None
    ignored = set(ignore_dirs or DEFAULT_RULES["ignore_dirs"])
    for root in roots:
        try:
            rel = p.relative_to(root)
        except ValueError:
            continue
        if any(part.startswith(".") or part.startswith("~$") for part in rel.parts):
            return None
        if any(part in ignored for part in rel.parts[:-1]):
            return None
        return p
    return None


def is_path_allowed(path: str | Path, roots: list[Path],
                    ignore_dirs: Optional[list[str]] = None) -> Optional[Path]:
    """Return resolved Path only if `path` is a regular non-hidden file inside `roots`."""
    p = path_in_allowed_roots(path, roots, ignore_dirs=ignore_dirs)
    return p if p is not None and p.is_file() else None


def _match_folder_rule(resolved: Path, rules: dict[str, Any]) -> tuple[Optional[dict[str, Any]], Optional[str]]:
    """Longest-prefix match among configured folders; returns (rule, skip_reason)."""
    ignored = set(rules.get("ignore_dirs") or [])
    best_rule: Optional[dict[str, Any]] = None
    best_len = -1
    for rule in rules.get("folders", []):
        raw_dir = rule.get("path")
        if not raw_dir:
            continue
        rdir = Path(os.path.expanduser(str(raw_dir))).resolve()
        try:
            rel = resolved.relative_to(rdir)
        except ValueError:
            continue
        if not rule.get("recursive", False) and len(rel.parts) != 1:
            continue
        if any(part.startswith(".") or part.startswith("~$") or part in ignored for part in rel.parts[:-1]):
            return None, "ignored_dir"
        if len(str(rdir)) > best_len:
            best_rule = rule
            best_len = len(str(rdir))
    return best_rule, None


def classify_path(path: str | Path, rules: Optional[dict[str, Any]] = None) -> dict[str, Any]:
    """Decide action (`upload` | `drive` | `local` | `skip`), title, and category."""
    rules = rules or load_rules()
    raw = Path(os.path.expanduser(str(path)))
    if not raw.exists() or not raw.is_file():
        return {"action": "skip", "reason": "not_a_file", "path": str(raw)}
    resolved = raw.resolve()
    name = resolved.name
    ext = resolved.suffix.lower()
    if name in (rules.get("ignore_names") or []) or name.startswith(".") or name.startswith("~$"):
        return {"action": "skip", "reason": "ignored_name", "path": str(resolved)}
    if ext in _TEMP_SUFFIXES:
        return {"action": "skip", "reason": "temp_file", "path": str(resolved)}
    stat = resolved.stat()
    if stat.st_size == 0:
        return {"action": "skip", "reason": "empty_file", "path": str(resolved)}

    matched_rule, skip_reason = _match_folder_rule(resolved, rules)
    if skip_reason:
        return {"action": "skip", "reason": skip_reason, "path": str(resolved)}
    if matched_rule is None:
        ignored = set(rules.get("ignore_dirs") or [])
        if any(part.startswith(".") or part in ignored for part in resolved.parts[:-1]):
            return {"action": "skip", "reason": "ignored_dir", "path": str(resolved)}
        matched_rule = {}

    allowed_exts = {e.lower() for e in (matched_rule.get("extensions") or rules.get("extensions") or [])}
    if ext not in allowed_exts:
        return {"action": "skip", "reason": "unsupported_ext", "path": str(resolved)}
    if ext == ".pdf" and any(resolved.with_suffix(h).is_file() for h in (".html", ".htm")):
        return {"action": "skip", "reason": "pdf_shadow_of_html", "path": str(resolved)}

    title, meta_category = mcp_server._title_and_category(str(resolved))
    if meta_category == "skip":
        return {"action": "skip", "reason": "meta_skip", "path": str(resolved)}

    category = meta_category or matched_rule.get("category") or rules.get("default_category") or "調べごと"
    norm_ext = db._SAME_TYPE.get(ext.lstrip("."), ext.lstrip("."))
    uploadable = norm_ext in db.FILE_TYPES
    max_bytes = int(rules.get("max_upload_bytes", db.SYNC_MAX_BYTES))
    size = stat.st_size
    copy_large = bool(matched_rule.get("copy_large_to_drive", False))
    req_mode = matched_rule.get("mode", "auto")

    droot = mcp_server._drive_root()
    in_drive = bool(droot and _is_under(resolved, Path(droot).resolve()))

    if req_mode == "upload":
        if uploadable and size <= max_bytes:
            action, storage, copy_to_drive = "upload", "ZzzMemo", False
        elif in_drive:
            action, storage, copy_to_drive = "drive", "Google Drive", False
        elif copy_large:
            action, storage, copy_to_drive = "drive", "Google Drive", True
        else:
            action, storage, copy_to_drive = "local", "ローカル", False
    elif req_mode == "drive":
        action, storage, copy_to_drive = "drive", "Google Drive", not in_drive
    elif req_mode == "local":
        action, storage, copy_to_drive = "local", "ローカル", False
    else:
        if in_drive:
            action, storage, copy_to_drive = "drive", "Google Drive", False
        elif uploadable and size <= max_bytes:
            action, storage, copy_to_drive = "upload", "ZzzMemo", False
        elif copy_large:
            action, storage, copy_to_drive = "drive", "Google Drive", True
        else:
            action, storage, copy_to_drive = "local", "ローカル", False

    mtime = datetime.fromtimestamp(stat.st_mtime).isoformat(timespec="seconds")
    return {
        "action": action,
        "reason": "matched",
        "path": str(resolved),
        "display_path": mcp_server._display_path(str(resolved)),
        "title": title,
        "category": category,
        "meta_category": meta_category,
        "storage": storage,
        "size": size,
        "mtime": mtime,
        "copy_to_drive": copy_to_drive,
    }


class HttpApiClient:
    """Default API client talking to ZzzMemo via mcp_server._req with a dedicated actor."""

    def __init__(self, base_url: Optional[str] = None, api_key: Optional[str] = None,
                 actor: Optional[str] = None):
        self.base_url = (base_url or mcp_server.BASE_URL).rstrip("/")
        self.api_key = api_key if api_key is not None else mcp_server.API_KEY
        self.actor = actor or os.environ.get("ZZZMEMO_WATCH_ACTOR", "auto-classifier")

    def _req(self, method: str, path: str, body: Optional[dict] = None,
             query: Optional[dict] = None, raw: Optional[bytes] = None) -> Any:
        prev = (mcp_server.BASE_URL, mcp_server.API_KEY, mcp_server.ACTOR)
        mcp_server.BASE_URL = self.base_url
        mcp_server.API_KEY = self.api_key
        mcp_server.ACTOR = self.actor
        try:
            return mcp_server._req(method, path, body=body, query=query, raw=raw)
        finally:
            mcp_server.BASE_URL, mcp_server.API_KEY, mcp_server.ACTOR = prev

    def get_kinds(self) -> list[dict]:
        return self._req("GET", "/api/kinds")["kinds"]

    def list_items(self, kind_id: str, status: str = "all") -> list[dict]:
        return self._req("GET", "/api/items", query={"kind": kind_id, "status": status})["items"]

    def upload_file(self, path: str) -> tuple[str, str]:
        with open(path, "rb") as fh:
            data = fh.read()
        if path.lower().endswith((".html", ".htm")):
            data = mcp_server._inline_assets(data.decode("utf-8", errors="replace"),
                                             os.path.dirname(path)).encode("utf-8")
        uploaded = self._req("POST", "/api/files", query={"name": os.path.basename(path)}, raw=data)
        return uploaded["id"], mcp_server._file_at(path)

    def create_item(self, payload: dict) -> dict:
        return self._req("POST", "/api/items", body=payload)

    def update_item(self, item_id: str, changes: dict) -> dict:
        return self._req("PATCH", f"/api/items/{item_id}", body=changes)


def default_watch_state_path() -> Path:
    return Path(os.path.expanduser(
        os.environ.get("ZZZMEMO_WATCH_STATE") or "~/.local/state/zzzmemo/watch_state.json"
    ))


def _load_state(path: Path) -> dict:
    if not path.is_file():
        return {}
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _save_state(path: Path, state: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".part")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(path)


_STATE_LOCK = threading.Lock()


def apply_classification(
    path: str | Path,
    rules: Optional[dict[str, Any]] = None,
    api_client: Optional[Any] = None,
    state_path: Optional[str | Path] = None,
    dry_run: bool = False,
    wait_for_drive_url: int = 5,
) -> dict[str, Any]:
    """Classify `path` and create or update the corresponding item without approval."""
    rules = rules or load_rules()
    info = classify_path(path, rules)
    if info["action"] == "skip":
        return {"status": "skipped", **info}

    client = api_client or HttpApiClient()
    st_path = Path(os.path.expanduser(str(state_path))) if state_path else default_watch_state_path()
    with _STATE_LOCK:
        state = _load_state(st_path)
        seen = state.setdefault(client.base_url, {})
        prev = seen.get(info["path"])
        if (prev and prev.get("mtime") == info["mtime"]
                and prev.get("size") == info["size"]
                and prev.get("action") == info["action"]):
            return {"status": "unchanged", **info}

    if dry_run:
        return {"status": "dry_run", **info}

    kind_name = rules.get("kind") or "資料"
    kind = next((k for k in client.get_kinds() if kind_name in (k["id"], k["name"])), None)
    if kind is None or kind["status"] != "active":
        raise RuntimeError(f"kind '{kind_name}' is missing or not active")

    fields_def = kind["fields"]
    file_field = next((f["name"] for f in fields_def if f["type"] == "file"), None)
    url_field = next((f["name"] for f in fields_def if f["type"] == "url"), None)
    path_field = next((f["name"] for f in fields_def if f["type"] == "text" and f["name"] == "ローカルパス"), None)
    storage_field = next((f for f in fields_def if f["type"] == "choice" and f["name"] == "保管先"), None)
    cat_field = next((f for f in fields_def if f["type"] == "choice" and f["name"] == "分類"), None)
    if cat_field is None:
        cat_field = next((f for f in fields_def if f["type"] == "choice" and f["name"] != "保管先"), None)

    action = info["action"]
    storage = info["storage"]
    if action == "upload" and not file_field:
        action, storage = "local", "ローカル"

    target_path = info["path"]
    target_display = info["display_path"]
    drive_url: Optional[str] = None
    file_id: Optional[str] = None
    file_at = info["mtime"]

    if action == "upload":
        file_id, file_at = client.upload_file(target_path)
    elif action == "drive":
        if info["copy_to_drive"]:
            target_path = mcp_server._copy_to_drive(target_path, info["category"])
            target_display = mcp_server._display_path(target_path)
            file_at = mcp_server._file_at(target_path)
        drive_url = mcp_server._drive_url_for_path(
            target_path, wait_sec=wait_for_drive_url if info["copy_to_drive"] else 0
        )

    items = client.list_items(kind["id"], status="all")
    by_id = {i["id"]: i for i in items if i["status"] != "trashed"}
    existing = by_id.get(prev["item"]) if prev else None
    if existing is None and path_field:
        existing = next(
            (i for i in by_id.values() if i["fields"].get(path_field) == target_display),
            None,
        )
    if existing is None:
        existing = next(
            (i for i in by_id.values() if i["title"] == info["title"] and i["status"] == "open"),
            None,
        )
    if prev is None and existing and existing.get("file_at") == info["mtime"]:
        with _STATE_LOCK:
            state = _load_state(st_path)
            seen = state.setdefault(client.base_url, {})
            seen[info["path"]] = {
                "item": existing["id"],
                "mtime": info["mtime"],
                "size": info["size"],
                "action": info["action"],
                "title": existing["title"],
            }
            _save_state(st_path, state)
        return {"status": "unchanged", "item_id": existing["id"], **info}

    values: dict[str, Any] = {}
    if file_id and file_field:
        values[file_field] = file_id
    if drive_url and url_field:
        values[url_field] = drive_url
    if path_field:
        values[path_field] = target_display
    if storage_field and storage in (storage_field.get("options") or []):
        values[storage_field["name"]] = storage
    if cat_field:
        opts = cat_field.get("options") or []
        picked = info["category"] if info["category"] in opts else rules.get("default_category")
        if picked in opts:
            if existing is None or not existing["fields"].get(cat_field["name"]) or info.get("meta_category"):
                values[cat_field["name"]] = picked

    if existing:
        changes: dict[str, Any] = {"fields": values, "file_at": file_at}
        if prev and prev.get("title") != info["title"] and existing["title"] == prev.get("title"):
            changes["title"] = info["title"]
        item = client.update_item(existing["id"], changes)
        status = "updated"
    else:
        item = client.create_item({
            "kind": kind["id"],
            "title": info["title"],
            "fields": values,
            "file_at": file_at,
        })
        status = "added"

    with _STATE_LOCK:
        state = _load_state(st_path)
        seen = state.setdefault(client.base_url, {})
        seen[info["path"]] = {
            "item": item["id"],
            "mtime": info["mtime"],
            "size": info["size"],
            "action": info["action"],
            "title": item["title"],
        }
        _save_state(st_path, state)

    return {
        "status": status,
        "item_id": item["id"],
        **info,
        "action": action,
        "storage": storage,
        "drive_url": drive_url,
    }


def _iter_folder_files(rule: dict[str, Any], rules: dict[str, Any]) -> list[Path]:
    raw = rule.get("path")
    if not raw:
        return []
    root = Path(os.path.expanduser(str(raw)))
    if not root.is_dir():
        return []
    ignored = set(rules.get("ignore_dirs") or [])
    out: list[Path] = []
    if rule.get("recursive", False):
        for cur, dirs, files in os.walk(root):
            dirs[:] = sorted(d for d in dirs if not d.startswith(".") and d not in ignored)
            for name in sorted(files):
                out.append(Path(cur) / name)
    else:
        for entry in sorted(root.iterdir()):
            if entry.is_file():
                out.append(entry)
    return out


def scan_folders(
    rules: Optional[dict[str, Any]] = None,
    api_client: Optional[Any] = None,
    state_path: Optional[str | Path] = None,
    only_sync_on_start: bool = False,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Scan configured folders and apply rule-based classification."""
    rules = rules or load_rules()
    client = api_client or HttpApiClient()
    summary: dict[str, Any] = {
        "added": [], "updated": [], "dry_run": [],
        "unchanged": 0, "skipped": 0, "errors": [],
    }
    seen_paths: set[Path] = set()
    for rule in rules.get("folders", []):
        if only_sync_on_start and not rule.get("sync_on_start", False):
            continue
        for p in _iter_folder_files(rule, rules):
            rp = p.resolve()
            if rp in seen_paths:
                continue
            seen_paths.add(rp)
            try:
                res = apply_classification(rp, rules=rules, api_client=client,
                                           state_path=state_path, dry_run=dry_run)
                st = res["status"]
                if st in ("added", "updated"):
                    summary[st].append({"title": res["title"], "category": res["category"],
                                        "storage": res["storage"], "path": res["display_path"]})
                elif st == "dry_run":
                    summary["dry_run"].append({"title": res["title"], "category": res["category"],
                                               "action": res["action"], "storage": res["storage"],
                                               "path": res["display_path"]})
                elif st == "unchanged":
                    summary["unchanged"] += 1
                else:
                    summary["skipped"] += 1
            except Exception as e:
                summary["errors"].append({"path": str(rp), "error": str(e)})
    return summary


class FolderWatcher:
    """Background filesystem watcher with per-file debouncing."""

    def __init__(
        self,
        rules_loader: Optional[Callable[[], dict[str, Any]]] = None,
        api_client: Optional[Any] = None,
        state_path: Optional[str | Path] = None,
    ):
        self._load_rules = rules_loader or load_rules
        self._client = api_client or HttpApiClient()
        self._state_path = state_path
        self._lock = threading.Lock()
        self._timers: dict[str, threading.Timer] = {}
        self._events: deque[dict[str, Any]] = deque(maxlen=20)
        self._observer: Any = None
        self._running = False
        self._backend = "none"
        self._watched_folders: list[str] = []

    def _record(self, item: dict[str, Any]) -> None:
        with self._lock:
            self._events.appendleft({
                "at": datetime.now().isoformat(timespec="seconds"),
                **item,
            })

    def _handle(self, path_str: str) -> None:
        with self._lock:
            self._timers.pop(path_str, None)
        try:
            rules = self._load_rules()
            res = apply_classification(path_str, rules=rules, api_client=self._client,
                                       state_path=self._state_path)
            if res["status"] in ("added", "updated"):
                self._record({
                    "status": res["status"],
                    "title": res["title"],
                    "category": res["category"],
                    "storage": res["storage"],
                    "path": res["display_path"],
                })
        except Exception as e:
            self._record({"status": "error", "path": path_str, "error": str(e)})

    def schedule(self, path_str: str) -> None:
        base = os.path.basename(path_str)
        if not base or base.startswith(".") or base.startswith("~$") or base.endswith(_TEMP_SUFFIXES):
            return
        rules = self._load_rules()
        if base in (rules.get("ignore_names") or []):
            return
        delay = float(rules.get("debounce_seconds", 2.0))
        with self._lock:
            old = self._timers.pop(path_str, None)
            if old:
                old.cancel()
            t = threading.Timer(delay, self._handle, args=(path_str,))
            t.daemon = True
            self._timers[path_str] = t
            t.start()

    def scan_once(self, only_sync_on_start: bool = False, dry_run: bool = False) -> dict[str, Any]:
        rules = self._load_rules()
        res = scan_folders(rules=rules, api_client=self._client, state_path=self._state_path,
                           only_sync_on_start=only_sync_on_start, dry_run=dry_run)
        for kind_key in ("added", "updated"):
            for entry in res[kind_key]:
                self._record({"status": kind_key, **entry})
        return res

    def start(self) -> None:
        if self._running:
            return
        rules = self._load_rules()
        folders = [
            (Path(os.path.expanduser(str(f["path"]))).resolve(), bool(f.get("recursive", False)))
            for f in rules.get("folders", []) if isinstance(f, dict) and f.get("path")
        ]
        existing = [(p, rec) for p, rec in folders if p.is_dir()]
        self._watched_folders = [mcp_server._display_path(str(p)) for p, _ in existing]
        self._running = True

        threading.Thread(target=self.scan_once, kwargs={"only_sync_on_start": True}, daemon=True).start()

        try:
            from watchdog.events import FileSystemEventHandler
            from watchdog.observers import Observer

            watcher = self

            class _Handler(FileSystemEventHandler):
                def on_created(self, event):
                    if not event.is_directory:
                        watcher.schedule(event.src_path)

                def on_modified(self, event):
                    if not event.is_directory:
                        watcher.schedule(event.src_path)

                def on_moved(self, event):
                    if not event.is_directory:
                        watcher.schedule(event.dest_path)

            obs = Observer()
            handler = _Handler()
            for p, rec in existing:
                obs.schedule(handler, str(p), recursive=rec)
            obs.daemon = True
            obs.start()
            self._observer = obs
            self._backend = "watchdog"
        except ImportError:
            self._backend = "polling"
            threading.Thread(target=self._poll_loop, daemon=True).start()

    def _poll_loop(self) -> None:
        while self._running:
            time.sleep(10)
            if self._running:
                self.scan_once(only_sync_on_start=False)

    def stop(self) -> None:
        self._running = False
        with self._lock:
            for t in self._timers.values():
                t.cancel()
            self._timers.clear()
        if self._observer is not None:
            self._observer.stop()
            self._observer.join(timeout=3)
            self._observer = None

    def status(self) -> dict[str, Any]:
        with self._lock:
            events = list(self._events)
        return {
            "running": self._running,
            "backend": self._backend,
            "actor": self._client.actor,
            "folders": self._watched_folders,
            "recent_events": events,
        }
