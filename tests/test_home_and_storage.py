"""Tests for the redesigned home screen (updates, ack, stale, snooze) and
local/Google Drive storage separation (url fields, 5 MB guards, DriveFS xattr).

All tests run against temporary SQLite databases and temporary directories
using fictional sample data.
"""

from datetime import date, datetime, timedelta
import json

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from core import db
from web.routers import api

AGENT = {"X-Actor": "claude"}
HTML = b"<!DOCTYPE html><html><head><title>Sample</title></head><body><p>ok</p></body></html>"


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DB_FILE", tmp_path / "test.db")
    db.init()
    app = FastAPI()
    app.include_router(api.router)
    c = TestClient(app)
    k = c.post("/api/kinds", json={
        "name": "資料",
        "fields": [
            {"name": "ファイル", "type": "file"},
            {"name": "保管先", "type": "choice", "options": ["ZzzMemo", "Google Drive", "ローカル"]},
            {"name": "外部URL", "type": "url"},
            {"name": "ローカルパス", "type": "text"},
            {"name": "分類", "type": "choice", "options": ["調べごと", "英語"]},
        ],
    }).json()
    assert k["status"] == "active"
    return c


def test_updates_shows_agent_changes_and_ack_hides_until_reupdated(client):
    client.post("/api/items", json={"kind": "メモ", "title": "手書きメモ", "body": "自分で追加"})
    it = client.post("/api/items", headers=AGENT, json={
        "kind": "メモ", "title": "調べた結果", "body": "要約1行目\n要約2行目",
    }).json()

    today = client.get("/api/today").json()
    assert [i["id"] for i in today["updates"]] == [it["id"]]
    assert today["updates"][0]["agent_actor"] == "claude"
    assert today["unsorted_count"] == 0

    # Acknowledge removes it from updates, leaves updated_at intact, and logs the actor
    ack = client.post(f"/api/items/{it['id']}/ack", json={"ack": True})
    assert ack.status_code == 200
    assert ack.json()["updated_at"] == it["updated_at"]
    assert client.get("/api/today").json()["updates"] == []
    log = client.get("/api/log").json()["log"][0]
    assert log["actor"] == "human" and log["after"]["ack_at"]

    # Undo restores it back to updates
    assert client.post(f"/api/log/{log['id']}/undo").status_code == 200
    assert [i["id"] for i in client.get("/api/today").json()["updates"]] == [it["id"]]

    # Acknowledge again, then an agent updates the body -> resurfaces (bump timestamp explicitly so > ack_at)
    client.post(f"/api/items/{it['id']}/ack", headers=AGENT, json={"ack": True})
    assert client.get("/api/today").json()["updates"] == []
    later = (datetime.now() + timedelta(seconds=5)).isoformat(timespec="seconds")
    with db._tx() as conn:
        conn.execute("UPDATE items SET ack_at=? WHERE id=?", ("2026-01-01T00:00:00", it["id"]))
    client.patch(f"/api/items/{it['id']}", headers=AGENT, json={"body": f"追記サマリー {later}"})
    assert [i["id"] for i in client.get("/api/today").json()["updates"]] == [it["id"]]


def test_updates_excludes_items_older_than_window(client):
    it = client.post("/api/items", headers=AGENT, json={"kind": "メモ", "title": "古い更新"}).json()
    old = (datetime.now() - timedelta(days=10)).isoformat(timespec="seconds")
    with db._tx() as conn:
        conn.execute("UPDATE items SET agent_updated_at=? WHERE id=?", (old, it["id"]))
        conn.execute("UPDATE change_log SET at=? WHERE row_id=?", (old, it["id"]))
    assert client.get("/api/today").json()["updates"] == []


def test_stale_items_resurfaces_old_open_items_and_respects_snooze(client):
    old_task = client.post("/api/items", json={"kind": "タスク", "title": "古いタスク"}).json()
    old_memo = client.post("/api/items", json={"kind": "メモ", "title": "古いメモ"}).json()
    due_soon_task = client.post("/api/items", json={
        "kind": "タスク", "title": "期日が近い古いタスク",
        "due": (date.today() + timedelta(days=1)).isoformat() + "T09:00:00",
    }).json()
    checklist = client.post("/api/items", json={"kind": "チェックリスト", "title": "持ち物リスト"}).json()
    fresh_task = client.post("/api/items", json={"kind": "タスク", "title": "新しいタスク"}).json()

    old_ts = (datetime.now() - timedelta(days=16)).isoformat(timespec="seconds")
    with db._tx() as conn:
        for row_id in (old_task["id"], old_memo["id"], due_soon_task["id"], checklist["id"]):
            conn.execute("UPDATE items SET updated_at=? WHERE id=?", (old_ts, row_id))

    today = client.get("/api/today").json()
    stale_ids = [i["id"] for i in today["stale"]]
    assert set(stale_ids) == {old_task["id"], old_memo["id"]}
    assert today["stale"][0]["stale_days"] >= 16
    assert due_soon_task["id"] not in stale_ids
    assert checklist["id"] not in stale_ids
    assert fresh_task["id"] not in stale_ids
    assert today["open_task_count"] == 3

    # Snooze hides it without changing updated_at and records actor
    sn = client.post(f"/api/items/{old_task['id']}/snooze", headers=AGENT, json={"days": 7})
    assert sn.status_code == 200
    assert sn.json()["updated_at"] == old_ts
    assert [i["id"] for i in client.get("/api/today").json()["stale"]] == [old_memo["id"]]
    log = client.get("/api/log").json()["log"][0]
    assert log["actor"] == "claude"

    # Undo snooze brings it back
    assert client.post(f"/api/log/{log['id']}/undo", headers=AGENT).status_code == 200
    assert len(client.get("/api/today").json()["stale"]) == 2

    # Invalid days rejected
    assert client.post(f"/api/items/{old_task['id']}/snooze", json={"days": 0}).status_code == 400


def test_undo_works_for_log_rows_written_before_new_home_columns(client):
    it = client.post("/api/items", headers=AGENT, json={"kind": "メモ", "title": "before"}).json()
    client.patch(f"/api/items/{it['id']}", headers=AGENT, json={"title": "after"})
    with db._tx() as conn:
        # Simulate a row and log created before the new home columns existed
        conn.execute("UPDATE items SET agent_updated_at=NULL WHERE id=?", (it["id"],))
        row = conn.execute("SELECT id, before, after FROM change_log ORDER BY id DESC LIMIT 1").fetchone()
        stripped = {
            k: {x: y for x, y in json.loads(row[k]).items()
                if x not in ("agent_updated_at", "ack_at", "snooze_until")}
            for k in ("before", "after")
        }
        conn.execute("UPDATE change_log SET before=?, after=? WHERE id=?",
                     (json.dumps(stripped["before"]), json.dumps(stripped["after"]), row["id"]))
    assert client.post(f"/api/log/{row['id']}/undo", headers=AGENT).status_code == 200
    assert client.get(f"/api/items/{it['id']}").json()["title"] == "before"


def test_url_field_validation_and_reading_inclusion(client):
    bad = client.post("/api/items", json={
        "kind": "資料", "title": "bad", "fields": {"外部URL": "javascript:alert(1)"},
    })
    assert bad.status_code == 400
    assert client.post("/api/items", json={
        "kind": "資料", "title": "bad2", "fields": {"外部URL": "not-a-url"},
    }).status_code == 400

    drive_item = client.post("/api/items", headers=AGENT, json={
        "kind": "資料",
        "title": "大容量ガイド",
        "fields": {
            "保管先": "Google Drive",
            "外部URL": "https://drive.google.com/file/d/abc123/view",
            "分類": "英語",
        },
    })
    assert drive_item.status_code == 200, drive_item.text
    reading = client.get("/api/today").json()["reading"]
    assert [i["id"] for i in reading] == [drive_item.json()["id"]]


def _patch_mcp(monkeypatch, client):
    import mcp_server

    def fake_req(method, path, body=None, query=None, raw=None, binary=False):
        params = {k: v for k, v in (query or {}).items() if v is not None}
        r = client.request(method, path, params=params, headers=AGENT,
                           **({"content": raw} if raw is not None else {"json": body}))
        if r.status_code >= 400:
            detail = r.text
            try:
                detail = r.json().get("detail", detail)
            except ValueError:
                pass
            raise RuntimeError(f"HTTP {r.status_code}: {detail}")
        return r.content if binary else r.json()

    monkeypatch.setattr(mcp_server, "_req", fake_req)
    return mcp_server


def test_mcp_get_today_ack_and_snooze_parity(client, monkeypatch):
    mcp_server = _patch_mcp(monkeypatch, client)
    client.post("/api/entries", json={"body": "未処理メモ"})
    it = client.post("/api/items", headers=AGENT, json={
        "kind": "タスク", "title": "古い作業", "body": "調査メモ",
    }).json()
    old_ts = (datetime.now() - timedelta(days=15)).isoformat(timespec="seconds")
    with db._tx() as conn:
        conn.execute("UPDATE items SET updated_at=? WHERE id=?", (old_ts, it["id"]))

    t = json.loads(mcp_server.get_today())
    assert t["unsorted_count"] == 1
    assert t["open_task_count"] == 1
    assert [i["id"] for i in t["updates"]] == [it["id"]]
    assert [i["id"] for i in t["stale"]] == [it["id"]]

    mcp_server.ack_item(it["id"])
    mcp_server.snooze_item(it["id"], days=7)
    t2 = json.loads(mcp_server.get_today())
    assert t2["updates"] == []
    assert t2["stale"] == []


def test_mcp_5mb_guard_for_add_file_and_sync_folder(client, tmp_path, monkeypatch):
    mcp_server = _patch_mcp(monkeypatch, client)
    monkeypatch.setattr(mcp_server, "SYNC_MAX_BYTES", 200)
    monkeypatch.setattr(mcp_server, "SYNC_STATE", str(tmp_path / "sync.json"))

    folder = tmp_path / "reports"
    folder.mkdir()
    small = folder / "small.html"
    small.write_bytes(HTML)
    large = folder / "large.html"
    large.write_bytes(HTML + b"<!-- " + b"x" * 300 + b" -->")

    with pytest.raises(RuntimeError, match="add_external_file"):
        mcp_server.add_file(str(large), "大きな資料")

    # allow_large=True succeeds and sets 保管先=ZzzMemo
    ok = json.loads(mcp_server.add_file(str(large), "大きな資料", allow_large=True))
    assert ok["item"]["fields"]["保管先"] == "ZzzMemo"

    # sync_folder skips oversized files in too_large and uploads small ones
    (folder / "small_only.html").write_bytes(HTML)
    large.write_bytes(HTML + b"<!-- " + b"y" * 300 + b" -->")
    res = json.loads(mcp_server.sync_folder(str(folder), max_bytes=200))
    assert "small.html" not in [x["name"] for x in res["too_large"]]
    assert [x["name"] for x in res["too_large"]] == ["large.html"]
    assert "Sample" in res["added"]


def test_mcp_add_external_file_drive_xattr_and_copy(client, tmp_path, monkeypatch):
    mcp_server = _patch_mcp(monkeypatch, client)
    drive = tmp_path / "FakeDrive" / "My Drive"
    drive.mkdir(parents=True)
    monkeypatch.setenv("ZZZMEMO_DRIVE_ROOT", str(drive))
    monkeypatch.setattr(mcp_server, "_drive_item_id", lambda p: "driveFileId999")

    src = tmp_path / "audio_pack.pdf"
    src.write_bytes(b"%PDF-1.4\n%test\n")

    res = json.loads(mcp_server.add_external_file(
        path=str(src),
        title="リスニング音声PDF",
        fields={"分類": "英語"},
        body="Driveへ退避済み",
        copy_to_drive=True,
        drive_subdir="英語",
    ))
    assert res["replaced"] is False
    assert res["drive_url_pending"] is False
    fields = res["item"]["fields"]
    assert fields["保管先"] == "Google Drive"
    assert fields["外部URL"] == "https://drive.google.com/file/d/driveFileId999/view"
    assert fields["分類"] == "英語"
    assert fields["ローカルパス"].endswith("Save/ZzzMemo/英語/audio_pack.pdf")
    assert (drive / "Save" / "ZzzMemo" / "英語" / "audio_pack.pdf").is_file()

    # Local-only file outside Drive
    local_only = tmp_path / "local_notes.txt"
    local_only.write_text("notes", encoding="utf-8")
    res_local = json.loads(mcp_server.add_external_file(path=str(local_only), title="ローカルメモ"))
    assert res_local["item"]["fields"]["保管先"] == "ローカル"
    assert res_local["item"]["fields"]["ローカルパス"] == str(local_only)


def test_updates_leave_out_the_folder_watchers_resyncs(client):
    watched = client.post("/api/items", headers={"X-Actor": "auto-classifier"},
                          json={"kind": "メモ", "title": "同期したファイル"}).json()
    found = client.post("/api/items", headers=AGENT, json={"kind": "メモ", "title": "調べた結果"}).json()
    ids = [i["id"] for i in client.get("/api/today").json()["updates"]]
    assert found["id"] in ids and watched["id"] not in ids


def test_mcp_mark_entry_review_needs_a_question_and_options(client, monkeypatch):
    mcp_server = _patch_mcp(monkeypatch, client)
    entry = client.post("/api/entries", json={"body": "あれ"}).json()["entries"][0]
    with pytest.raises(ValueError):
        mcp_server.mark_entry(entry["id"], "review")
    out = json.loads(mcp_server.mark_entry(entry["id"], "review", question="どちらですか。",
                                           options=[{"label": "記録だけにする"}, {"label": "あとで"}]))
    assert out["state"] == "review" and len(out["review"]["options"]) == 2
    assert json.loads(mcp_server.mark_entry(entry["id"], "done"))["state"] == "done"
