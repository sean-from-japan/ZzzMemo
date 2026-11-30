"""Tests for core/agent_runner.py and its local_app endpoints.

`claude` is never started: a fake runner stands in for subprocess.run.
"""

import json
import subprocess
import threading

from fastapi.testclient import TestClient
import pytest

from core import agent_runner
import local_app


def _done(stdout, code=0):
    return lambda cmd, **kw: subprocess.CompletedProcess(cmd, code, stdout, "")


def test_runs_fixed_command_read_only(tmp_path):
    seen = {}

    def fake(cmd, **kw):
        seen["cmd"], seen["cwd"] = cmd, kw["cwd"]
        return subprocess.CompletedProcess(cmd, 0, json.dumps({"result": "仕分け 2件", "is_error": False}), "")

    r = agent_runner.Runner(run=fake, claude="/bin/claude", state_dir=tmp_path, workdir=tmp_path)
    out = r.start(wait=True)
    assert out["state"] == "done" and out["report"] == "仕分け 2件" and out["requested_by"] == "human"
    assert seen["cmd"][:3] == ["/bin/claude", "-p", "/zzz auto"]
    assert "--disallowedTools" in seen["cmd"] and "Write" in seen["cmd"]
    assert seen["cwd"] == str(tmp_path)
    # kept on disk for the next start of the app
    assert json.loads((tmp_path / "agent-run.json").read_text())["state"] == "done"


def test_error_result_and_bad_exit_are_failed(tmp_path):
    r = agent_runner.Runner(run=_done(json.dumps({"result": "limit", "is_error": True})),
                            claude="c", state_dir=tmp_path, workdir=tmp_path)
    assert r.start(wait=True)["state"] == "failed"
    r = agent_runner.Runner(run=_done("not json", code=1), claude="c", state_dir=tmp_path, workdir=tmp_path)
    out = r.start(wait=True)
    assert out["state"] == "failed" and out["report"] == "not json"


def test_one_run_at_a_time(tmp_path):
    gate = threading.Event()

    def slow(cmd, **kw):
        gate.wait(5)
        return subprocess.CompletedProcess(cmd, 0, json.dumps({"result": "ok"}), "")

    r = agent_runner.Runner(run=slow, claude="c", state_dir=tmp_path, workdir=tmp_path)
    assert r.start()["state"] == "running"
    again = r.start()
    assert again["already_running"] is True
    gate.set()


def test_running_record_of_a_dead_process_becomes_failed(tmp_path):
    (tmp_path / "agent-run.json").write_text(json.dumps({"state": "running", "pid": 2 ** 22 + 12345}))
    r = agent_runner.Runner(run=_done("{}"), claude="c", state_dir=tmp_path, workdir=tmp_path)
    assert r.status()["state"] == "failed"


@pytest.fixture
def local(tmp_path, monkeypatch):
    runner = agent_runner.Runner(run=_done(json.dumps({"result": "報告"})), claude="c",
                                 state_dir=tmp_path, workdir=tmp_path)
    monkeypatch.setattr(local_app, "_load_env_file", lambda *a, **k: None)
    app = local_app.create_app(upstream_url="http://upstream.invalid", watch=False,
                               rules_path=tmp_path / "rules.json", state_path=tmp_path / "s.json",
                               api_key="", session_cookie="", agent_runner=runner)
    return TestClient(app), runner


def test_local_endpoint_starts_and_reports(local):
    c, runner = local
    assert c.get("/api/local/agent-run").json()["state"] == "idle"
    r = c.post("/api/local/agent-run", headers={"X-ZzzMemo-Local": "1"})
    assert r.status_code == 200
    for t in threading.enumerate():
        if t is not threading.current_thread() and t.daemon:
            t.join(5)
    assert c.get("/api/local/agent-run").json()["report"] == "報告"
    assert c.get("/api/local/capabilities").json()["agent_run"] is True


def test_local_endpoint_refuses_cross_site_posts(local):
    c, _ = local
    # a page on another site cannot add a custom header without a CORS preflight
    assert c.post("/api/local/agent-run").status_code == 403
    assert c.post("/api/local/agent-run", headers={"X-ZzzMemo-Local": "1",
                                                   "Origin": "https://evil.example"}).status_code == 403


def test_hosted_screen_reaches_the_helper_but_other_sites_do_not(local):
    c, _ = local
    hosted = "http://upstream.invalid"  # the upstream's origin is allowed by default
    pre = c.options("/api/local/agent-run", headers={
        "Origin": hosted, "Access-Control-Request-Method": "POST",
        "Access-Control-Request-Headers": "x-zzzmemo-local",
        "Access-Control-Request-Private-Network": "true"})
    assert pre.status_code == 204
    assert pre.headers["access-control-allow-origin"] == hosted
    assert pre.headers["access-control-allow-private-network"] == "true"
    assert c.get("/api/local/capabilities", headers={"Origin": hosted}).headers["access-control-allow-origin"] == hosted
    assert c.post("/api/local/agent-run", headers={"X-ZzzMemo-Local": "1", "Origin": hosted}).status_code == 200
    evil = {"Origin": "https://evil.example", "Access-Control-Request-Method": "POST"}
    assert "access-control-allow-origin" not in c.options("/api/local/agent-run", headers=evil).headers
    assert "access-control-allow-origin" not in c.get("/api/local/capabilities", headers={"Origin": "https://evil.example"}).headers
    # the proxied API is not opened to the hosted origin
    assert "access-control-allow-origin" not in c.options("/api/items", headers={**evil, "Origin": hosted}).headers
