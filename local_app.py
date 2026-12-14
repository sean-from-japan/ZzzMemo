"""local_app.py — Mac local proxy server for ZzzMemo.

Serves the web UI locally on 127.0.0.1, proxies /api/* and /files/* to the
configured upstream ZzzMemo server (default: https://zzzmemo.fly.dev), serves
local files inside allowlisted directories directly in the reading screen,
and runs the rule-based FolderWatcher in the background.
"""

from __future__ import annotations

from contextlib import asynccontextmanager
import json
import mimetypes
import os
from pathlib import Path
import re
import subprocess
import sys
from typing import Any, Optional
import urllib.parse

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, Response
from fastapi.staticfiles import StaticFiles
import httpx
from pydantic import BaseModel

from core import agent_runner as agent_runner_mod
from core import classifier, db, documents
import mcp_server

_STATIC_DIR = Path(__file__).parent / "web" / "static"
_NO_CACHE = {"Cache-Control": "no-cache"}
_HTML_HEADERS = {
    "Content-Security-Policy": "sandbox allow-scripts allow-popups allow-popups-to-escape-sandbox",
    "X-Content-Type-Options": "nosniff",
    "Cache-Control": "private, no-cache",
}
_PAGE_HEADERS = {**_HTML_HEADERS, "Content-Security-Policy": "sandbox"}
_PLAIN_HEADERS = {"X-Content-Type-Options": "nosniff", "Cache-Control": "private, no-cache"}
_PAGER = b"<script>" + (_STATIC_DIR / "slide_paging.js").read_bytes() + b"</script>"
_STORAGE = (_STATIC_DIR / "page_storage.js").read_text(encoding="utf-8").strip()
_HEAD = re.compile(rb"<head(?:\s[^>]*)?>", re.I)
_HTML = re.compile(rb"<html(?:\s[^>]*)?>", re.I)
_PROXY_RESP_HEADERS = (
    "content-type",
    "content-security-policy",
    "x-content-type-options",
    "content-disposition",
    "cache-control",
)


def _load_env_file(path: Optional[Path] = None) -> None:
    """Populate ZZZMEMO_* env vars from ~/.zzzmemo_env if not already set."""
    p = path or (Path.home() / ".zzzmemo_env")
    if not p.is_file():
        return
    for raw in p.read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[7:].strip()
        if "=" not in line:
            continue
        key, val = line.split("=", 1)
        key = key.strip()
        val = val.strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
            val = val[1:-1]
        if key and key not in os.environ:
            os.environ[key] = val


def _attachment(name: str) -> dict[str, str]:
    return {**_PLAIN_HEADERS, "Content-Disposition": f"attachment; filename*=UTF-8''{urllib.parse.quote(name)}"}


def _empty_storage_script(item_id: Optional[str]) -> bytes:
    args = json.dumps([item_id, {}], ensure_ascii=False).replace("<", "\\u003c")
    return f"<script>{_STORAGE}.apply(null, {args});</script>".encode("utf-8")


def _render_local_html(resolved: Path, item_id: Optional[str]) -> bytes:
    raw_bytes = resolved.read_bytes()
    text = raw_bytes.decode("utf-8", errors="replace")
    inlined = mcp_server._inline_assets(text, str(resolved.parent)).encode("utf-8")
    i = inlined.lower().rfind(b"</body>")
    data = inlined[:i] + _PAGER + inlined[i:] if i >= 0 else inlined + _PAGER
    m = _HEAD.search(data) or _HTML.search(data)
    at = m.end() if m else 0
    return data[:at] + _empty_storage_script(item_id) + data[at:]


class OpenBody(BaseModel):
    path: str
    reveal: bool = False


class ScanBody(BaseModel):
    dry_run: bool = False
    all_folders: bool = False


class ClassifyBody(BaseModel):
    path: str
    apply: bool = False


def create_app(
    upstream_url: Optional[str] = None,
    upstream_transport: Optional[httpx.AsyncBaseTransport] = None,
    rules_path: Optional[str | Path] = None,
    watch: Optional[bool] = None,
    api_client: Optional[Any] = None,
    state_path: Optional[str | Path] = None,
    api_key: Optional[str] = None,
    session_cookie: Optional[str] = None,
    agent_runner: Optional[agent_runner_mod.Runner] = None,
) -> FastAPI:
    _load_env_file()
    runner = agent_runner or agent_runner_mod.Runner()
    upstream = (upstream_url or os.environ.get("ZZZMEMO_UPSTREAM") or "https://zzzmemo.fly.dev").rstrip("/")
    resolved_api_key = api_key if api_key is not None else os.environ.get("ZZZMEMO_API_KEY", "")
    resolved_cookie = session_cookie if session_cookie is not None else os.environ.get("ZZZMEMO_SESSION_COOKIE", "")
    should_watch = (os.environ.get("ZZZMEMO_WATCH", "1") != "0") if watch is None else watch
    # Photos and videos shown behind the screen on this Mac: a folder with
    # manifest.json ({"items": [{"type", "src", "theme", ...}]}) and media/.
    ambient_dir = Path(os.environ.get("ZZZMEMO_AMBIENT_DIR") or Path.home() / "Documents" / "ambient").expanduser()

    def get_rules() -> dict[str, Any]:
        return classifier.load_rules(rules_path)

    client_for_watcher = api_client or classifier.HttpApiClient(
        base_url=upstream,
        api_key=resolved_api_key,
        actor=os.environ.get("ZZZMEMO_WATCH_ACTOR", "auto-classifier"),
    )
    watcher = classifier.FolderWatcher(
        rules_loader=get_rules,
        api_client=client_for_watcher,
        state_path=state_path,
    )

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        kwargs: dict[str, Any] = {"base_url": upstream, "timeout": 60.0, "follow_redirects": False}
        if upstream_transport is not None:
            kwargs["transport"] = upstream_transport
        app.state.http = httpx.AsyncClient(**kwargs)
        if should_watch:
            watcher.start()
        try:
            yield
        finally:
            watcher.stop()
            await app.state.http.aclose()

    app = FastAPI(title="ZzzMemo Local Proxy", lifespan=lifespan)
    app.state.watcher = watcher

    # The hosted screen (the upstream, and dev.py on this Mac) calls /api/local/*
    # here at 127.0.0.1 and shows the local parts in the same screen. Only those
    # origins get CORS answers; a page on any other site still gets none.
    hosted_origins = {
        o.strip().rstrip("/")
        for o in (os.environ.get("ZZZMEMO_HOSTED_ORIGINS")
                  or f"{upstream},http://localhost:5001,http://127.0.0.1:5001").split(",")
        if o.strip()
    }

    @app.middleware("http")
    async def hosted_cors(request: Request, call_next):
        origin = request.headers.get("origin")
        if origin not in hosted_origins or not request.url.path.startswith("/api/local/"):
            return await call_next(request)
        cors = {"Access-Control-Allow-Origin": origin, "Vary": "Origin"}
        if request.method == "OPTIONS":
            cors.update({
                "Access-Control-Allow-Methods": "GET, POST",
                "Access-Control-Allow-Headers": "Content-Type, X-ZzzMemo-Local",
                "Access-Control-Max-Age": "600",
            })
            if request.headers.get("access-control-request-private-network"):
                cors["Access-Control-Allow-Private-Network"] = "true"
            return Response(status_code=204, headers=cors)
        response = await call_next(request)
        response.headers.update(cors)
        return response

    def _resolve_allowed(path: str) -> Path:
        rules = get_rules()
        roots = classifier.allowed_roots(rules)
        scoped = classifier.path_in_allowed_roots(path, roots, ignore_dirs=rules.get("ignore_dirs"))
        if scoped is None:
            raise HTTPException(403, "path is outside allowed local directories")
        if not scoped.is_file():
            raise HTTPException(404, "local file not found")
        return scoped

    @app.get("/api/local/capabilities")
    def get_capabilities():
        return {
            "local_files": True,
            "open_native": sys.platform == "darwin",
            "upstream": upstream,
            "watcher": watcher.status(),
            "agent_run": True,
            "work_sessions": True,
            "ambient": (ambient_dir / "manifest.json").is_file(),
        }

    @app.get("/api/local/ambient")
    def get_ambient():
        manifest = ambient_dir / "manifest.json"
        if not manifest.is_file():
            raise HTTPException(404, "no background media")
        return Response(manifest.read_bytes(), media_type="application/json", headers=_NO_CACHE)

    # Only files under <ambient_dir>/media; FileResponse answers Range requests for video.
    @app.get("/api/local/ambient/{path:path}")
    def get_ambient_media(path: str):
        media_root = (ambient_dir / "media").resolve()
        target = (ambient_dir / path).resolve()
        if not target.is_relative_to(media_root) or not target.is_file():
            raise HTTPException(404, "not found")
        return FileResponse(target, headers={"Cache-Control": "private, max-age=86400"})

    # Background sessions started for large tasks (`claude --bg`); the desktop
    # app does not list them, so the home screen does
    @app.get("/api/local/work-sessions")
    def get_work_sessions():
        return {"sessions": agent_runner_mod.work_sessions()}

    # what one of them was asked and its latest reply, for reading in the app
    @app.get("/api/local/work-sessions/{sid}")
    def get_work_session(sid: str):
        detail = agent_runner_mod.work_session_detail(sid)
        if detail is None:
            raise HTTPException(status_code=404, detail="no record of this session")
        return detail

    # Start Claude Code on this Mac (`claude -p "/zzz auto"`, core/agent_runner.py).
    # Any web page can send a plain POST to 127.0.0.1, so a start needs a custom
    # header (which a page on another site cannot add without a CORS preflight,
    # answered only for the hosted screen) and, if the browser sends one, a local
    # or hosted Origin.
    @app.get("/api/local/agent-run")
    def get_agent_run():
        return runner.status()

    @app.post("/api/local/agent-run")
    def post_agent_run(request: Request):
        origin = request.headers.get("origin")
        ok_origin = (origin is None or origin in hosted_origins
                     or urllib.parse.urlparse(origin).hostname in ("127.0.0.1", "localhost"))
        if request.headers.get("x-zzzmemo-local") != "1" or not ok_origin:
            raise HTTPException(403, "start the agent from the ZzzMemo screen on this Mac")
        return runner.start(requested_by="human")

    @app.get("/api/local/watcher")
    def get_watcher():
        return watcher.status()

    @app.post("/api/local/scan")
    def post_scan(body: ScanBody):
        return watcher.scan_once(only_sync_on_start=not body.all_folders, dry_run=body.dry_run)

    @app.post("/api/local/classify")
    def post_classify(body: ClassifyBody):
        rules = get_rules()
        if not body.apply:
            return classifier.classify_path(body.path, rules=rules)
        try:
            return classifier.apply_classification(
                body.path, rules=rules, api_client=client_for_watcher, state_path=state_path
            )
        except Exception as e:
            raise HTTPException(400, str(e))

    @app.get("/api/local/file")
    def get_local_file(path: str, item_id: Optional[str] = None, download: bool = False):
        resolved = _resolve_allowed(path)
        ext = db._SAME_TYPE.get(resolved.suffix.lower().lstrip("."), resolved.suffix.lower().lstrip("."))
        if download:
            media = db.FILE_TYPES.get(ext) or mimetypes.guess_type(str(resolved))[0] or "application/octet-stream"
            return FileResponse(str(resolved), media_type=media, headers=_attachment(resolved.name))
        if ext in db.PAGE_TYPES:
            return Response(
                documents.file_page(resolved.read_bytes(), ext, resolved.stem),
                media_type="text/html; charset=utf-8",
                headers=_PAGE_HEADERS,
            )
        if ext == "html":
            return Response(
                _render_local_html(resolved, item_id),
                media_type="text/html; charset=utf-8",
                headers=_HTML_HEADERS,
            )
        media = db.FILE_TYPES.get(ext) or mimetypes.guess_type(str(resolved))[0] or "application/octet-stream"
        return FileResponse(str(resolved), media_type=media, headers=_PLAIN_HEADERS)

    @app.post("/api/local/open")
    def post_local_open(body: OpenBody):
        resolved = _resolve_allowed(body.path)
        if sys.platform != "darwin":
            raise HTTPException(400, "native open is supported on macOS only")
        cmd = ["open", "-R", str(resolved)] if body.reveal else ["open", str(resolved)]
        subprocess.Popen(cmd)
        return {"ok": True, "path": str(resolved), "reveal": body.reveal}

    async def _proxy(request: Request, target_path: str) -> Response:
        url = target_path
        if request.url.query:
            url += f"?{request.url.query}"
        headers: dict[str, str] = {}
        ct = request.headers.get("content-type")
        if ct:
            headers["content-type"] = ct
        actor = request.headers.get("x-actor")
        if actor:
            headers["x-actor"] = actor
        if resolved_cookie:
            headers["cookie"] = f"zzzmemo_session={resolved_cookie}"
        elif resolved_api_key:
            headers["x-api-key"] = resolved_api_key
        body = await request.body()
        upstream_resp = await app.state.http.request(
            request.method, url, content=body if body else None, headers=headers
        )
        out_headers = {
            k: v for k, v in upstream_resp.headers.items()
            if k.lower() in _PROXY_RESP_HEADERS
        }
        return Response(
            content=upstream_resp.content,
            status_code=upstream_resp.status_code,
            headers=out_headers,
        )

    @app.api_route("/api/{path:path}", methods=["GET", "POST", "PUT", "PATCH", "DELETE"])
    async def proxy_api(path: str, request: Request):
        return await _proxy(request, f"/api/{path}")

    @app.get("/files/{file_id}")
    async def proxy_files(file_id: str, request: Request):
        return await _proxy(request, f"/files/{file_id}")

    app.mount("/static", StaticFiles(directory=str(_STATIC_DIR)), name="static")

    @app.get("/", response_class=FileResponse)
    def index():
        return FileResponse(str(_STATIC_DIR / "index.html"), headers=_NO_CACHE)

    @app.get("/app.js", response_class=FileResponse)
    def app_js():
        return FileResponse(str(_STATIC_DIR / "app.js"), media_type="text/javascript", headers=_NO_CACHE)

    @app.get("/manifest.json")
    def manifest():
        return FileResponse(str(_STATIC_DIR / "manifest.json"), media_type="application/manifest+json")

    @app.get("/sw.js")
    def service_worker():
        return FileResponse(
            str(_STATIC_DIR / "sw.js"),
            media_type="application/javascript",
            headers={"Service-Worker-Allowed": "/", **_NO_CACHE},
        )

    return app


def run(port: Optional[int] = None) -> None:
    import uvicorn

    _load_env_file()
    p = port or int(os.environ.get("ZZZMEMO_LOCAL_PORT", "5002"))
    app = create_app()
    print(f"[ZzzMemo Local Proxy] http://127.0.0.1:{p} -> {os.environ.get('ZZZMEMO_UPSTREAM', 'https://zzzmemo.fly.dev')}")
    uvicorn.run(app, host="127.0.0.1", port=p, log_level="warning")


if __name__ == "__main__":
    run()
