"""core/gemini_sorter.py — sort new lines with Gemini when Claude cannot run.

The Mac's 「Claudeに頼む」 run (core/agent_runner.py) uses Claude Code. When both
Claude accounts are at their usage limit, the runner calls `sort_new_lines()`
here so the lines still get sorted. Only sorting is done (no research, no work
sessions): Gemini decides, and the decisions are applied through the same
agent tools as Claude (mcp_server.py), as the actor "gemini".

What leaves the Mac: the unsorted lines, their day, and the kinds' names and
choices. Lines that mention health or passwords (PRIVATE_WORDS) are not sent;
they stay unsorted for Claude's next run. The Gemini API free tier may use what
it receives to improve Google's products.

The key is GEMINI_API_KEY from the environment or ~/.secrets.env. The server on
Fly.io holds no LLM key; this runs only on the Mac.

CLI:
    python -m core.gemini_sorter         # sort now and print the report
"""

from __future__ import annotations

import json
import os
import re
import socket
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Callable, Optional

MODEL = os.environ.get("ZZZMEMO_GEMINI_MODEL", "gemini-3.5-flash-lite")
FALLBACK_MODELS = ("gemini-3.5-flash-lite", "gemini-3.1-flash-lite", "gemini-3.6-flash", "gemini-3.5-flash")
KEY_FILE = Path(os.environ.get("ZZZMEMO_GEMINI_KEY_FILE") or Path.home() / ".secrets.env")
ACTOR = "gemini"
# the kinds a line is sorted into (zzz.md section 2); others are filed by Claude
SORT_KINDS = ("タスク", "いつかやる", "欲しい物", "メモ")
# a line containing any of these is not sent to Gemini
PRIVATE_WORDS = ("病院", "医院", "クリニック", "耳鼻", "歯科", "歯医者", "眼科", "皮膚科", "内科",
                 "外科", "精神科", "心療", "薬", "処方", "診察", "受診", "通院", "検査", "症状",
                 "体調", "痛", "熱", "咳", "カウンセリング", "メンタル", "パスワード", "暗証")
DUE_RE = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(:\d{2})?")

RULES = """You sort lines that the user wrote in a Japanese notebook app. For each line,
return one decision:
- "sort" into タスク: something the user has to do. Title: a short Japanese phrase that
  keeps the user's words (「耳鼻科　電話」→「耳鼻科に電話する」). Add no facts.
- "sort" into いつかやる: something the user may do but can put off, with no deadline
  (いつか, 余裕があれば, そのうち, 優先度低, or plainly a nice-to-have).
- "sort" into 欲しい物: something to buy or wanted.
- "sort" into メモ: information worth finding again (a fact, a reference, an idea).
- "done": a diary-like line, a feeling, or something already done; nothing to file.
- "review": unclear, or two readings change what the user would do. Give `question`
  in Japanese naming the readings (「『〜』は、Aのことですか、Bのことですか。」) and
  2-4 `options`; each option's label says what it does (「タスク：〜する」), and an
  option that files an item has kind and title; {"label": "記録だけにする"} alone
  only marks the line sorted.
Due: set `due` only when the line says when. Resolve relative words (明日, 来週の月曜)
from the line's `day`, not from today. Date only → T00:00:00. Never guess.
Fields: fill only what the line states or makes obvious (重要度 only when the line
signals urgency; 分類 when the topic is clear), using only the listed choices.
Use only the kinds listed below. Return a decision for every line.
Return JSON strictly in this format (omit unused optional fields):
{"decisions": [{"entry_id": "...", "action": "sort"|"done"|"review", "kind": "...", "title": "...", "due": "YYYY-MM-DDTHH:MM:SS", "fields": [{"name": "...", "value": "..."}], "question": "...", "options": [{"label": "...", "kind": "...", "title": "...", "due": "..."}]}]}"""


def api_key() -> str:
    key = os.environ.get("GEMINI_API_KEY", "").strip()
    if key or not KEY_FILE.is_file():
        return key
    for line in KEY_FILE.read_text(encoding="utf-8", errors="replace").splitlines():
        line = line.strip().removeprefix("export ").strip()
        if line.startswith("GEMINI_API_KEY="):
            return line.split("=", 1)[1].strip().strip("'\"")
    return ""


def generate(prompt: str, key: str) -> dict:
    """One Gemini call with JSON output, trying fallback models on transient load."""
    body = json.dumps({"contents": [{"role": "user", "parts": [{"text": prompt}]}],
                       "generationConfig": {"responseMimeType": "application/json"}}).encode("utf-8")
    models = list(dict.fromkeys((MODEL, *FALLBACK_MODELS)))
    last_error = ""
    for model in models:
        req = urllib.request.Request(
            f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent",
            data=body, method="POST",
            headers={"Content-Type": "application/json", "x-goog-api-key": key})
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                out = json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            msg = e.read().decode("utf-8", "replace")[:300]
            if e.code in (429, 503):
                last_error = f"{model}: HTTP {e.code}"
                continue
            raise RuntimeError(f"Gemini HTTP {e.code}: {msg}") from None
        except (TimeoutError, socket.timeout) as e:
            last_error = f"{model}: {e}"
            continue
        except urllib.error.URLError as e:
            if isinstance(e.reason, (TimeoutError, socket.timeout)) or "timed out" in str(e.reason).lower():
                last_error = f"{model}: {e.reason}"
                continue
            raise RuntimeError(f"Gemini に接続できません: {e.reason}") from None
        text = "".join(p.get("text", "") for p in out["candidates"][0]["content"]["parts"] if not p.get("thought"))
        return json.loads(text)
    raise RuntimeError(f"Gemini に接続できません: {last_error}")


def _default_call(tool: str, **args: Any) -> Any:
    import mcp_server  # the agent tools; imported here so tests need no network setup
    mcp_server._load_env_file()
    mcp_server.ACTOR = ACTOR
    fn = {f.__name__: f for f in mcp_server.TOOLS}[tool]
    return json.loads(fn(**args))


def _fields(kind: dict, pairs: list) -> dict:
    """Only the kind's choice fields, with one of its listed choices."""
    choices = {f["name"]: f.get("options") or [] for f in kind["fields"] if f["type"] == "choice"}
    return {p["name"]: p["value"] for p in pairs or []
            if p.get("value") in choices.get(p.get("name"), [])}


def _check(d: dict, kinds: dict) -> Optional[dict]:
    """The decision as tool arguments, or None when it cannot be applied as is."""
    if d.get("action") == "done":
        return {"tool": "mark_entry", "state": "done"}
    if d.get("action") == "sort":
        kind = kinds.get(d.get("kind"))
        due = d.get("due") or None
        if not kind or not (d.get("title") or "").strip() or (due and not DUE_RE.fullmatch(due)):
            return None
        return {"tool": "sort_entry", "kind": kind["name"], "title": d["title"].strip(), "due": due,
                "fields": _fields(kind, d.get("fields"))}
    if d.get("action") == "review":
        opts = []
        for o in d.get("options") or []:
            if not (o.get("label") or "").strip():
                continue
            if not o.get("kind"):
                opts.append({"label": o["label"]})
            elif o["kind"] in kinds and (o.get("title") or "").strip() \
                    and not (o.get("due") and not DUE_RE.fullmatch(o["due"])):
                opts.append({k: o[k] for k in ("label", "kind", "title", "due") if o.get(k)})
        if not (d.get("question") or "").strip() or not 2 <= len(opts) <= 4:
            return None
        return {"tool": "mark_entry", "state": "review", "question": d["question"], "options": opts}
    return None


def sort_new_lines(call: Callable[..., Any] = _default_call,
                   ask: Optional[Callable[[str], dict]] = None) -> str:
    """Sort the unsorted lines with Gemini; returns a report in Japanese.
    Raises RuntimeError when the key is missing or Gemini fails."""
    lines = call("list_unsorted")
    if not lines:
        return "未仕分けの行はありませんでした。"
    private = [e for e in lines if any(w in e["body"] for w in PRIVATE_WORDS)]
    send = [e for e in lines if e not in private]
    kinds = {k["name"]: k for k in call("list_kinds") if k["status"] == "active" and k["name"] in SORT_KINDS}
    decisions: list = []
    if send:
        if ask is None:
            key = api_key()
            if not key:
                raise RuntimeError("GEMINI_API_KEY が見つかりません（環境変数か ~/.secrets.env）。")
            ask = lambda prompt: generate(prompt, key)  # noqa: E731
        kind_list = [{"name": k["name"], "fields": [{"name": f["name"], "choices": f.get("options")}
                                                    for f in k["fields"] if f["type"] == "choice"]}
                     for k in kinds.values()]
        prompt = (RULES + "\n\nKinds:\n" + json.dumps(kind_list, ensure_ascii=False)
                  + "\n\nLines:\n" + json.dumps([{"entry_id": e["id"], "day": e["day"], "text": e["body"]}
                                                 for e in send], ensure_ascii=False))
        decisions = ask(prompt).get("decisions") or []

    by_id = {e["id"]: e for e in send}
    filed: list[str] = []
    counts = {"done": 0, "review": 0}
    review_lines: list[str] = []
    applied: set[str] = set()
    for d in decisions:
        entry = by_id.get(d.get("entry_id"))
        args = _check(d, kinds) if entry and entry["id"] not in applied else None
        if not args:
            continue
        tool = args.pop("tool")
        try:
            call(tool, entry_id=entry["id"], **{k: v for k, v in args.items() if v is not None})
        except (RuntimeError, ValueError):
            continue  # the server refused it: the line stays unsorted for Claude
        applied.add(entry["id"])
        if tool == "sort_entry":
            filed.append(f"{args['kind']}：{args['title']}" + (f"（{args['due'][:16].replace('T00:00', '')}）"
                                                             if args.get("due") else ""))
        else:
            counts[args["state"]] += 1
            if args["state"] == "review":
                review_lines.append(f"「{entry['body']}」")
    left = len(send) - len(applied)

    per_kind = {}
    for f in filed:
        per_kind[f.split("：")[0]] = per_kind.get(f.split("：")[0], 0) + 1
    out = [f"Geminiで仕分け {len(filed)}件"
           + (f"（{'・'.join(f'{k} {n}' for k, n in per_kind.items())}）" if per_kind else "")
           + f"、記録だけ {counts['done']}件、判断待ち {counts['review']}件。"]
    out += [f"- {f}" for f in filed]
    if review_lines:
        out.append("判断待ち（アプリの確認画面で選んでください）：" + "、".join(review_lines))
    if private:
        out.append(f"健康などの語を含む {len(private)}件はGeminiに送らず、Claudeの次の実行に残しました。")
    if left:
        out.append(f"Geminiの答えを使えなかった {left}件は、仕分けずに残しました。")
    out.append("変更はアプリの確認画面か /zzz undo で取り消せます。")
    return "\n".join(out)


if __name__ == "__main__":
    print(sort_new_lines())
