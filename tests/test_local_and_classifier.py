"""Tests for rule-based automatic classification (core/classifier.py),
Mac local proxy server (local_app.py), and CLI parity in mcp_server.py.

All tests run against temporary directories and databases with fictional data.
"""

from datetime import datetime
import json
import os
from pathlib import Path

from fastapi import FastAPI
from fastapi.testclient import TestClient
import httpx
import pytest

from core import classifier, db
import local_app
from web.routers import api

AGENT = {"X-Actor": "claude"}
HTML = "<!DOCTYPE html><html><head><title>Sample Doc</title></head><body><p>hello</p></body></html>"


@pytest.fixture
def upstream_app(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DB_FILE", tmp_path / "test.db")
    db.init()
    app = FastAPI()
    app.include_router(api.router)
    c = TestClient(app)
    c.post("/api/kinds", json={
        "name": "資料",
        "fields": [
            {"name": "ファイル", "type": "file"},
            {"name": "保管先", "type": "choice", "options": ["ZzzMemo", "Google Drive", "ローカル"]},
            {"name": "外部URL", "type": "url"},
            {"name": "ローカルパス", "type": "text"},
            {"name": "分類", "type": "choice", "options": ["就活", "英語", "調べごと", "その他"]},
        ],
    })
    return app


def _make_upstream_client(upstream: FastAPI, actor: str = "auto-classifier"):
    c = TestClient(upstream)
    headers = {"X-Actor": actor}

    class _Client:
        base_url = "http://upstream.test"
        this_actor = actor

        def get_kinds(self):
            return c.get("/api/kinds").json()["kinds"]

        def list_items(self, kind_id: str, status: str = "all"):
            return c.get("/api/items", params={"kind": kind_id, "status": status}).json()["items"]

        def upload_file(self, path: str):
            data = Path(path).read_bytes()
            r = c.post("/api/files", params={"name": Path(path).name}, content=data, headers=headers)
            assert r.status_code == 200, r.text
            mtime = datetime.fromtimestamp(os.path.getmtime(path)).isoformat(timespec="seconds")
            return r.json()["id"], mtime

        def create_item(self, payload: dict):
            r = c.post("/api/items", json=payload, headers=headers)
            assert r.status_code == 200, r.text
            return r.json()

        def update_item(self, item_id: str, changes: dict):
            r = c.patch(f"/api/items/{item_id}", json=changes, headers=headers)
            assert r.status_code == 200, r.text
            return r.json()

    _Client.actor = actor
    return _Client(), c


def test_classify_path_rules_meta_size_and_skips(tmp_path, monkeypatch):
    monkeypatch.setattr(classifier.mcp_server, "_drive_root", lambda: None)
    work = tmp_path / "docs"
    sub = work / "sub"
    arch = work / "_アーカイブ"
    sub.mkdir(parents=True)
    arch.mkdir()

    rules = {
        **classifier.DEFAULT_RULES,
        "max_upload_bytes": 120,
        "folders": [
            {"path": str(work), "recursive": True, "category": "就活", "mode": "auto"},
            {"path": str(sub), "recursive": True, "category": "英語", "mode": "auto", "copy_large_to_drive": True},
        ],
    }

    small = work / "notes.html"
    small.write_text(HTML, encoding="utf-8")
    r_small = classifier.classify_path(small, rules)
    assert r_small["action"] == "upload" and r_small["category"] == "就活" and r_small["title"] == "Sample Doc"

    meta = work / "meta.html"
    meta.write_text('<!DOCTYPE html><html><head><title>Meta</title><meta name="zzzmemo-category" content="調べごと"></head><body>x</body></html>', encoding="utf-8")
    assert classifier.classify_path(meta, rules)["category"] == "調べごと"

    meta_skip = work / "skip.html"
    meta_skip.write_text('<!DOCTYPE html><html><head><meta name="zzzmemo-category" content="skip"></head><body>x</body></html>', encoding="utf-8")
    assert classifier.classify_path(meta_skip, rules)["action"] == "skip"

    # Large file without copy_large_to_drive -> local; inside sub with copy_large_to_drive -> drive
    big_work = work / "big.pdf"
    big_work.write_bytes(b"%PDF-1.4\n" + b"0" * 200)
    assert classifier.classify_path(big_work, rules)["action"] == "local"

    big_sub = sub / "audio_guide.mp3"
    big_sub.write_bytes(b"ID3" + b"0" * 200)
    r_sub = classifier.classify_path(big_sub, rules)
    assert r_sub["action"] == "drive" and r_sub["category"] == "英語" and r_sub["copy_to_drive"] is True

    # Skips: hidden, Office temp, ignored dir, shadow PDF next to HTML
    hidden = work / ".hidden.md"
    hidden.write_text("# h", encoding="utf-8")
    temp_doc = work / "~$draft.docx"
    temp_doc.write_bytes(b"PK\x03\x04x")
    arch_file = arch / "old.md"
    arch_file.write_text("# old", encoding="utf-8")
    shadow_pdf = work / "notes.pdf"
    shadow_pdf.write_bytes(b"%PDF-1.4\nx")
    for p in (hidden, temp_doc, arch_file, shadow_pdf):
        assert classifier.classify_path(p, rules)["action"] == "skip", p.name


def test_apply_classification_adds_updates_and_logs_actor(upstream_app, tmp_path, monkeypatch):
    monkeypatch.setattr(classifier.mcp_server, "_drive_root", lambda: None)
    folder = tmp_path / "reports"
    folder.mkdir()
    page = folder / "prep.html"
    page.write_text('<!DOCTYPE html><html><head><title>調査メモ</title><meta name="zzzmemo-category" content="存在しない分類"></head><body>v1</body></html>', encoding="utf-8")
    os.utime(page, (1_700_000_000, 1_700_000_000))

    rules = {
        **classifier.DEFAULT_RULES,
        "folders": [{"path": str(folder), "recursive": False, "category": "就活", "mode": "auto"}],
    }
    api_client, raw_client = _make_upstream_client(upstream_app)
    state_file = tmp_path / "watch_state.json"

    r1 = classifier.apply_classification(page, rules=rules, api_client=api_client, state_path=state_file)
    assert r1["status"] == "added"
    items = raw_client.get("/api/items", params={"kind": "資料"}).json()["items"]
    assert len(items) == 1
    assert items[0]["fields"]["分類"] == "調べごと"  # fallback to default_category
    assert items[0]["fields"]["保管先"] == "ZzzMemo"
    assert items[0]["fields"]["ローカルパス"] == str(page.resolve())
    assert raw_client.get("/api/log").json()["log"][0]["actor"] == "auto-classifier"

    # Unchanged on second run
    r2 = classifier.apply_classification(page, rules=rules, api_client=api_client, state_path=state_file)
    assert r2["status"] == "unchanged"

    # Edited file updates the same item without duplicating
    page.write_text('<!DOCTYPE html><html><head><title>調査メモ 改訂</title></head><body>v2</body></html>', encoding="utf-8")
    os.utime(page, (1_800_000_000, 1_800_000_000))
    r3 = classifier.apply_classification(page, rules=rules, api_client=api_client, state_path=state_file)
    assert r3["status"] == "updated"
    items_after = raw_client.get("/api/items", params={"kind": "資料"}).json()["items"]
    assert len(items_after) == 1 and items_after[0]["title"] == "調査メモ 改訂"


def test_local_app_security_serving_and_proxy(upstream_app, tmp_path, monkeypatch):
    allowed = tmp_path / "allowed"
    ignored = allowed / "_アーカイブ"
    outside = tmp_path / "outside"
    allowed.mkdir()
    ignored.mkdir()
    outside.mkdir()

    html_f = allowed / "slides.html"
    html_f.write_text('<!DOCTYPE html><html><head><title>S</title></head><body><div class="slide">1</div><div class="slide">2</div></body></html>', encoding="utf-8")
    md_f = allowed / "note.md"
    md_f.write_text("# タイトル\n\n本文", encoding="utf-8")
    pdf_f = allowed / "doc.pdf"
    pdf_f.write_bytes(b"%PDF-1.4\n%sample\n")
    hidden_f = allowed / ".env"
    hidden_f.write_text("SECRET=1", encoding="utf-8")
    ignored_f = ignored / "old.md"
    ignored_f.write_text("# old", encoding="utf-8")
    outside_f = outside / "secret.txt"
    outside_f.write_text("nope", encoding="utf-8")

    rules_file = tmp_path / "rules.json"
    rules_file.write_text(json.dumps({
        "folders": [{"path": str(allowed), "recursive": True, "category": "英語", "mode": "local"}],
    }), encoding="utf-8")

    monkeypatch.setattr(classifier.mcp_server, "_drive_root", lambda: None)
    api_client, raw_client = _make_upstream_client(upstream_app)
    app = local_app.create_app(
        upstream_url="http://upstream.test",
        upstream_transport=httpx.ASGITransport(app=upstream_app),
        rules_path=rules_file,
        watch=False,
        api_client=api_client,
        state_path=tmp_path / "watch.json",
    )

    with TestClient(app) as c:
        cap = c.get("/api/local/capabilities")
        assert cap.status_code == 200 and cap.json()["local_files"] is True

        # Allowlist enforcement
        assert c.get("/api/local/file", params={"path": str(outside_f)}).status_code == 403
        assert c.get("/api/local/file", params={"path": str(allowed / ".." / "outside" / "secret.txt")}).status_code == 403
        assert c.get("/api/local/file", params={"path": str(hidden_f)}).status_code == 403
        assert c.get("/api/local/file", params={"path": str(ignored_f)}).status_code == 403
        assert c.get("/api/local/file", params={"path": str(allowed / "missing.md")}).status_code == 404
        assert c.post("/api/local/open", json={"path": str(outside_f)}).status_code == 403

        # Local file rendering
        r_html = c.get("/api/local/file", params={"path": str(html_f)})
        assert r_html.status_code == 200
        assert "sandbox" in r_html.headers["content-security-policy"]
        assert "allow-same-origin" not in r_html.headers["content-security-policy"]
        assert "zzz-slide-pager" in r_html.text

        r_md = c.get("/api/local/file", params={"path": str(md_f)})
        assert r_md.status_code == 200 and "<h1>タイトル</h1>" in r_md.text
        assert r_md.headers["content-security-policy"] == "sandbox"

        r_pdf = c.get("/api/local/file", params={"path": str(pdf_f)})
        assert r_pdf.status_code == 200 and r_pdf.headers["content-type"] == "application/pdf"
        r_dl = c.get("/api/local/file", params={"path": str(pdf_f), "download": "true"})
        assert "attachment" in r_dl.headers["content-disposition"]

        # Scan and classify via local API
        scan_res = c.post("/api/local/scan", json={"all_folders": True, "dry_run": False})
        assert scan_res.status_code == 200
        assert len(scan_res.json()["added"]) == 3

        # Proxy to upstream /api/today & /api/items
        today = c.get("/api/today")
        assert today.status_code == 200
        # the watcher's files are listed under 資料, not in the agents' updates
        assert today.json()["updates"] == []
        assert len(c.get("/api/items", params={"status": "open"}).json()["items"]) == 3


def test_local_app_serves_background_media_only(upstream_app, tmp_path, monkeypatch):
    amb = tmp_path / "ambient"
    (amb / "media" / "photos" / "sea").mkdir(parents=True)
    (amb / "media" / "photos" / "sea" / "a.jpg").write_bytes(b"\xff\xd8\xff" + b"0" * 100)
    (amb / "manifest.json").write_text(json.dumps({"items": [
        {"type": "photo", "src": "media/photos/sea/a.jpg", "theme": "sea"}]}), encoding="utf-8")
    (amb / "secret.txt").write_text("nope", encoding="utf-8")
    monkeypatch.setenv("ZZZMEMO_AMBIENT_DIR", str(amb))
    app = local_app.create_app(upstream_url="http://upstream.test",
                               upstream_transport=httpx.ASGITransport(app=upstream_app),
                               rules_path=tmp_path / "rules.json", watch=False, state_path=tmp_path / "w.json")
    with TestClient(app) as c:
        assert c.get("/api/local/capabilities").json()["ambient"] is True
        assert c.get("/api/local/ambient").json()["items"][0]["theme"] == "sea"
        r = c.get("/api/local/ambient/media/photos/sea/a.jpg", headers={"Range": "bytes=0-2"})
        assert r.status_code == 206 and r.content == b"\xff\xd8\xff"
        # Nothing outside media/: the manifest's own folder, parent folders, absolute paths
        assert c.get("/api/local/ambient/secret.txt").status_code == 404
        assert c.get("/api/local/ambient/media/../secret.txt").status_code == 404
        assert c.get("/api/local/ambient/media/%2e%2e/secret.txt").status_code == 404
        assert c.get("/api/local/ambient/media/photos/missing.jpg").status_code == 404
    monkeypatch.setenv("ZZZMEMO_AMBIENT_DIR", str(tmp_path / "none"))
    with TestClient(local_app.create_app(upstream_url="http://upstream.test", watch=False,
                                         rules_path=tmp_path / "rules.json", state_path=tmp_path / "w.json")) as c:
        assert c.get("/api/local/capabilities").json()["ambient"] is False
        assert c.get("/api/local/ambient").status_code == 404


def test_mcp_classify_file_and_scan_watched_folders(upstream_app, tmp_path, monkeypatch):
    import mcp_server

    raw = TestClient(upstream_app)

    def fake_req(method, path, body=None, query=None, raw_bytes=None, binary=False, **kw):
        # Accept both `raw` kwarg name and positional calls
        payload_raw = kw.get("raw", raw_bytes)
        params = {k: v for k, v in (query or {}).items() if v is not None}
        r = raw.request(method, path, params=params, headers=AGENT,
                        **({"content": payload_raw} if payload_raw is not None else {"json": body}))
        if r.status_code >= 400:
            raise RuntimeError(f"HTTP {r.status_code}: {r.text}")
        return r.content if binary else r.json()

    monkeypatch.setattr(mcp_server, "_req", fake_req)
    monkeypatch.setattr(mcp_server, "_drive_root", lambda: None)
    monkeypatch.setenv("ZZZMEMO_WATCH_STATE", str(tmp_path / "w.json"))

    folder = tmp_path / "study"
    folder.mkdir()
    doc = folder / "summary.md"
    doc.write_text("# Summary", encoding="utf-8")
    rules_file = tmp_path / "rules.json"
    rules_file.write_text(json.dumps({
        "folders": [{"path": str(folder), "recursive": False, "category": "英語", "mode": "local"}],
    }), encoding="utf-8")

    dry = json.loads(mcp_server.classify_file(str(doc), apply=False, rules_path=str(rules_file)))
    assert dry["action"] == "local" and dry["category"] == "英語"

    scanned = json.loads(mcp_server.scan_watched_folders(rules_path=str(rules_file), all_folders=True))
    assert len(scanned["added"]) == 1
    assert raw.get("/api/log").json()["log"][0]["actor"] == "claude"
