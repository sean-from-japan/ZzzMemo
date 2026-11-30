"""core/agent_runner.py — start Claude Code on this Mac from the local app.

The ZzzMemo button on the Mac screen (local_app.py, 127.0.0.1) calls this to
run `claude -p "/zzz auto"`: the agent sorts new lines and does up to three
research requests, then its report is shown in the app. Only one run at a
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
                 claude: Optional[str] = None, state_dir: Path = STATE_DIR, workdir: Path = WORKDIR):
        self._run = run or subprocess.run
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
        with self._lock:
            self.last.update(state="failed" if failed else "done", report=report,
                             finished_at=_now(), account=account)
            self.last.update(limit or {})
            self._save()


if __name__ == "__main__":
    r = Runner().start(requested_by=os.environ.get("ZZZMEMO_ACTOR", "cli"), wait=True)
    print(r["report"])
    sys.exit(0 if r["state"] == "done" else 1)
