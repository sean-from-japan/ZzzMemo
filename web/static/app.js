// ZzzMemo v2 front end. Talks only to /api/entries, /api/kinds, /api/items,
// /api/today and /api/log, and shows stored files from /files/{id}. Text from
// the server is always inserted as text, never as HTML, because agents write it.

const $ = (id) => document.getElementById(id);
const WEEK = ["日", "月", "火", "水", "木", "金", "土"];

const state = {
  kinds: [],
  today: null,
  day: localDay(new Date()),
  kind: null,
  sheetItem: null,
  localCap: null,
};

// The Mac's local helper (local_app.py) adds local files, the folder watcher and
// 「Claudeに頼む」 to this same screen. When the helper serves the screen, the calls
// stay on its origin; on the hosted app they go to 127.0.0.1, tried only on a Mac.
const HELPER = "http://127.0.0.1:5002";
const onHelper = [HELPER, "http://localhost:5002"].includes(location.origin);
const LOCAL = onHelper ? "" : HELPER;
const mayHaveHelper = onHelper || (/Macintosh/.test(navigator.userAgent) && navigator.maxTouchPoints === 0);

// ── helpers ──────────────────────────────────────────────────────────────────

function h(tag, attrs = {}, ...children) {
  const el = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs)) {
    if (v == null || v === false) continue;
    if (k.startsWith("on")) el.addEventListener(k.slice(2), v);
    else if (k === "class") el.className = v;
    else el.setAttribute(k, v === true ? "" : v);
  }
  for (const c of children.flat()) {
    if (c == null || c === false) continue;
    el.append(c instanceof Node ? c : document.createTextNode(String(c)));
  }
  return el;
}

function localDay(d) {
  const p = (n) => String(n).padStart(2, "0");
  return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())}`;
}

function shiftDay(day, n) {
  const d = new Date(day + "T00:00:00");
  d.setDate(d.getDate() + n);
  return localDay(d);
}

function dayLabel(day, withYear = false) {
  const d = new Date(day + "T00:00:00");
  const y = withYear ? `${d.getFullYear()}年` : "";
  return `${y}${d.getMonth() + 1}月${d.getDate()}日（${WEEK[d.getDay()]}）`;
}

function dueInfo(due) {
  if (!due) return null;
  const d = new Date(due);
  const today = localDay(new Date());
  const day = localDay(d);
  const hm = d.getHours() || d.getMinutes() ? ` ${d.getHours()}:${String(d.getMinutes()).padStart(2, "0")}` : "";
  let word = `${d.getMonth() + 1}/${d.getDate()}（${WEEK[d.getDay()]}）`;
  if (day === today) word = "今日";
  else if (day === shiftDay(today, 1)) word = "明日";
  const cls = day < today ? "over" : day <= shiftDay(today, 1) ? "soon" : "";
  return { text: word + hm, cls };
}

let toastTimer;
function toast(msg) {
  const t = $("toast");
  t.textContent = msg;
  t.style.display = "block";
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => (t.style.display = "none"), 3000);
}

async function api(path, opts = {}) {
  const res = await fetch(path, {
    ...opts,
    headers: opts.body ? { "Content-Type": "application/json" } : {},
    body: opts.body ? JSON.stringify(opts.body) : undefined,
  });
  if (res.status === 401) {
    location.href = "/login";
    throw new Error("unauthorized");
  }
  const data = await res.json().catch(() => ({}));
  if (!res.ok) {
    const msg = typeof data.detail === "string" ? data.detail : `エラー（${res.status}）`;
    toast(msg);
    throw new Error(msg);
  }
  return data;
}

const kindById = (id) => state.kinds.find((k) => k.id === id);
// The stored file of an item: the value of its kind's first file field.
function fileOf(item) {
  const f = kindById(item.kind_id)?.fields.find((x) => x.type === "file");
  return f ? item.fields?.[f.name] || null : null;
}
const activeKinds = () => state.kinds.filter((k) => k.status === "active");
// A kind with a "document" field holds texts written in the app's editor.
const docFieldOf = (kind) => kind?.fields.find((f) => f.type === "document") || null;
function urlOf(item) {
  const f = kindById(item.kind_id)?.fields.find((x) => x.type === "url");
  return f ? item.fields?.[f.name] || null : null;
}
function localPathOf(item) {
  const f = kindById(item.kind_id)?.fields.find((x) => x.type === "text" && x.name === "ローカルパス");
  return f ? item.fields?.[f.name] || null : null;
}
const isDriveUrl = (u) => typeof u === "string" && /^https:\/\/(drive|docs)\.google\.com\//.test(u);
async function copyText(text, msg = "パスをコピーしました") {
  try {
    await navigator.clipboard.writeText(text);
  } catch {
    const ta = h("textarea", { style: "position:fixed;opacity:0" }, text);
    document.body.append(ta);
    ta.select();
    document.execCommand("copy");
    ta.remove();
  }
  toast(msg);
}
const canReadLocally = (item) => !!(state.localCap?.local_files && localPathOf(item));
// Where tapping an item goes: the reading screen for a file or local path,
// the editor for a document, else nowhere (external URL opens via openItem).
function openHref(item) {
  if (fileOf(item)) return `#read/${item.id}`;
  if (docFieldOf(kindById(item.kind_id))) return `#doc/${item.id}`;
  if (canReadLocally(item)) return `#read/${item.id}`;
  return null;
}
function openItem(item) {
  const href = openHref(item);
  if (href) return (location.hash = href);
  const url = urlOf(item);
  if (url) {
    api(`/api/items/${item.id}/opened`, { method: "POST" }).catch(() => {});
    window.open(url, "_blank", "noopener,noreferrer");
    return;
  }
  openSheet(item);
}
const FILE_WORDS = { pdf: "PDF", html: "HTML", docx: "Word", md: "Markdown", txt: "テキスト",
  png: "画像", jpg: "画像", gif: "画像", webp: "画像" };
const fileWord = (file) => FILE_WORDS[file.split(".").pop()] || "ファイル";
// A time as the server stores it: local, without a zone
function localTime(ms) {
  const d = new Date(ms);
  const p = (n) => String(n).padStart(2, "0");
  return `${localDay(d)}T${p(d.getHours())}:${p(d.getMinutes())}:${p(d.getSeconds())}`;
}
// The date of a file item's document (its last change before upload), e.g.
// 「8月29日」; the year is added when it is not this year.
function fileDate(item) {
  if (!item.file_at) return null;
  const d = new Date(item.file_at.length === 10 ? `${item.file_at}T00:00` : item.file_at);
  if (isNaN(d)) return null;
  const md = `${d.getMonth() + 1}月${d.getDate()}日`;
  return d.getFullYear() === new Date().getFullYear() ? md : `${d.getFullYear()}年${md}`;
}
// The field a kind's items are grouped by: its 分類, else its first choice field.
const groupFieldOf = (kind) =>
  kind?.fields.find((x) => x.type === "choice" && x.name === "分類") || kind?.fields.find((x) => x.type === "choice") || null;
// An option's mark: its icon from the field definition (else its first
// letter) on a tint picked by the option's place in the list.
function optionMark(f, value) {
  const i = f.options.indexOf(value);
  const hue = i < 0 ? null : Math.round((i * 137.5 + 20) % 360);
  return h("span", { class: "cat-icon", style: hue === null ? "" : `--hue:${hue}`, "aria-hidden": "true" },
    f.icons?.[value] || (value || "・").slice(0, 1));
}

// ── tabs ─────────────────────────────────────────────────────────────────────

function currentTab() {
  const t = location.hash.slice(1);
  if (t.startsWith("read/")) return "read";
  if (t.startsWith("doc/")) return "doc";
  if (t.startsWith("list/")) return "list";
  return ["today", "list", "review"].includes(t) ? t : "today";
}

async function showTab() {
  await saveMemo(); // a memo still being typed belongs to the item that was open
  await savePageState();
  await saveDoc();
  const tab = currentTab();
  if (tab !== "read" && tab !== "doc") state.from = location.hash || "#today";
  document.body.classList.toggle("reading", tab === "read" || tab === "doc");
  ambientPlay();
  document.querySelectorAll("section.view").forEach((s) => s.classList.toggle("on", s.id === tab));
  // 資料 is the list screen of the kind that holds files, reachable in one tap
  const files = filesKind();
  const navTab = files && location.hash.startsWith(`#list/${encodeURIComponent(files.id)}`) ? "files"
    : tab === "read" || tab === "doc" ? null : tab;
  document.querySelectorAll("[data-tab]").forEach((a) => a.classList.toggle("on", a.dataset.tab === navTab));
  if (tab !== "read") $("read-frame").removeAttribute("src");
  if (tab !== "doc") { $("doc-frame").removeAttribute("src"); state.docItem = null; }
  if (tab === "read") await renderRead(location.hash.slice(6));
  if (tab === "doc") await renderDoc(location.hash.slice(5));
  if (tab === "today") await renderToday();
  if (tab === "list") await renderList();
  if (tab === "review") await renderReview();
}

async function refreshBadge() {
  const [kinds, entries] = await Promise.all([
    api("/api/kinds?status=proposed"),
    api("/api/entries?state=review"),
  ]);
  const n = kinds.kinds.length + entries.entries.length + state.kinds.filter((k) => k.proposed_fields).length;
  $("review-badge").textContent = n ? String(n) : "";
}

async function loadKinds() {
  state.kinds = (await api("/api/kinds")).kinds;
  const files = filesKind();
  $("files-tab").hidden = !files;
  if (files) $("files-tab").href = `#list/${encodeURIComponent(files.id)}`;
}
const filesKind = () => activeKinds().find((k) => k.fields.some((f) => f.type === "file"));

// ── item row (shared by today and list) ──────────────────────────────────────

// An agent's note in the home feed: the first lines of its newest 【Claude…】
// block (or of the whole body). The whole note opens in the reader.
const latestNoteAt = (body) => Math.max(body.lastIndexOf("【Claude"), 0);
const updateBody = (body) => h("div", { class: "update-body" }, body.slice(latestNoteAt(body)));

// ── reader: an agent's update or a work session, read in full ───────────────
// research notes cite their sources; the links open in a new tab
const readerText = (text) => h("div", { class: "reader-text" }, ...text.split(/(https?:\/\/[^\s）)」』、。]+)/).map((part, i) =>
  i % 2 ? h("a", { href: part, target: "_blank", rel: "noopener noreferrer" }, part) : part));
function openReader({ title, meta = [], sections = [], earlier = null, actions = [] }) {
  $("reader-title").textContent = title;
  $("reader-meta").replaceChildren(...meta.filter(Boolean));
  $("reader-body").replaceChildren(
    ...sections.filter(([, text]) => text).map(([head, text]) => [head ? h("h4", {}, head) : "", readerText(text)]).flat(),
    ...(earlier ? [h("details", {}, h("summary", {}, earlier[0]), readerText(earlier[1]))] : []));
  $("reader-actions").replaceChildren(...actions, h("span", { class: "spacer" }),
    h("button", { class: "btn", type: "button", onclick: () => $("reader").close() }, "閉じる"));
  $("reader").showModal();
  $("reader").scrollTop = 0;
}

function openUpdate(item) {
  const body = item.body || "";
  const at = latestNoteAt(body);
  const kind = kindById(item.kind_id);
  const close = (fn) => () => { $("reader").close(); fn(); };
  openReader({
    title: item.title,
    meta: [kind ? h("span", { class: "tag" }, kind.name) : null, updateTag(item)],
    sections: [[at > 0 ? "エージェントの更新" : "本文", body.slice(at) || "（本文はありません）"]],
    earlier: at > 0 ? ["それより前の本文", body.slice(0, at).trim()] : null,
    actions: [
      h("button", { class: "btn primary", type: "button", onclick: close(() => ackItem(item)) }, "✓ 確認"),
      openHref(item) || urlOf(item) ? h("button", { class: "btn", type: "button", onclick: close(() => openItem(item)) }, "資料を開く") : null,
      h("button", { class: "btn", type: "button", onclick: close(() => openSheet(item)) }, "編集"),
    ].filter(Boolean),
  });
}

function itemRow(item, { showKind = false, groupedBy = null, showBody = false, subTags = [], actions = [], onOpen = openItem } = {}) {
  const kind = kindById(item.kind_id);
  const due = dueInfo(item.due);
  const done = item.status === "done";
  const file = fileOf(item);
  const url = urlOf(item);
  const localPath = localPathOf(item);
  const href = openHref(item);
  const types = Object.fromEntries((kind?.fields || []).map((f) => [f.name, f.type]));
  const extras = Object.entries(item.fields || {})
    .filter(([k, v]) => v !== null && v !== "" && v !== false
      && types[k] !== "file" && types[k] !== "document" && types[k] !== "url"
      && k !== "ローカルパス" && k !== groupedBy)
    .map(([k, v]) => k === groupFieldOf(kind)?.name
      ? h("span", { class: "tag plain cat" }, optionMark(groupFieldOf(kind), v), v)
      : h("span", { class: "tag plain" }, v === true ? k : `${k}：${v}`));
  const isDoc = !!docFieldOf(kind);
  const badge = file ? fileWord(file)
    : isDoc ? "文書"
    : url ? (isDriveUrl(url) ? "Drive" : "リンク")
    : localPath ? "ローカル" : null;
  const rowActions = [...actions];
  // the path can be copied from the sheet; a row only needs the way in
  if (href || url || localPath) {
    rowActions.push(h("button", {
      class: "more", type: "button", "aria-label": "詳細", title: "詳細",
      onclick: (e) => { e.stopPropagation(); openSheet(item); },
    }, "⋯"));
  }
  return h("li", { class: "row" + (done ? " is-done" : "") },
    h("input", {
      type: "checkbox", class: "check", checked: done, "aria-label": "完了",
      onchange: async (e) => {
        await api(`/api/items/${item.id}`, { method: "PATCH", body: { status: e.target.checked ? "done" : "open" } });
        toast(e.target.checked ? "完了にしました" : "未完了に戻しました");
        showTab();
      },
    }),
    // An item with a file, document, or URL opens its screen/tab; the sheet is one tap away.
    h("div", { class: "main open", onclick: () => onOpen(item) },
      h("span", { class: "title" }, item.pinned ? h("span", { class: "pin", "aria-label": "ピン" }, "★ ") : null, item.title,
        badge ? h("span", { class: "tag kind-of" }, badge) : null),
      showBody && item.body ? updateBody(item.body) : null,
      h("div", { class: "sub" },
        showKind && kind ? h("span", { class: "tag" }, kind.name) : null,
        ...subTags,
        (file || url || localPath) && fileDate(item) ? h("span", {}, `${fileDate(item)}更新`) : null,
        item.opened_at ? h("span", {}, `${dueInfo(item.opened_at).text.replace(/ .*/, "")}に開いた`) : null,
        due ? h("span", { class: `due ${due.cls}` }, due.text) : null,
        extras,
      ),
    ),
    rowActions.length ? h("div", { class: "row-actions" }, ...rowActions) : null,
  );
}

function fill(listEl, rows, emptyText) {
  listEl.replaceChildren(...(rows.length ? rows : [h("li", { class: "empty" }, emptyText)]));
}

// ── today ────────────────────────────────────────────────────────────────────

function entryRow(e) {
  const li = h("li", { class: "row" });
  const stateTag = { done: h("span", { class: "tag ok" }, "仕分け済み"), review: h("span", { class: "tag warn" }, "判断待ち") }[e.state];
  const time = e.created_at ? e.created_at.slice(11, 16) : "";
  const menu = h("div", { class: "menu", hidden: true },
    h("button", { class: "btn small", type: "button", onclick: () => editEntry(li, e) }, "書き直す"),
    e.state !== "done"
      ? h("button", { class: "btn small", type: "button", onclick: () => setEntryState(e, "done") }, "仕分け済みにする")
      : h("button", { class: "btn small", type: "button", onclick: () => setEntryState(e, "new") }, "未処理に戻す"),
    h("button", { class: "btn small danger", type: "button", onclick: () => deleteEntry(e) }, "削除"),
  );
  // the agent's question and its choices, while the line still waits
  const r = e.state === "review" && e.review && e.review.chosen == null ? e.review : null;
  li.append(
    h("span", { class: `dot ${e.state === "new" ? "" : e.state}`, title: e.state }),
    h("div", { class: "main" },
      h("span", { class: "title" }, e.body),
      h("div", { class: "sub" }, time, stateTag),
      r ? h("div", { class: "question" }, r.question) : null,
      r ? h("div", { class: "choices" }, ...r.options.map((o, i) =>
        h("button", { class: "btn small", type: "button", onclick: () => chooseOption(e, i, o) }, o.label))) : null,
      menu,
    ),
    h("button", { class: "more", type: "button", "aria-label": "操作", onclick: () => (menu.hidden = !menu.hidden) }, "⋯"),
  );
  return li;
}

function editEntry(li, e) {
  const input = h("input", { value: e.body, "aria-label": "書き直す" });
  const save = async () => {
    if (input.value.trim() && input.value !== e.body) {
      await api(`/api/entries/${e.id}`, { method: "PATCH", body: { body: input.value } });
    }
    renderToday();
  };
  input.addEventListener("keydown", (ev) => {
    if (ev.key === "Enter" && !ev.isComposing) save();
    if (ev.key === "Escape") renderToday();
  });
  li.replaceChildren(h("div", { class: "edit-line" }, input,
    h("button", { class: "btn small primary", type: "button", onclick: save }, "保存")));
  input.focus();
}

async function chooseOption(e, i, o) {
  await api(`/api/entries/${e.id}/choice`, { method: "POST", body: { index: i } });
  toast(o.kind ? `「${o.title}」を${o.kind}に入れました。確認画面から戻せます` : "仕分け済みにしました");
  showTab();
  refreshBadge();
}

async function setEntryState(e, st) {
  await api(`/api/entries/${e.id}`, { method: "PATCH", body: { state: st } });
  showTab();
  refreshBadge();
}

async function deleteEntry(e) {
  await api(`/api/entries/${e.id}`, { method: "DELETE" });
  toast("削除しました。確認画面の「最近の変更」から戻せます");
  showTab();
}

async function ackItem(item) {
  await api(`/api/items/${item.id}/ack`, { method: "POST", body: { ack: true } });
  toast("確認済みにしました。確認画面から戻せます");
  renderToday();
}

async function snoozeItem(item, days = 7) {
  await api(`/api/items/${item.id}/snooze`, { method: "POST", body: { days } });
  toast(`${days}日間見送りました。確認画面から戻せます`);
  renderToday();
}

function updateTag(item) {
  const actor = item.agent_actor && item.agent_actor !== "agent" ? item.agent_actor : "エージェント";
  const at = item.agent_updated_at ? item.agent_updated_at.slice(5, 16).replace("T", " ") : "";
  return h("span", { class: "tag plain" }, at ? `${actor} ${at}` : actor);
}

function staleTag(item) {
  return h("span", { class: "tag warn" }, `${item.stale_days ?? 14}日更新なし`);
}

async function renderToday() {
  const todayStr = localDay(new Date());
  const now = new Date();
  $("hero-date").textContent = `${now.getFullYear()}年 ${dayLabel(todayStr)}`;
  $("day-label").textContent = state.day === todayStr ? "今日のメモ" : dayLabel(state.day, state.day.slice(0, 4) !== todayStr.slice(0, 4));
  $("day-next").disabled = state.day >= todayStr;
  $("day-today").hidden = state.day === todayStr;

  const [today, entries] = await Promise.all([
    api("/api/today"),
    state.day === todayStr ? null : api(`/api/entries?day=${state.day}`),
  ]);
  state.today = today;

  const updates = today.updates || [];
  fill($("updates"), updates.map((i) => itemRow(i, {
    showKind: true,
    showBody: true,
    onOpen: openUpdate,
    subTags: [updateTag(i)],
    actions: [h("button", {
      class: "btn small", type: "button",
      onclick: (e) => { e.stopPropagation(); ackItem(i); },
    }, "✓ 確認")],
  })), "新しい更新はありません");
  $("updates-count").textContent = updates.length ? `${updates.length}件` : "";

  // Shown when some kind has a file, document, or url field
  const fileKind = activeKinds().find((k) => k.fields.some((f) => f.type === "file" || f.type === "url"));
  const readKinds = activeKinds().filter((k) => k.fields.some((f) => f.type === "file" || f.type === "document" || f.type === "url"));
  $("reading-panel").hidden = !readKinds.length;
  fill($("reading"), today.reading.map((i) => itemRow(i, { showKind: readKinds.length > 1 })), "まだ資料はありません");
  $("reading-all").href = fileKind ? `#list/${encodeURIComponent(fileKind.id)}` : "#list";
  // Jump straight to one 分類's card in the list
  const groupField = groupFieldOf(fileKind);
  const jump = $("reading-jump");
  jump.hidden = !groupField;
  if (groupField) {
    const { items } = await api(`/api/items?kind=${encodeURIComponent(fileKind.id)}&status=open`);
    const counts = {};
    for (const i of items) counts[i.fields?.[groupField.name] || ""] = (counts[i.fields?.[groupField.name] || ""] || 0) + 1;
    jump.replaceChildren(h("option", { value: "" }, `${groupField.name}から選ぶ`),
      ...[...groupField.options, ""].filter((o) => counts[o]).map((o) => h("option", { value: o || " " }, `${groupField.icons?.[o] ? groupField.icons[o] + " " : ""}${o || `${groupField.name}なし`}（${counts[o]}）`)));
    jump.onchange = () => {
      if (!jump.value) return;
      location.hash = `#list/${encodeURIComponent(fileKind.id)}/${encodeURIComponent(jump.value === " " ? NO_GROUP : jump.value)}`;
    };
  }

  const dueIds = new Set(today.due_soon.map((i) => i.id));
  fill($("due-soon"), today.due_soon.map((i) => itemRow(i, { showKind: true })), "3日以内の期日はありません");
  $("due-count").textContent = today.due_soon.length ? `${today.due_soon.length}件` : "";

  const stale = today.stale || [];
  fill($("stale"), stale.map((i) => itemRow(i, {
    showKind: true,
    subTags: [staleTag(i)],
    actions: [h("button", {
      class: "btn small", type: "button",
      onclick: (e) => { e.stopPropagation(); snoozeItem(i, 7); },
    }, "7日見送る")],
  })), "忘れかけの項目はありません");
  $("stale-count").textContent = stale.length ? `${stale.length}件` : "";

  const list = entries ? entries.entries : today.entries;
  fill($("entries"), list.map(entryRow), state.day === todayStr ? "まだ何も書いていません" : "この日のメモはありません");
  $("entries-count").textContent = list.length ? `${list.length}件` : "";
  const unsorted = today.unsorted_count || 0;
  $("unsorted-badge").textContent = state.day === todayStr && unsorted ? `未処理 ${unsorted}` : "";

  const tasks = today.open_tasks.filter((i) => !dueIds.has(i.id));
  fill($("open-tasks"), tasks.map((i) => itemRow(i)), "未完了のタスクはありません");
  $("tasks-count").textContent = tasks.length ? `${tasks.length}件` : "";
  const taskKind = activeKinds().find((k) => k.name === "タスク");
  $("tasks-all").href = taskKind ? `#list/${encodeURIComponent(taskKind.id)}` : "#list";
  if (state.localCap?.agent_run) showAgentRun(await api(`${LOCAL}/api/local/agent-run`).catch(() => null));
  if (state.localCap?.work_sessions) showWorkSessions(await api(`${LOCAL}/api/local/work-sessions`).catch(() => null));
}

// Background sessions working on large tasks (`claude --bg`). The desktop app
// does not list them; a row opens what the session was asked and its latest
// reply (core/agent_runner.work_session_detail, CLI `read_work_session`).
const WORK_STATES = { done: "完了", failed: "止まった", stopped: "止めた", blocked: "返事待ち" };
const workTag = (s) => h("span", { class: s.state === "blocked" ? "tag warn" : s.state === "done" ? "tag ok" : "tag" },
  WORK_STATES[s.state] || "作業中");
function showWorkSessions(res) {
  const list = (res?.sessions || []).slice(0, 5);
  $("work-sessions").hidden = !list.length;
  $("work-sessions").replaceChildren(...list.map((s) => h("li", { class: "row" },
    h("div", { class: "main open", onclick: () => openWorkSession(s) },
      h("span", { class: "title" }, s.name),
      h("div", { class: "sub" }, workTag(s),
        s.cwd ? h("span", {}, s.cwd.split("/").pop()) : null,
        s.started_at ? h("span", {}, s.started_at.slice(5, 16).replace("T", " ")) : null)))));
}

async function openWorkSession(s) {
  const d = await api(`${LOCAL}/api/local/work-sessions/${encodeURIComponent(s.id)}`).catch(() => null);
  const close = (fn) => () => { $("reader").close(); fn(); };
  openReader({
    title: s.name,
    meta: [workTag(s), s.cwd ? h("span", { class: "tag plain" }, s.cwd.split("/").pop()) : null],
    sections: d ? [
      [s.state === "blocked" ? "Claudeからの質問" : s.state === "done" ? "Claudeの報告" : "Claudeの最新の返事", d.reply || "（まだ返事はありません）"],
      ["頼んだ内容", d.brief],
    ] : [["", "このセッションの記録が見つかりませんでした"]],
    actions: [
      d?.item_id ? h("button", {
        class: "btn", type: "button",
        onclick: close(async () => openUpdate(await api(`/api/items/${d.item_id}`))),
      }, "タスクを見る") : null,
      // answering a question happens in a terminal; the command stays out of the way
      h("button", {
        class: "quiet-link", type: "button",
        onclick: () => copyText(`claude attach ${s.id}`, "コマンドをコピーしました。ターミナルに貼ると、このセッションで返事ができます"),
      }, "ターミナルで開くコマンドをコピー"),
    ].filter(Boolean),
  });
}

// Only the helper on this Mac (local_app.py) can start Claude Code; the button
// shows wherever the helper answers. CLI: `python -m core.agent_runner`.
const AGENT_STATES = { running: "Claudeが作業中です", done: "Claudeの作業が終わりました", failed: "Claudeの作業が途中で止まりました" };
// a refusal at Claude's usage limit (core/agent_runner.py sets reason and resets;
// "both" when the other account's retry hit its limit too; account "gemini" when
// the new lines were then sorted with Gemini, core/gemini_sorter.py)
const agentStateText = (run) => run?.account === "gemini"
  ? `Claudeの利用上限のため、Geminiで仕分けだけ行いました${run.resets ? `（Claudeは${run.resets}に戻ります）` : ""}`
  : run?.reason === "usage_limit"
  ? `Claudeの利用上限のため止まりました${run.both ? "（2つのアカウントとも）" : ""}${run.resets ? `。${run.resets}に戻ります` : ""}`
  : (AGENT_STATES[run?.state] || "終わりました") + (run?.account === "fallback" ? "（もう一方のアカウントで実行）" : "");
function showAgentRun(run) {
  const btn = $("agent-run-start");
  btn.hidden = false;
  const running = run?.state === "running";
  btn.disabled = running;
  btn.textContent = running ? "作業中…" : "Claudeに頼む";
  const box = $("agent-run");
  box.hidden = !run || run.state === "idle";
  if (box.hidden) return;
  const at = (s) => (s ? s.slice(5, 16).replace("T", " ") : "");
  $("agent-run-state").textContent = running
    ? `${AGENT_STATES.running}（${at(run.started_at)}から）`
    : `${agentStateText(run)}（${at(run.finished_at)}）`;
  $("agent-run-report").textContent = run.report || "";
  clearTimeout(state.agentPoll);
  if (running) {
    state.agentPoll = setTimeout(async () => {
      const next = await api(`${LOCAL}/api/local/agent-run`).catch(() => null);
      if (next?.state !== "running") { toast(agentStateText(next)); renderToday(); }
      else showAgentRun(next);
    }, 5000);
  }
}

async function startAgentRun() {
  // the custom header tells the local app this came from its own screen
  const res = await fetch(`${LOCAL}/api/local/agent-run`, { method: "POST", headers: { "X-ZzzMemo-Local": "1" } });
  const run = await res.json().catch(() => ({}));
  if (!res.ok) { toast(typeof run.detail === "string" ? run.detail : `エラー（${res.status}）`); return; }
  toast(run.already_running ? "すでに作業中です" : "Claudeに頼みました。仕分けと調べもののあと、大きな作業は別のセッションで始めます");
  showAgentRun(run);
}

function autoGrow(ta) {
  ta.style.height = "auto";
  ta.style.height = ta.scrollHeight + "px";
}

async function submitCapture(ev) {
  ev?.preventDefault();
  const ta = $("capture-text");
  const text = ta.value.trim();
  if (!text) return;
  const r = await api("/api/entries", { method: "POST", body: { body: text, day: state.day } });
  ta.value = "";
  autoGrow(ta);
  toast(r.entries.length > 1 ? `${r.entries.length}行を追加しました` : "追加しました");
  renderToday();
}

// ── list ─────────────────────────────────────────────────────────────────────

// 一覧 is a few screens deep; going deeper slides in from the right, going
// back (←, or the browser's back) slides in from the left.
//   #list                  big cards, one per kind
//   #list/<kind>           a kind holding files: big cards, one per 分類
//   #list/<kind>/<分類>    its items (* = all of the kind, _none = no 分類)
// A kind without files goes from #list/<kind> straight to its items.
const NO_GROUP = "_none";
function listRoute() {
  const [, kindId, group] = location.hash.slice(1).split("/").map((p) => p && decodeURIComponent(p));
  const kind = kindById(kindId) || null;
  const landing = !!kind && !!groupFieldOf(kind) && kind.fields.some((f) => f.type === "file" || f.type === "url");
  return { kind, group: kind && group ? group : null, landing };
}

async function renderList() {
  const { kind, group, landing } = listRoute();
  const depth = !kind ? 0 : group === null ? 1 : 2;
  if (state.listView !== location.hash) {
    const el = kind ? $("kind-view") : $("chooser");
    $("chooser").hidden = !!kind;
    $("kind-view").hidden = !kind;
    if (state.listView !== undefined) {
      // a transform on the screen would unstick the title bar, so it is removed after
      el.classList.remove("enter-fwd", "enter-back");
      void el.offsetWidth;
      el.classList.add(depth >= state.listDepth ? "enter-fwd" : "enter-back");
      el.addEventListener("animationend", () => el.classList.remove("enter-fwd", "enter-back"), { once: true });
      scrollTo({ top: 0 });
    }
    state.listView = location.hash;
    state.listDepth = depth;
  }
  if (!kind) return renderChooser();
  state.kind = kind.id;
  const f = groupFieldOf(kind);
  const kindHref = `#list/${encodeURIComponent(kind.id)}`;
  const showLanding = landing && depth === 1;
  state.group = f && group && group !== "*" && group !== NO_GROUP ? group : null;
  $("kind-back").href = landing && depth === 2 ? kindHref : "#list";
  $("list-title").replaceChildren(...(f && group && group !== "*"
    ? [optionMark(f, state.group || ""), state.group || `${f.name}なし`]
    : [group === "*" ? `${kind.name}：すべて` : kind.name]));
  const toggle = $("kind-main-toggle");
  toggle.hidden = depth === 2 && landing;
  toggle.textContent = kind.main ? "★" : "☆";
  toggle.title = kind.main ? "よく使う種類から外す" : "よく使う種類にする（大きいボタンになります）";
  toggle.setAttribute("aria-label", toggle.title);
  toggle.onclick = async () => {
    await api(`/api/kinds/${kind.id}/main`, { method: "POST", body: { main: !kind.main } });
    await loadKinds();
    toast(kind.main ? "ほかの種類に移しました" : "よく使う種類にしました");
    renderList();
  };
  $("kind-upload").hidden = !kind.fields.some((x) => x.type === "file");
  $("kind-add-link").hidden = !kind.fields.some((x) => x.type === "url");
  $("cat-landing").hidden = !showLanding;
  $("list-panel").hidden = showLanding;

  const showDone = !showLanding && $("show-done").checked;
  const data = await api(`/api/items?kind=${encodeURIComponent(kind.id)}&status=${showDone ? "all" : "open"}`);
  let items = data.items.filter((i) => i.status !== "trashed");
  if (showLanding) return renderCatLanding(kind, f, items, kindHref);
  if (f && group && group !== "*") {
    items = items.filter((i) => (i.fields?.[f.name] || "") === (state.group || "")).sort(byPriority);
    $("items").classList.remove("cards");
    fill($("items"), items.map((i) => itemRow(i, { groupedBy: f.name })), showDone ? "まだ何もありません" : "未完了のものはありません");
  } else {
    fill($("items"), groupedRows(kind, items), showDone ? "まだ何もありません" : "未完了のものはありません");
  }
  const open = items.filter((i) => i.status === "open").length;
  $("items-count").textContent = open ? `${open}件` : "";
}

// Pinned first, then the most recently opened, then the newest document,
// then the list's own order; done items last.
const priorityRank = (i) => [i.status === "done" ? 1 : 0, i.pinned ? 0 : 1, i.opened_at ? 0 : 1, i.opened_at || ""];
function byPriority(a, b) {
  const [x, y] = [priorityRank(a), priorityRank(b)];
  for (let k = 0; k < 3; k++) if (x[k] !== y[k]) return x[k] - y[k];
  // then the most recently opened, then the newest document
  return y[3].localeCompare(x[3]) || (b.file_at || "").localeCompare(a.file_at || "");
}

// One big card per 分類, in the order of its options, each with a peek at its
// first three items; a title in the peek opens that item directly.
function renderCatLanding(kind, f, items, kindHref) {
  const groups = {};
  for (const i of items) (groups[i.fields?.[f.name] || ""] ||= []).push(i);
  const names = [...f.options, ""].filter((o) => groups[o]?.length);
  const cards = names.map((o, n) => {
    const g = groups[o].sort(byPriority);
    const mark = optionMark(f, o);
    const href = `${kindHref}/${encodeURIComponent(o || NO_GROUP)}`;
    return h("div", {
      class: "cat-card", role: "link", tabindex: "0", style: `${mark.getAttribute("style") || ""};animation-delay:${n * 60}ms`,
      onclick: () => (location.hash = href),
      onkeydown: (e) => { if (e.key === "Enter") location.hash = href; },
    },
      h("div", { class: "cat-head" }, mark, h("span", { class: "cat-name" }, o || `${f.name}なし`), h("span", { class: "count" }, `${g.length}件`)),
      h("ul", { class: "cat-peek" }, ...g.slice(0, 3).map((i) => {
        const ihref = openHref(i);
        const iurl = !ihref ? urlOf(i) : null;
        return h("li", {},
          h("a", {
            href: ihref || iurl || href,
            target: iurl ? "_blank" : null,
            rel: iurl ? "noopener noreferrer" : null,
            onclick: (e) => {
              e.stopPropagation();
              if (iurl) api(`/api/items/${i.id}/opened`, { method: "POST" }).catch(() => {});
            },
          }, i.pinned ? "★ " : "", i.title),
          fileDate(i) ? h("span", { class: "peek-date" }, fileDate(i)) : null);
      })),
      g.length > 3 ? h("div", { class: "cat-more" }, `ほか${g.length - 3}件`) : null,
      h("span", { class: "go", "aria-hidden": "true" }, "→"));
  });
  $("cat-landing").replaceChildren(
    cards.length ? h("div", { class: "cat-grid" }, ...cards) : h("p", { class: "empty" }, "未完了のものはありません"),
    h("a", { class: "cat-all", href: `${kindHref}/*` }, `すべてを分類ごとに見る →`));
}

async function renderChooser() {
  const kinds = activeKinds();
  const { items } = await api("/api/items?status=open");
  const byKind = {};
  for (const i of items) (byKind[i.kind_id] ||= []).push(i);
  const card = (k, big, n) => {
    const its = byKind[k.id] || [];
    const f = big ? groupFieldOf(k) : null;
    const counts = {};
    if (f) for (const i of its) if (i.fields?.[f.name]) counts[i.fields[f.name]] = (counts[i.fields[f.name]] || 0) + 1;
    return h("a", { class: "choose-card" + (big ? " big" : ""), href: `#list/${encodeURIComponent(k.id)}`, style: `animation-delay:${n * 60}ms` },
      h("div", { class: "choose-head" }, h("span", { class: "choose-name" }, k.name), h("span", { class: "count" }, `${its.length}件`)),
      f && Object.keys(counts).length
        ? h("div", { class: "choose-groups" }, f.options.filter((o) => counts[o]).map((o) =>
            h("span", { class: "tag plain cat" }, optionMark(f, o), `${o} ${counts[o]}`)))
        : null,
      h("span", { class: "go", "aria-hidden": "true" }, "→"));
  };
  const main = kinds.filter((k) => k.main);
  const rest = main.length ? kinds.filter((k) => !k.main) : kinds;
  $("choose-main").replaceChildren(...main.map((k, n) => card(k, true, n)));
  $("choose-more").replaceChildren(...rest.map((k, n) => card(k, false, main.length + n)));
  $("choose-more-label").hidden = !main.length || !rest.length;
}

// One card per value of the kind's 分類 (or its first choice field). Cards
// follow the order of the field's options, so reordering the options (the
// user approves it in 確認) reorders the cards; items without a value come
// last. Inside a card: pinned first, then the most recently opened, then the
// list's own order. A long card shows its first few and folds the rest.
const CARD_ROWS = 5;
function groupedRows(kind, items) {
  const f = groupFieldOf(kind);
  $("items").classList.toggle("cards", !!f);
  if (!f) return items.map((i) => itemRow(i));
  const order = [...f.options, ""];
  const groups = new Map(order.map((o) => [o, []]));
  for (const i of items) (groups.get(i.fields?.[f.name] || "") ?? groups.get("")).push(i);
  return [...groups].filter(([, g]) => g.length).map(([name, g]) => {
    g.sort(byPriority);
    const rows = g.map((i) => itemRow(i, { groupedBy: f.name }));
    const list = h("ul", { class: "rows" }, ...rows.slice(0, CARD_ROWS));
    const more = rows.length > CARD_ROWS
      ? h("button", { class: "gcard-more", type: "button", onclick: (e) => { list.append(...rows.slice(CARD_ROWS)); e.target.remove(); } },
          `ほか${rows.length - CARD_ROWS}件を表示`)
      : null;
    const mark = optionMark(f, name);
    return h("li", { class: "gcard", "data-group": name, style: mark.getAttribute("style") },
      h("h3", {}, mark, name || `${f.name}なし`, h("span", { class: "count" }, `${g.length}件`)),
      list, more);
  });
}

async function addItem(ev) {
  ev.preventDefault();
  const input = $("add-item-title");
  const title = input.value.trim();
  if (!title || !state.kind) return;
  // added inside one 分類: the new item belongs to it
  const f = groupFieldOf(kindById(state.kind));
  const fields = f && state.group ? { [f.name]: state.group } : {};
  const item = await api("/api/items", { method: "POST", body: { kind: state.kind, title, fields } });
  input.value = "";
  // a new document opens in the editor
  if (docFieldOf(kindById(state.kind))) location.hash = `#doc/${item.id}`;
  else renderList();
}

// Files the user picked or dropped in a kind with a file field: each becomes
// an item titled after the file, in the 分類 on screen, dated by the file's
// last change. The same API as add_file, so agents can do it too.
async function uploadFiles(files) {
  const kind = kindById(state.kind);
  const ff = kind?.fields.find((x) => x.type === "file");
  if (!ff || !files.length) return;
  const g = groupFieldOf(kind);
  const sf = kind?.fields.find((x) => x.type === "choice" && x.name === "保管先" && x.options?.includes("ZzzMemo"));
  let added = 0;
  for (const file of files) {
    if (file.size > 5 * 1024 * 1024) {
      const mb = (file.size / (1024 * 1024)).toFixed(1);
      toast(`${file.name} は ${mb} MB（5MB超）です。大容量は Google Drive 保管をおすすめします`);
      await new Promise((r) => setTimeout(r, 1500));
    }
    toast(`${file.name} を上げています…`);
    const res = await fetch(`/api/files?name=${encodeURIComponent(file.name)}`, { method: "POST", body: file });
    if (res.status === 401) return (location.href = "/login");
    const data = await res.json().catch(() => ({}));
    if (!res.ok) {
      toast(`${file.name} は上げられませんでした（${data.detail || res.status}）`);
      await new Promise((r) => setTimeout(r, 2500));
      continue;
    }
    const fields = {
      [ff.name]: data.id,
      ...(g && state.group ? { [g.name]: state.group } : {}),
      ...(sf ? { [sf.name]: "ZzzMemo" } : {}),
    };
    await api("/api/items", { method: "POST", body: {
      kind: kind.id, title: file.name.replace(/\.[^.]+$/, ""), fields, file_at: localTime(file.lastModified) } });
    added++;
  }
  if (added) toast(`${added}件を追加しました`);
  renderList();
}

// ── item sheet ───────────────────────────────────────────────────────────────

function fieldInput(f, value) {
  const name = `f:${f.name}`;
  let input;
  if (f.type === "choice") {
    input = h("select", { name }, h("option", { value: "" }, "（なし）"),
      f.options.map((o) => h("option", { value: o, selected: o === value }, o)));
  } else if (f.type === "bool") {
    input = h("input", { type: "checkbox", name, checked: value === true });
  } else if (f.type === "number") {
    input = h("input", { type: "number", name, step: "any", value: value ?? "" });
  } else if (f.type === "date") {
    input = h("input", { type: "date", name, value: value ?? "" });
  } else if (f.type === "document") {
    // written in the editor; the sheet leaves it as it is
    return h("div", { class: "field" }, h("span", {}, f.name),
      state.sheetItem ? h("a", { href: `#doc/${state.sheetItem.id}`, onclick: () => $("sheet").close() }, "文書を開く") : "");
  } else if (f.type === "file") {
    // Files are uploaded via the upload button or agents; the sheet only keeps the value and links to it.
    return h("div", { class: "field" }, h("span", {}, f.name),
      h("input", { type: "hidden", name, value: value ?? "" }),
      value ? h("a", { href: `/files/${value}`, target: "_blank", rel: "noopener" }, "別のタブで開く") : "なし");
  } else if (f.type === "url") {
    input = h("input", { type: "url", name, value: value ?? "", placeholder: "https://..." });
    const openBtn = h("button", {
      class: "btn small", type: "button",
      onclick: () => {
        const u = input.value.trim();
        if (u) window.open(u, "_blank", "noopener,noreferrer");
      },
    }, "開く ↗");
    return h("label", { class: "field" }, h("span", {}, f.name),
      h("div", { class: "url-field-row" }, input, openBtn));
  } else if (f.type === "text" && f.name === "ローカルパス") {
    input = h("input", { name, value: value ?? "", placeholder: "~/Documents/..." });
    const copyBtn = h("button", {
      class: "btn small", type: "button",
      onclick: () => { if (input.value.trim()) copyText(input.value.trim()); },
    }, "コピー");
    return h("label", { class: "field" }, h("span", {}, f.name),
      h("div", { class: "path-field-row" }, input, copyBtn));
  } else {
    input = h("input", { name, value: value ?? "" });
  }
  return h("label", { class: "field" }, h("span", {}, f.name), input);
}

function renderSheetFields(kind, values) {
  $("sheet-fields").replaceChildren(...(kind ? kind.fields.map((f) => fieldInput(f, values[f.name])) : []));
}

function openSheet(item) {
  state.sheetItem = item;
  const form = $("sheet-form");
  const kind = kindById(item.kind_id);
  $("sheet-heading").textContent = kind ? kind.name : "詳細";
  form.title.value = item.title;
  form.body.value = item.body || "";
  form.due.value = item.due ? item.due.slice(0, 16) : "";
  $("sheet-kind").replaceChildren(...activeKinds().map((k) =>
    h("option", { value: k.id, selected: k.id === item.kind_id }, k.name)));
  renderSheetFields(kind, item.fields || {});
  $("sheet-toggle").hidden = false;
  $("sheet-trash").hidden = false;
  $("sheet-toggle").textContent = item.status === "done" ? "未完了に戻す" : "完了にする";
  $("sheet").returnValue = "";
  $("sheet").showModal();
}

function openNewSheet(kind) {
  state.sheetItem = null;
  const form = $("sheet-form");
  $("sheet-heading").textContent = `${kind.name}を追加`;
  form.title.value = "";
  form.body.value = "";
  form.due.value = "";
  $("sheet-kind").replaceChildren(...activeKinds().map((k) =>
    h("option", { value: k.id, selected: k.id === kind.id }, k.name)));
  const g = groupFieldOf(kind);
  const initial = g && state.group ? { [g.name]: state.group } : {};
  const uf = kind.fields.find((x) => x.type === "url");
  const sf = kind.fields.find((x) => x.type === "choice" && x.name === "保管先");
  if (uf && sf && sf.options?.includes("Google Drive")) initial[sf.name] = "Google Drive";
  renderSheetFields(kind, initial);
  $("sheet-toggle").hidden = true;
  $("sheet-trash").hidden = true;
  $("sheet").returnValue = "";
  $("sheet").showModal();
}

function readSheetFields(kind) {
  const form = $("sheet-form");
  const out = {};
  for (const f of kind.fields) {
    const el = form.elements[`f:${f.name}`];
    if (!el) continue;
    if (f.type === "bool") out[f.name] = el.checked;
    else if (f.type === "number") out[f.name] = el.value === "" ? null : Number(el.value);
    else out[f.name] = el.value === "" ? null : el.value;
  }
  return out;
}

async function closeSheet(action) {
  const item = state.sheetItem;
  const form = $("sheet-form");
  if (action === "cancel" || !action) return;
  if (!item) {
    if (action !== "save") return;
    const kind = kindById(form.kind.value);
    const body = {
      kind: kind.id,
      title: form.title.value.trim(),
      body: form.body.value,
      due: form.due.value ? form.due.value + ":00" : null,
      fields: readSheetFields(kind),
    };
    await api("/api/items", { method: "POST", body });
    toast("追加しました");
    return showTab();
  }
  if (action === "trash") {
    await api(`/api/items/${item.id}`, { method: "PATCH", body: { status: "trashed" } });
    toast("ゴミ箱へ移しました。確認画面から戻せます");
    return showTab();
  }
  const kind = kindById(form.kind.value);
  const body = {
    title: form.title.value.trim(),
    body: form.body.value,
    due: form.due.value ? form.due.value + ":00" : null,
    fields: readSheetFields(kind),
  };
  if (kind.id !== item.kind_id) body.kind = kind.id;
  if (action === "toggle") body.status = item.status === "done" ? "open" : "done";
  await api(`/api/items/${item.id}`, { method: "PATCH", body });
  toast("保存しました");
  showTab();
}

// ── reading ──────────────────────────────────────────────────────────────────

async function renderRead(itemId) {
  const item = await api(`/api/items/${encodeURIComponent(itemId)}`);
  const file = fileOf(item);
  const lp = localPathOf(item);
  const localSrc = !file && canReadLocally(item)
    ? `${LOCAL}/api/local/file?path=${encodeURIComponent(lp)}&item_id=${encodeURIComponent(item.id)}`
    : null;
  const url = urlOf(item);
  $("read-back").href = state.from || "#list";
  $("read-title").textContent = item.title;
  $("read-detail").onclick = () => openSheet(item);
  state.readItem = item;
  showPin(item);
  $("memo-text").value = item.body || "";
  $("memo-state").textContent = "";
  api(`/api/items/${item.id}/opened`, { method: "POST" }).catch(() => {});

  const driveLink = $("read-drive");
  driveLink.hidden = !url;
  if (url) driveLink.href = url;
  const showNative = !!(state.localCap?.open_native && lp);
  $("read-open-native").hidden = !showNative;
  $("read-reveal").hidden = !showNative;
  $("read-open-native").onclick = () => api(`${LOCAL}/api/local/open`, { method: "POST", body: { path: lp, reveal: false } });
  $("read-reveal").onclick = () => api(`${LOCAL}/api/local/open`, { method: "POST", body: { path: lp, reveal: true } });

  const frame = $("read-frame");
  const src = file ? `/files/${file}` : localSrc;
  if (!src) {
    frame.removeAttribute("src");
    $("read-open").hidden = true;
    $("read-download").hidden = true;
    return toast("この項目にはファイルがありません");
  }
  $("read-open").hidden = false;
  $("read-download").hidden = false;
  const targetName = (file || lp || "").toLowerCase();
  // Chrome refuses to show a PDF inside a sandboxed frame; media also plays best unsandboxed.
  if (/\.(pdf|png|jpe?g|gif|webp|mp3|m4a|mp4)$/.test(targetName)) frame.removeAttribute("sandbox");
  else frame.setAttribute("sandbox", "allow-scripts allow-popups allow-popups-to-escape-sandbox");
  $("read-open").href = src;
  $("read-download").href = file ? `/files/${file}?download=1` : `${LOCAL}/api/local/file?path=${encodeURIComponent(lp)}&download=1`;
  if (frame.getAttribute("src") !== src) frame.src = src;
}

function showPin(item) {
  $("read-pin").textContent = item.pinned ? "★ ピン" : "☆ ピン";
  $("read-pin").setAttribute("aria-pressed", String(!!item.pinned));
}

async function togglePin() {
  const item = state.readItem;
  if (!item) return;
  state.readItem = await api(`/api/items/${item.id}`, { method: "PATCH", body: { pinned: !item.pinned } });
  showPin(state.readItem);
  toast(state.readItem.pinned ? "ピン留めしました。ホームの資料の上に出ます" : "ピンを外しました");
}

function setMemoOpen(open) {
  $("memo-pane").hidden = !open;
  $("read-body").classList.toggle("memo-on", open);
  $("read-memo").setAttribute("aria-pressed", String(open));
  try { localStorage.setItem("zzz.memo", open ? "1" : ""); } catch {}
}

// The memo is the item's body, the same text as メモ in the detail sheet.
// It is saved a moment after typing stops, and when the pane loses focus.
let memoTimer;
async function saveMemo() {
  clearTimeout(memoTimer);
  const item = state.readItem;
  const text = $("memo-text").value;
  if (!item || text === (item.body || "")) return;
  $("memo-state").textContent = "保存中…";
  try {
    state.readItem = await api(`/api/items/${item.id}`, { method: "PATCH", body: { body: text } });
    $("memo-state").textContent = "保存しました";
  } catch {
    $("memo-state").textContent = "保存できませんでした";
  }
}

// A stored page's localStorage (answers in a workbook) arrives here from the
// frame (page_storage.js) and is saved for the item a moment after it stops
// changing, when leaving the reading screen, and when the app is hidden.
let pageState = null; // { item, data } not saved yet
let pageStateTimer;
async function savePageState(keepalive = false) {
  clearTimeout(pageStateTimer);
  const p = pageState;
  if (!p) return;
  pageState = null;
  try {
    const res = await fetch(`/api/items/${p.item}/page-state`, {
      method: "PUT", keepalive, headers: { "Content-Type": "application/json" }, body: JSON.stringify({ data: p.data }),
    });
    if (!res.ok) throw new Error(String(res.status));
  } catch {
    if (!keepalive) toast("資料に書いた内容を保存できませんでした");
  }
}
window.addEventListener("message", (e) => {
  const m = e.data?.zzzPageState;
  // only the frame on screen, and only for the item it shows
  if (!m || e.source !== $("read-frame").contentWindow || m.item !== state.readItem?.id) return;
  pageState = { item: m.item, data: m.data };
  clearTimeout(pageStateTimer);
  pageStateTimer = setTimeout(savePageState, 800);
});
document.addEventListener("visibilitychange", () => {
  if (document.visibilityState === "hidden") savePageState(true);
});

// ── document editor ──────────────────────────────────────────────────────────

// The text is Markdown, saved into the item's document field a moment after
// typing stops; the page on the right is made by the server from what was
// saved, the same page that is printed and exported as Word.
async function renderDoc(itemId) {
  const item = await api(`/api/items/${encodeURIComponent(itemId)}`);
  const f = docFieldOf(kindById(item.kind_id));
  if (!f) return toast("この項目は文書ではありません");
  state.docItem = item;
  state.docField = f.name;
  $("doc-back").href = state.from || "#list";
  $("doc-title").textContent = item.title;
  $("doc-detail").onclick = () => openSheet(item);
  const ta = $("doc-text");
  ta.value = item.fields?.[f.name] || "";
  $("doc-state").textContent = "";
  countDoc();
  api(`/api/items/${item.id}/opened`, { method: "POST" }).catch(() => {});
  showDocPage();
  if (matchMedia("(pointer:fine)").matches) ta.focus();
}

function showDocPage() {
  if (state.docItem) $("doc-frame").src = `/api/items/${state.docItem.id}/document?v=${Date.now()}`;
}

function countDoc() {
  // 字数 as reports count it: without spaces and line breaks
  $("doc-count").textContent = `${$("doc-text").value.replace(/\s/g, "").length}字`;
}

let docTimer;
async function saveDoc() {
  clearTimeout(docTimer);
  const item = state.docItem;
  const text = $("doc-text").value;
  if (!item || text === (item.fields?.[state.docField] || "")) return;
  $("doc-state").textContent = "保存中…";
  try {
    const saved = await api(`/api/items/${item.id}`, { method: "PATCH", body: { fields: { [state.docField]: text } } });
    if (state.docItem?.id === saved.id) {
      state.docItem = saved;
      showDocPage();
    }
    $("doc-state").textContent = "保存しました";
  } catch {
    $("doc-state").textContent = "保存できませんでした";
  }
}

function docChanged() {
  $("doc-state").textContent = "";
  countDoc();
  clearTimeout(docTimer);
  docTimer = setTimeout(saveDoc, 1200);
}

// Edits go through insertText so that ⌘Z still undoes them.
function replaceRange(ta, start, end, text, selStart, selEnd) {
  ta.focus();
  ta.setSelectionRange(start, end);
  if (!document.execCommand("insertText", false, text)) ta.setRangeText(text, start, end);
  ta.setSelectionRange(selStart ?? start + text.length, selEnd ?? selStart ?? start + text.length);
  docChanged();
}

// A mark at the start of each selected line (見出し, 箇条書き, 番号, 引用);
// pressing it again on lines that have it takes it off.
const LINE_MARK = /^(#{1,6} |[-*] |\d+\. |> )/;
function markLines(prefix) {
  const ta = $("doc-text");
  const v = ta.value;
  const start = v.lastIndexOf("\n", ta.selectionStart - 1) + 1;
  let end = v.indexOf("\n", ta.selectionEnd);
  if (end < 0) end = v.length;
  const lines = v.slice(start, end).split("\n");
  const off = lines.every((l) => l.startsWith(prefix) || (prefix === "1. " && /^\d+\. /.test(l)));
  let n = 0;
  const out = lines.map((l) => {
    const bare = l.replace(LINE_MARK, "");
    if (off) return bare;
    if (!bare.trim() && lines.length > 1) return l;
    return (prefix === "1. " ? `${++n}. ` : prefix) + bare;
  }).join("\n");
  replaceRange(ta, start, end, out, start, start + out.length);
}

function wrapSelection(mark) {
  const ta = $("doc-text");
  const [a, b] = [ta.selectionStart, ta.selectionEnd];
  const sel = ta.value.slice(a, b);
  replaceRange(ta, a, b, mark + sel + mark, a + mark.length, a + mark.length + sel.length);
}

function insertTable() {
  const ta = $("doc-text");
  const a = ta.selectionStart;
  const before = ta.value.slice(0, a);
  const lead = !before || before.endsWith("\n\n") ? "" : before.endsWith("\n") ? "\n" : "\n\n";
  const table = `${lead}| 項目 | 内容 |\n| --- | --- |\n|  |  |\n`;
  replaceRange(ta, a, ta.selectionEnd, table, a + lead.length + 2, a + lead.length + 4);
}

function followScroll() {
  const ta = $("doc-text");
  const r = ta.scrollTop / Math.max(1, ta.scrollHeight - ta.clientHeight);
  $("doc-frame").contentWindow?.postMessage({ zzzScroll: r }, "*");
}

// ── review ───────────────────────────────────────────────────────────────────

const STATE_WORDS = { open: "未完了", done: "完了", trashed: "ゴミ箱", new: "未処理", review: "判断待ち",
  active: "使用中", proposed: "確認待ち", rejected: "却下" };
const word = (s) => STATE_WORDS[s] || s;

function logSummary(entry) {
  const row = entry.after || entry.before || {};
  const what = { entries: "メモ", items: "項目", kinds: "種類" }[entry.table_name] || entry.table_name;
  let op = { create: "追加", update: "変更", delete: "削除", undo: "取り消し" }[entry.op] || entry.op;
  if (entry.op === "update" && entry.after?.proposed_fields && !entry.before?.proposed_fields) op = "変更の提案";
  let detail = row.title || row.body || row.name || "";
  if (entry.op === "update" && entry.before && entry.after) {
    if (entry.before.status !== entry.after.status) detail += `（${word(entry.before.status)} → ${word(entry.after.status)}）`;
    if (entry.before.state !== entry.after.state) detail += `（${word(entry.before.state)} → ${word(entry.after.state)}）`;
    if (entry.before.ack_at !== entry.after.ack_at) detail += entry.after.ack_at ? "（確認済み）" : "（確認解除）";
    if (entry.before.snooze_until !== entry.after.snooze_until) {
      detail += entry.after.snooze_until ? `（${entry.after.snooze_until}まで見送り）` : "（見送り解除）";
    }
  }
  return { label: `${what}を${op}`, detail };
}

async function renderReview() {
  const [proposed, reviewEntries, log] = await Promise.all([
    api("/api/kinds?status=proposed"),
    api("/api/entries?state=review"),
    api("/api/log?limit=30"),
  ]);

  const changes = state.kinds.filter((k) => k.proposed_fields).map(changeCard);
  $("proposed").replaceChildren(...changes, ...(proposed.kinds.length || changes.length ? proposed.kinds.map((k) =>
    h("div", { class: "card" },
      h("div", { class: "name" }, k.name),
      h("div", { class: "sub", style: "font-size:.8rem;color:var(--muted)" }, `提案：${k.created_by}`),
      h("div", { class: "fields" }, k.fields.length
        ? k.fields.map((f) => h("span", { class: "tag plain" }, `${f.name}（${f.type}${f.options ? "：" + f.options.join("/") : ""}）`))
        : h("span", { class: "tag plain" }, "項目なし")),
      h("div", { class: "actions" },
        h("button", { class: "btn small primary", type: "button", onclick: () => decideKind(k, "active") }, "承認する"),
        h("button", { class: "btn small", type: "button", onclick: () => decideKind(k, "rejected") }, "却下する"),
      ))) : [h("div", { class: "empty" }, "ありません")]));
  const nProposed = proposed.kinds.length + changes.length;
  $("proposed-count").textContent = nProposed ? `${nProposed}件` : "";

  // shown only while the agent has left lines for the user to decide
  $("review-entries-panel").hidden = !reviewEntries.entries.length;
  fill($("review-entries"), reviewEntries.entries.map(entryRow), "ありません");
  $("review-count").textContent = reviewEntries.entries.length ? `${reviewEntries.entries.length}件` : "";

  fill($("log"), log.log.map((l) => {
    const s = logSummary(l);
    return h("li", { class: "row" },
      h("div", { class: "main" },
        h("span", { class: "title" }, s.detail || s.label),
        h("div", { class: "sub" },
          h("span", { class: l.actor === "human" ? "tag plain" : "tag" }, l.actor === "human" ? "自分" : l.actor),
          s.label, l.at.slice(5, 16).replace("T", " "),
          l.undone ? h("span", { class: "tag plain" }, "取り消し済み") : null),
      ),
      !l.undone && l.op !== "undo"
        ? h("button", { class: "btn small", type: "button", onclick: () => undo(l) }, "取り消す")
        : null,
    );
  }), "まだ変更はありません");

  const watcherPanel = $("local-watcher-panel");
  if (watcherPanel) {
    if (state.localCap?.local_files) {
      watcherPanel.hidden = false;
      try {
        const w = await api(`${LOCAL}/api/local/watcher`);
        const n = (w.folders || []).length;
        $("watcher-count").textContent = `${n}フォルダ（${w.backend}）`;
        fill($("watcher-events"), (w.recent_events || []).map((ev) => h("li", { class: "row" },
          h("div", { class: "main" },
            h("span", { class: "title" }, ev.title || ev.path || ev.status),
            h("div", { class: "sub" },
              h("span", { class: ev.status === "error" ? "tag warn" : "tag plain" }, ev.status),
              ev.category ? h("span", { class: "tag" }, ev.category) : null,
              ev.storage ? h("span", { class: "tag plain" }, ev.storage) : null,
              ev.at ? ev.at.slice(5, 16).replace("T", " ") : null,
              ev.error || null),
          ),
        )), "最近の自動処理はありません");
      } catch {
        watcherPanel.hidden = true;
      }
    } else {
      watcherPanel.hidden = true;
    }
  }
  refreshBadge();
}

const fieldWord = (f) => `${f.name}（${f.type}${f.options ? "：" + f.options.join("/") : ""}）`;

// A proposed change to an existing kind: what is added, removed or changed.
function changeCard(k) {
  const old = Object.fromEntries(k.fields.map((f) => [f.name, f]));
  const neu = Object.fromEntries(k.proposed_fields.map((f) => [f.name, f]));
  const lines = [];
  for (const f of k.proposed_fields) {
    const o = old[f.name];
    if (!o) lines.push(`追加：${fieldWord(f)}`);
    else if (JSON.stringify(o) !== JSON.stringify(f)) {
      const added = (f.options || []).filter((x) => !(o.options || []).includes(x));
      const removed = (o.options || []).filter((x) => !(f.options || []).includes(x));
      const { icons: oi, options: oo, ...oRest } = o;
      const { icons: fi, options: fo, ...fRest } = f;
      if (JSON.stringify(oRest) === JSON.stringify(fRest)) {
        if (added.length) lines.push(`${f.name}の選択肢に追加：${added.join("、")}`);
        if (removed.length) lines.push(`${f.name}の選択肢から削除：${removed.join("、")}`);
        const kept = (fo || []).filter((x) => (oo || []).includes(x));
        if (JSON.stringify(kept) !== JSON.stringify((oo || []).filter((x) => kept.includes(x))))
          lines.push(`${f.name}の並び順：${fo.join(" → ")}`);
        if (JSON.stringify(oi || {}) !== JSON.stringify(fi || {}))
          lines.push(`${f.name}のアイコン：${Object.entries(fi || {}).map(([k, v]) => `${v} ${k}`).join("、") || "なし"}`);
      } else lines.push(`変更：${fieldWord(o)} → ${fieldWord(f)}`);
    }
  }
  for (const f of k.fields) if (!neu[f.name]) lines.push(`削除：${fieldWord(f)}`);
  return h("div", { class: "card" },
    h("div", { class: "name" }, `「${k.name}」の項目を変える`),
    h("div", { class: "fields" }, (lines.length ? lines : ["項目の並び順だけの変更"]).map((t) => h("span", { class: "tag plain" }, t))),
    h("div", { class: "actions" },
      h("button", { class: "btn small primary", type: "button", onclick: () => decideChange(k, true) }, "承認する"),
      h("button", { class: "btn small", type: "button", onclick: () => decideChange(k, false) }, "却下する"),
    ));
}

async function decideChange(k, ok) {
  await api(`/api/kinds/${k.id}/decision`, { method: "POST", body: { approve: ok } });
  await loadKinds();
  toast(ok ? `「${k.name}」の項目を変えました` : "却下しました");
  renderReview();
}

async function decideKind(k, status) {
  await api(`/api/kinds/${k.id}/decision`, { method: "POST", body: { approve: status === "active" } });
  await loadKinds();
  toast(status === "active" ? `「${k.name}」を追加しました` : "却下しました");
  renderReview();
}

async function undo(l) {
  await api(`/api/log/${l.id}/undo`, { method: "POST" });
  await loadKinds();
  toast("取り消しました");
  renderReview();
}

// Fetches kinds and the current screen again, e.g. after an agent sorted lines
// or uploaded a file while the app stayed open. On the reading screen the
// frame is reloaded too, so a replaced or edited document shows up.
async function reload() {
  const btn = $("reload");
  btn.classList.add("spin");
  try {
    if (state.localCap?.local_files) {
      await api(`${LOCAL}/api/local/scan`, { method: "POST", body: { all_folders: false, dry_run: false } }).catch(() => {});
    }
    await loadKinds();
    if (currentTab() === "read") $("read-frame").removeAttribute("src");
    await showTab();
    await refreshBadge();
    toast("最新の状態にしました");
  } finally {
    btn.classList.remove("spin");
  }
}

// The title row in 一覧 hides while scrolling down and returns when
// scrolling up; above their own place on the page they always show.
let lastScroll = 0;
function placeKindNav() {
  const nav = $("kind-nav");
  const topH = document.querySelector("header.top").offsetHeight;
  document.documentElement.style.setProperty("--top-h", `${topH}px`);
  const y = scrollY;
  const natural = $("kind-nav-at").getBoundingClientRect().top;
  const stuck = currentTab() === "list" && natural < topH;
  nav.classList.toggle("stuck", stuck);
  // hide only once the row's own place is scrolled out of view; earlier it
  // would leave a blank band at the top
  if (!stuck || natural + nav.offsetHeight > topH) nav.classList.remove("away");
  else if (Math.abs(y - lastScroll) > 6) {
    nav.classList.toggle("away", y > lastScroll);
  }
  if (Math.abs(y - lastScroll) > 6 || !stuck) lastScroll = y;
}
window.addEventListener("scroll", placeKindNav, { passive: true });
window.addEventListener("resize", placeKindNav);

// ── wiring ───────────────────────────────────────────────────────────────────

$("doc-text").addEventListener("input", docChanged);
$("doc-text").addEventListener("blur", saveDoc);
$("doc-text").addEventListener("scroll", followScroll, { passive: true });
$("doc-frame").addEventListener("load", followScroll);
$("doc-text").addEventListener("keydown", (e) => {
  if ((e.metaKey || e.ctrlKey) && e.key === "b") { e.preventDefault(); wrapSelection("**"); }
  if ((e.metaKey || e.ctrlKey) && e.key === "s") { e.preventDefault(); saveDoc(); }
});
$("doc-tools").addEventListener("mousedown", (e) => e.target.closest("button") && e.preventDefault()); // keep the selection
$("doc-tools").addEventListener("click", (e) => {
  const b = e.target.closest("button");
  if (!b) return;
  if (b.dataset.line) markLines(b.dataset.line);
  if (b.dataset.wrap) wrapSelection(b.dataset.wrap);
  if (b.dataset.insert === "table") insertTable();
});
$("doc-mode").addEventListener("click", () => {
  const on = $("doc-body").classList.toggle("preview");
  $("doc-mode").textContent = on ? "書く" : "見る";
});
$("doc-docx").addEventListener("click", async () => {
  await saveDoc();
  if (state.docItem) location.href = `/api/items/${state.docItem.id}/document.docx`;
});
$("doc-print").addEventListener("click", async () => {
  // opened before saving: a window opened after a wait is blocked as a pop-up
  const w = window.open("", "_blank");
  await saveDoc();
  if (w && state.docItem) w.location.href = `/api/items/${state.docItem.id}/document?print=1`;
});
$("kind-add-link").addEventListener("click", () => {
  const k = kindById(state.kind);
  if (k) openNewSheet(k);
});
$("tasks-all").addEventListener("click", (e) => e.stopPropagation());
$("kind-upload").addEventListener("click", () => $("upload-input").click());
$("upload-input").addEventListener("change", (e) => {
  uploadFiles([...e.target.files]);
  e.target.value = "";
});
// Files dragged onto a kind with a file field (PC)
const canDrop = (e) => currentTab() === "list" && !$("kind-upload").hidden && e.dataTransfer?.types.includes("Files");
document.addEventListener("dragover", (e) => {
  if (!canDrop(e)) return;
  e.preventDefault();
  $("kind-view").classList.add("dropping");
});
document.addEventListener("dragleave", (e) => { if (!e.relatedTarget) $("kind-view").classList.remove("dropping"); });
document.addEventListener("drop", (e) => {
  $("kind-view").classList.remove("dropping");
  if (!canDrop(e)) return;
  e.preventDefault();
  uploadFiles([...e.dataTransfer.files]);
});

$("watcher-scan").addEventListener("click", async () => {
  toast("対象フォルダを確認しています…");
  const r = await api(`${LOCAL}/api/local/scan`, { method: "POST", body: { all_folders: false, dry_run: false } });
  toast(`追加 ${r.added.length}件・更新 ${r.updated.length}件`);
  renderReview();
});
$("reload").addEventListener("click", reload);
$("read-reload").addEventListener("click", reload);
$("read-pin").addEventListener("click", togglePin);
$("read-memo").addEventListener("click", () => setMemoOpen($("memo-pane").hidden));
$("memo-text").addEventListener("input", () => {
  $("memo-state").textContent = "";
  clearTimeout(memoTimer);
  memoTimer = setTimeout(saveMemo, 1500);
});
$("memo-text").addEventListener("blur", saveMemo);
try { setMemoOpen(localStorage.getItem("zzz.memo") === "1"); } catch {}

const ta = $("capture-text");
ta.addEventListener("input", () => autoGrow(ta));
ta.addEventListener("keydown", (e) => {
  // isComposing: Enter that confirms Japanese input must not submit
  if (e.key === "Enter" && !e.shiftKey && !e.isComposing && e.keyCode !== 229) {
    e.preventDefault();
    submitCapture();
  }
});
$("capture").addEventListener("submit", submitCapture);
$("agent-run-start").addEventListener("click", startAgentRun);
$("day-prev").addEventListener("click", () => { state.day = shiftDay(state.day, -1); renderToday(); });
$("day-next").addEventListener("click", () => { state.day = shiftDay(state.day, 1); renderToday(); });
$("day-today").addEventListener("click", (e) => { e.preventDefault(); state.day = localDay(new Date()); renderToday(); });
$("add-item").addEventListener("submit", addItem);
$("show-done").addEventListener("change", renderList);
$("sheet-kind").addEventListener("change", (e) => renderSheetFields(kindById(e.target.value), {}));
$("sheet").addEventListener("close", () => closeSheet($("sheet").returnValue));
$("reader-close").addEventListener("click", () => $("reader").close());
window.addEventListener("hashchange", showTab);
document.addEventListener("keydown", (e) => {
  // Arrow keys pressed outside the frame still turn slides
  if (currentTab() !== "read" || $("sheet").open || e.metaKey || e.altKey || e.ctrlKey) return;
  const msg = { ArrowLeft: "slide-previous", PageUp: "slide-previous", ArrowRight: "slide-next", PageDown: "slide-next" }[e.key];
  if (msg) $("read-frame").contentWindow?.postMessage(msg, "*");
});

// ── background (Mac only) ──────────────────────────────────────────────────────
// Photos and videos from a folder on this Mac, served by local_app.py, crossfade
// behind the screens other than reading and writing.
const amb = { order: [], i: -1, slot: 0, timer: null, barTimer: null, idleTimer: null };
const ambOnly = () => document.documentElement.classList.contains("amb-only");

async function startAmbient() {
  const data = await api(`${LOCAL}/api/local/ambient`).catch(() => null);
  const items = (data?.items || []).filter((it) => it.type === "photo" || it.type === "video");
  if (!items.length) return;
  amb.order = items.map((it) => [Math.random(), it]).sort((a, b) => a[0] - b[0]).map((x) => x[1]);
  document.documentElement.classList.add("amb");
  $("amb-only").hidden = false;
  ambientStep(1);
}

function ambientStep(delta) {
  clearTimeout(amb.timer);
  amb.i = (amb.i + delta + amb.order.length) % amb.order.length;
  const item = amb.order[amb.i];
  const slots = document.querySelectorAll("#ambient .amb-slot");
  const next = slots[1 - amb.slot];
  const prev = slots[amb.slot];
  next.replaceChildren();
  const url = `${LOCAL}/api/local/ambient/${item.src.split("/").map(encodeURIComponent).join("/")}`;
  const show = (ms) => {
    next.classList.add("on");
    prev.classList.remove("on");
    amb.slot = 1 - amb.slot;
    setTimeout(() => { if (!prev.classList.contains("on")) prev.replaceChildren(); }, 1800);
    $("amb-title").textContent = item.label || "";
    amb.timer = setTimeout(() => ambientStep(1), ms);
  };
  const skip = () => { amb.timer = setTimeout(() => ambientStep(1), 500); };
  if (item.type === "video") {
    const v = h("video", { muted: true, playsinline: true, loop: true, preload: "auto" });
    v.muted = true;
    v.addEventListener("loadeddata", () => {
      show(Math.min(Math.max(v.duration || 0, 15), 40) * 1000);
      ambientPlay();
      setTimeout(ambientPlay, 1800); // some browsers refuse while it is still transparent
    }, { once: true });
    v.addEventListener("error", skip, { once: true });
    v.src = url;
    next.append(v);
  } else {
    const img = h("img", { alt: "", decoding: "async" });
    img.addEventListener("load", () => show(40000), { once: true });
    img.addEventListener("error", skip, { once: true });
    img.src = url;
    next.append(img);
  }
}

// The video plays only while it can be seen (not behind reading or writing).
function ambientPlay() {
  const v = document.querySelector("#ambient .amb-slot.on video");
  if (!v) return;
  if (document.body.classList.contains("reading") || document.hidden) v.pause();
  else v.play().catch(() => {});
}

function setAmbientOnly(on) {
  document.documentElement.classList.toggle("amb-only", on);
  $("amb-bar").classList.remove("shown");
  document.body.classList.remove("idle");
}

$("amb-only").addEventListener("click", () => setAmbientOnly(true));
$("amb-back").addEventListener("click", () => setAmbientOnly(false));
$("amb-prev").addEventListener("click", () => ambientStep(-1));
$("amb-next").addEventListener("click", () => ambientStep(1));
document.addEventListener("visibilitychange", ambientPlay);
document.addEventListener("keydown", (e) => {
  if (!ambOnly()) return;
  if (e.key === "Escape") setAmbientOnly(false);
  else if (e.key === "ArrowRight") ambientStep(1);
  else if (e.key === "ArrowLeft") ambientStep(-1);
});
// In 背景だけ the bar appears only with the cursor near the bottom edge; a click
// elsewhere returns to the screen.
document.addEventListener("mousemove", (e) => {
  if (!ambOnly()) return;
  document.body.classList.remove("idle");
  clearTimeout(amb.idleTimer);
  amb.idleTimer = setTimeout(() => document.body.classList.add("idle"), 2500);
  const bar = $("amb-bar");
  if (e.clientY > innerHeight * 0.8 || bar.contains(e.target)) {
    clearTimeout(amb.barTimer);
    bar.classList.add("shown");
  } else if (bar.classList.contains("shown")) {
    clearTimeout(amb.barTimer);
    amb.barTimer = setTimeout(() => bar.classList.remove("shown"), 900);
  }
});
document.addEventListener("click", (e) => {
  if (ambOnly() && !$("amb-bar").contains(e.target) && e.target.id !== "amb-only") setAmbientOnly(false);
});

(async () => {
  let answered = false;
  const probe = (mayHaveHelper
    ? fetch(`${LOCAL}/api/local/capabilities`).then((r) => (r.ok ? r.json() : null)).catch(() => null)
    : Promise.resolve(null)
  ).then((cap) => {
    answered = true;
    if (cap?.ambient) startAmbient();
    return (state.localCap = cap);
  });
  // Wait only briefly: Chrome may first ask to allow local network access, and
  // the screen should not wait for that answer. The local parts appear after it.
  await Promise.all([loadKinds(), Promise.race([probe, new Promise((r) => setTimeout(r, 1500))])]);
  await showTab();
  refreshBadge();
  if (currentTab() === "today" && matchMedia("(pointer:fine)").matches) ta.focus();
  if (!answered && (await probe)) await showTab();
})();
