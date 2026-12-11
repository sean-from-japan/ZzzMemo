"""core/agent_runner.py — start Claude Code on this Mac from the local app.

The ZzzMemo button on the Mac screen (local_app.py, 127.0.0.1) calls this to
run `claude -p "/zzz auto"`: the agent sorts new lines, does up to three
research requests and starts background sessions for larger work (see the
work-session part below), then its report is shown in the app. Only one run at a
time. The command is fixed here; nothing from the request reaches the prompt.

The production server cannot start this: Fly.io has no way into the Mac.

CLI (same thing without the screen):
    python -m core.agent_runner          # run in the foreground, print the report
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import threading
from datetime import datetime
from pathlib import Path
from typing import Callable, Optional

from core import gemini_sorter

PROMPT = "/zzz auto"
# Read-only on this Mac: the run reads files and the web, and writes only to
# ZzzMemo through its API (a Bash call to mcp_server.py).
DISALLOWED_TOOLS = ["Edit", "Write", "NotebookEdit"]
TIMEOUT_SECONDS = 30 * 60
# the other Claude account's token from `claude setup-token`, in ~/.zzzmemo_env
FALLBACK_TOKEN_ENV = "ZZZMEMO_AGENT_FALLBACK_TOKEN"
STATE_DIR = Path(os.environ.get("ZZZMEMO_STATE_DIR") or Path.home() / ".local" / "state" / "zzzmemo")
# the folder Claude Code starts in (its CLAUDE.md and memory apply); home if unset
WORKDIR = Path(os.environ.get("ZZZMEMO_AGENT_CWD") or Path.home())


def command(claude: str) -> list[str]:
    return [claude, "-p", PROMPT, "--permission-mode", "auto", "--permission-prompts", "none",
            "--output-format", "json", "--disallowedTools", *DISALLOWED_TOOLS]


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def _alive(pid) -> bool:
    if not isinstance(pid, int):
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _report(stdout: str) -> tuple[str, bool]:
    """The final message of a `--output-format json` run, and whether it failed."""
    try:
        out = json.loads(stdout)
    except json.JSONDecodeError:
        return stdout.strip()[-4000:], True
    return str(out.get("result") or "").strip(), bool(out.get("is_error"))


def _limit(report: str) -> Optional[dict]:
    """Claude Code's usage-limit refusal, e.g. "You've hit your 5-hour limit ·
    resets 4:30pm (Asia/Tokyo)", as {"reason": "usage_limit", "resets": "16:30"}."""
    if not re.search(r"hit your .*limit", report, re.I):
        return None
    m = re.search(r"resets (\d{1,2})(?::(\d{2}))?\s*([ap]m)", report, re.I)
    if not m:
        return {"reason": "usage_limit", "resets": None}
    hour = int(m.group(1)) % 12 + (12 if m.group(3).lower() == "pm" else 0)
    return {"reason": "usage_limit", "resets": f"{hour:02d}:{m.group(2) or '00'}"}


class Runner:
    """One run at a time; the last run's record is kept in memory and on disk."""

    def __init__(self, run: Optional[Callable[..., subprocess.CompletedProcess]] = None,
                 claude: Optional[str] = None, state_dir: Path = STATE_DIR, workdir: Path = WORKDIR,
                 sort_with_gemini: Optional[Callable[[], str]] = None):
        self._run = run or subprocess.run
        self._gemini = sort_with_gemini or gemini_sorter.sort_new_lines
        self._claude = claude
        self._lock = threading.Lock()
        self._file = state_dir / "agent-run.json"
        self.state_dir, self.workdir = state_dir, workdir
        self.last: dict = self._load()

    def _load(self) -> dict:
        try:
            last = json.loads(self._file.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return {"state": "idle"}
        # a run belongs to the process that started it (the local app or the CLI)
        if last.get("state") == "running" and not _alive(last.get("pid")):
            last.update(state="failed", report="実行していたアプリが途中で止まりました。")
        return last

    def _save(self) -> None:
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self._file.write_text(json.dumps(self.last, ensure_ascii=False, indent=1), encoding="utf-8")

    def status(self) -> dict:
        with self._lock:
            if self.last.get("state") != "running":
                self.last = self._load()  # a run started by the CLI shows up here too
            return dict(self.last)

    def start(self, requested_by: str = "human", wait: bool = False) -> dict:
        """Start a run unless one is running; returns the current record."""
        with self._lock:
            if self.last.get("state") != "running":
                self.last = self._load()
            if self.last.get("state") == "running":
                return {**self.last, "already_running": True}
            claude = self._claude or shutil.which("claude") or str(Path.home() / ".local" / "bin" / "claude")
            self.last = {"state": "running", "prompt": PROMPT, "requested_by": requested_by,
                         "started_at": _now(), "finished_at": None, "report": "", "pid": os.getpid()}
            self._save()
        t = threading.Thread(target=self._work, args=(claude,), daemon=True)
        t.start()
        if wait:
            t.join()
        return self.status()

    def _once(self, claude: str, env: Optional[dict] = None) -> tuple[str, bool]:
        try:
            p = self._run(command(claude), cwd=str(self.workdir), capture_output=True, text=True,
                          timeout=TIMEOUT_SECONDS, stdin=subprocess.DEVNULL, env=env)
            report, failed = _report(p.stdout)
            if p.returncode != 0:
                failed = True
                report = report or (p.stderr or "").strip()[-2000:]
        except subprocess.TimeoutExpired:
            report, failed = f"{TIMEOUT_SECONDS // 60}分で終わらなかったので止めました。", True
        except OSError as e:
            report, failed = f"claude を起動できませんでした: {e}", True
        return report, failed

    def _work(self, claude: str) -> None:
        report, failed = self._once(claude)
        limit = _limit(report) if failed else None
        account = "main"
        # The `claude` login does not follow an account switch in the desktop
        # app, so at the usage limit the run is tried once more with the other
        # account's long-lived token (`claude setup-token`), keeping this Mac's
        # skills, memory and settings.
        token = os.environ.get(FALLBACK_TOKEN_ENV, "").strip()
        if limit and token:
            report, failed = self._once(claude, {**os.environ, "CLAUDE_CODE_OAUTH_TOKEN": token})
            account = "fallback"
            limit = {**limit, "both": True} if failed and _limit(report) else None
        # Still at the limit: sort the new lines with Gemini so they do not wait
        # (core/gemini_sorter.py). Research and work sessions wait for Claude.
        if limit:
            try:
                report, failed = self._gemini(), False
            except Exception as e:  # noqa: BLE001 - the record shows what went wrong
                report = f"{report}\n\nGeminiでの仕分けもできませんでした: {e}"
            else:
                account = "gemini"
        with self._lock:
            self.last.update(state="failed" if failed else "done", report=report,
                             finished_at=_now(), account=account)
            self.last.update(limit or {})
            self._save()


# ── work sessions ─────────────────────────────────────────────────────────────
# A task too large for the run above (building or fixing something on this Mac)
# gets its own background Claude Code session (`claude --bg`) in the task's
# folder. Sessions are named "ZzzMemo: <task>" so the app can list them; the
# desktop app does not show background sessions, so the app is where they show.

WORK_PREFIX = "ZzzMemo: "
WORK_DONE_STATES = {"done", "failed", "stopped"}
# appended to every brief: how the session reports back and what it must not do
WORK_TAIL = """

---
This session was started from the user's ZzzMemo task 「{title}」 (item id {item_id}).
When the work is finished (or you are blocked), append a block starting with
`【Claudeの作業 {day}】` to that item's body: what changed (files), how you checked
it, and what the user still has to do or decide. Keep the existing body. Use
`set -a; . ~/.zzzmemo_env; set +a; ZZZMEMO_ACTOR=claude PYTHONIOENCODING=utf-8 python3 {cli} call update_item '<json>'`
(read the item first with `call list_items '{{"q": "..."}}'`). Leave the item open
for the user to check. Do not commit, push, deploy, publish, send messages, buy,
or change accounts; stop and write what is left instead. Reply in polite Japanese."""


def _claude_path() -> str:
    return shutil.which("claude") or str(Path.home() / ".local" / "bin" / "claude")


def work_sessions(run: Callable[..., subprocess.CompletedProcess] = subprocess.run) -> list[dict]:
    """The background sessions started for ZzzMemo tasks, newest first."""
    try:
        p = run([_claude_path(), "agents", "--json", "--all"], capture_output=True, text=True,
                timeout=30, stdin=subprocess.DEVNULL)
        rows = json.loads(p.stdout or "[]")
    except (OSError, subprocess.TimeoutExpired, json.JSONDecodeError):
        return []
    out = [{"id": a.get("id"), "name": a["name"][len(WORK_PREFIX):], "state": a.get("state") or a.get("status"),
            "cwd": a.get("cwd"),
            "started_at": datetime.fromtimestamp(a["startedAt"] / 1000).isoformat(timespec="seconds")
            if a.get("startedAt") else None}
           for a in rows if a.get("kind") == "background" and str(a.get("name") or "").startswith(WORK_PREFIX)]
    return sorted(out, key=lambda a: a["started_at"] or "", reverse=True)


def start_work_session(item_id: str, title: str, folder: str, brief: str, cli: str,
                       run: Callable[..., subprocess.CompletedProcess] = subprocess.run) -> dict:
    """Start `claude --bg` in `folder` for one task; refuses a folder that already
    has a ZzzMemo session working, so two sessions never edit the same files."""
    where = Path(folder).expanduser().resolve()
    if not where.is_dir() or not where.is_relative_to(Path.home()):
        raise ValueError(f"not a folder under the home folder: {folder}")
    if not brief.strip():
        raise ValueError("the brief is empty")
    busy = [s for s in work_sessions(run) if s["cwd"] == str(where) and s["state"] not in WORK_DONE_STATES]
    if busy:
        raise ValueError(f"「{busy[0]['name']}」 is still working in {where}")
    prompt = brief.strip() + WORK_TAIL.format(title=title, item_id=item_id, cli=cli,
                                              day=datetime.now().date().isoformat())
    name = WORK_PREFIX + title[:60]
    p = run([_claude_path(), "--bg", "-n", name, "--permission-mode", "auto", prompt],
            cwd=str(where), capture_output=True, text=True, timeout=60, stdin=subprocess.DEVNULL)
    # prints e.g. "backgrounded · 2f502768 · ZzzMemo: …"
    m = re.search(r"backgrounded\s*·\s*([0-9a-f]{6,})", p.stdout or "")
    if p.returncode != 0 or not m:
        raise RuntimeError(((p.stderr or "") + (p.stdout or "")).strip()[-500:] or "claude --bg failed")
    return {"id": m.group(1), "name": name, "cwd": str(where)}


def work_session_detail(sid: str, projects: Path | None = None) -> dict | None:
    """What a work session was asked and its latest reply, read from its
    transcript (`~/.claude/projects/<folder>/<session id>.jsonl`), so the app can
    show them without opening a terminal. None when there is no transcript."""
    if not re.fullmatch(r"[0-9a-f-]{6,36}", sid):
        return None
    files = sorted((projects or Path.home() / ".claude" / "projects").glob(f"*/{sid}*.jsonl"))
    if not files:
        return None
    brief = reply = None
    with files[0].open(encoding="utf-8", errors="replace") as f:
        for line in f:
            try:
                d = json.loads(line)
            except json.JSONDecodeError:
                continue
            content = (d.get("message") or {}).get("content")
            if d.get("isSidechain") or d.get("isMeta"):
                continue
            if d.get("type") == "user" and brief is None and isinstance(content, str):
                brief = content
            elif d.get("type") == "assistant" and isinstance(content, list):
                text = "".join(c.get("text", "") for c in content if c.get("type") == "text").strip()
                if text:
                    reply = text
    item = re.search(r"\(item id ([\w-]+)\)", brief or "")
    return {"id": sid, "brief": (brief or "").split("\n\n---\nThis session was started from")[0].strip(),
            "reply": reply, "item_id": item.group(1) if item else None}


if __name__ == "__main__":
    r = Runner().start(requested_by=os.environ.get("ZZZMEMO_ACTOR", "cli"), wait=True)
    print(r["report"])
    sys.exit(0 if r["state"] == "done" else 1)
