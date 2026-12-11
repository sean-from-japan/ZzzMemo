"""Tests for core/gemini_sorter.py. Neither Gemini nor the server is called:
`call` stands in for the agent tools and `ask` for Gemini."""

import pytest

from core import gemini_sorter

KINDS = [
    {"name": "タスク", "status": "active", "fields": [
        {"name": "重要度", "type": "choice", "options": ["高", "中", "低"]},
        {"name": "分類", "type": "choice", "options": ["仕事", "学習"]}]},
    {"name": "メモ", "status": "active", "fields": []},
    {"name": "欲しい物", "status": "active", "fields": []},
    {"name": "資料", "status": "active", "fields": [{"name": "ファイル", "type": "file"}]},
    {"name": "読みたい本", "status": "proposed", "fields": []},
]
LINES = [
    {"id": "e1", "body": "レポート出す　明日", "day": "2026-11-18"},
    {"id": "e2", "body": "歯医者の予約", "day": "2026-11-18"},
    {"id": "e3", "body": "いい天気", "day": "2026-11-18"},
    {"id": "e4", "body": "Python", "day": "2026-11-18"},
    {"id": "e5", "body": "傘", "day": "2026-11-18"},
]


class Tools:
    def __init__(self, lines=LINES, refuse=()):
        self.lines, self.refuse, self.calls = lines, refuse, []

    def __call__(self, tool, **args):
        if tool == "list_unsorted":
            return self.lines
        if tool == "list_kinds":
            return KINDS
        if args.get("entry_id") in self.refuse:
            raise RuntimeError("HTTP 422")
        self.calls.append((tool, args))
        return {}


def test_sorts_with_geminis_decisions_and_checks_them():
    prompts = []

    def ask(prompt):
        prompts.append(prompt)
        return {"decisions": [
            {"entry_id": "e1", "action": "sort", "kind": "タスク", "title": "レポートを出す",
             "due": "2026-11-19T00:00:00",
             "fields": [{"name": "分類", "value": "学習"}, {"name": "重要度", "value": "最高"}]},
            {"entry_id": "e3", "action": "done"},
            {"entry_id": "e4", "action": "review", "question": "『Python』は何ですか。", "options": [
                {"label": "タスク：Pythonを学ぶ", "kind": "タスク", "title": "Pythonを学ぶ"},
                {"label": "資料：だめ", "kind": "資料", "title": "x"},
                {"label": "記録だけにする"}]},
            {"entry_id": "e5", "action": "sort", "kind": "読みたい本", "title": "傘"},  # not active
            {"entry_id": "e2", "action": "done"},  # private: never sent, so not applied
            {"entry_id": "e1", "action": "done"},  # a second decision for one line
        ]}

    t = Tools()
    report = gemini_sorter.sort_new_lines(call=t, ask=ask)
    # the health line is not sent; only the sorting kinds are offered
    assert "歯医者" not in prompts[0] and "レポート出す" in prompts[0]
    assert '"資料"' not in prompts[0] and "読みたい本" not in prompts[0]
    assert t.calls == [
        ("sort_entry", {"entry_id": "e1", "kind": "タスク", "title": "レポートを出す",
                        "due": "2026-11-19T00:00:00", "fields": {"分類": "学習"}}),
        ("mark_entry", {"entry_id": "e3", "state": "done"}),
        ("mark_entry", {"entry_id": "e4", "state": "review", "question": "『Python』は何ですか。",
                        "options": [{"label": "タスク：Pythonを学ぶ", "kind": "タスク", "title": "Pythonを学ぶ"},
                                    {"label": "記録だけにする"}]}),
    ]
    assert report.startswith("Geminiで仕分け 1件（タスク 1）、記録だけ 1件、判断待ち 1件。")
    assert "健康などの語を含む 1件" in report and "使えなかった 1件" in report


def test_bad_due_or_refused_write_leaves_the_line():
    ask = lambda p: {"decisions": [  # noqa: E731
        {"entry_id": "e1", "action": "sort", "kind": "タスク", "title": "出す", "due": "明日"},
        {"entry_id": "e3", "action": "done"}]}
    t = Tools(lines=[LINES[0], LINES[2]], refuse={"e3"})
    report = gemini_sorter.sort_new_lines(call=t, ask=ask)
    assert t.calls == []
    assert "使えなかった 2件" in report


def test_nothing_to_sort_and_only_private_lines_do_not_call_gemini():
    def ask(prompt):
        raise AssertionError("Gemini must not be called")

    assert gemini_sorter.sort_new_lines(call=Tools(lines=[]), ask=ask) == "未仕分けの行はありませんでした。"
    report = gemini_sorter.sort_new_lines(call=Tools(lines=[LINES[1]]), ask=ask)
    assert "健康などの語を含む 1件" in report


def test_missing_key_is_an_error(monkeypatch, tmp_path):
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.setattr(gemini_sorter, "KEY_FILE", tmp_path / "none")
    with pytest.raises(RuntimeError, match="GEMINI_API_KEY"):
        gemini_sorter.sort_new_lines(call=Tools(lines=[LINES[0]]))
    (tmp_path / "keys").write_text("export OTHER=1\nexport GEMINI_API_KEY='k-1'\n")
    monkeypatch.setattr(gemini_sorter, "KEY_FILE", tmp_path / "keys")
    assert gemini_sorter.api_key() == "k-1"
