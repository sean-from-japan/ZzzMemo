# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## このリポジトリについて

ZzzMemo は、人が1行ずつ書き、AIエージェントが後から仕分ける個人用メモ帳。FastAPI + SQLite + 素のJavaScript。本番は Fly.io（https://zzzmemo.fly.dev、region nrt、TZ=Asia/Tokyo）。アプリの中にLLMは置かない。仕分けはエージェント側で行う。

## ファイル構成

| パス | 役割 |
|---|---|
| `qcatch.py` | サーバー起動（Dockerfile の CMD） |
| `core/db.py` | 保存処理。`entries`（書いた行）・`kinds`（種類と項目の定義）・`items`（仕分け後）・`change_log`（全変更、取り消し用）・`opened`（資料を最後に開いた日時。変更ではないので記録しない）・`page_state`（資料のページが `localStorage` に書いた内容。入力のたびに保存するので記録しない）。HTML・PDFのファイルはDBに入れず `data/files/` に置く |
| `core/google_login.py` | Googleでのログイン。メールアドレスの確認だけで、トークンは保存しない |
| `web/server.py` | ログイン（パスワードとGoogle）、認証ミドルウェア、ページ、Service Worker |
| `web/deps.py` | 認証の設定とセッショントークン |
| `web/routers/api.py` | REST API と、本人／エージェントで許す操作の区別 |
| `web/static/` | `index.html`（CSS込み）、`app.js`、`manifest.json`、`sw.js`（キャッシュしない）、`slide_paging.js`（資料のHTMLに埋め込むスライド送り）、`page_storage.js`（資料のHTMLの先頭に埋め込む `localStorage` の代わり） |
| `core/documents.py` | Word・Markdown・テキストのファイルを読むページにする。アプリで書いた文書（Markdown）をページとWordのファイルにする |
| `core/classifier.py` | ルールファイル（`~/.config/zzzmemo/rules.json`）に基づく承認なし自動分類・保管先判定（ZzzMemo / Google Drive / ローカル）と `watchdog` フォルダ監視、許可ルート検証 |
| `local_app.py` | Mac 用ローカルプロキシサーバー（`127.0.0.1:5002`）。上流（本番または `dev.py`）へ API を中継しつつ、許可ルート内のローカルファイルを直接読む画面へ配信し、自動監視を動かす。ホームの「Claudeに頼む」で `core/agent_runner.py` を呼ぶ。本番の画面もMacでは `127.0.0.1:5002` の `/api/local/*` を呼び、手元の機能を同じ画面に出す（CORSに答えるのは上流と `dev.py` の起点だけ。`ZZZMEMO_HOSTED_ORIGINS` で変えられる。スマホなどタッチの端末では呼ばない） |
| `core/agent_runner.py` | このMacで `claude -p "/zzz auto"` を起動する（`ZZZMEMO_AGENT_CWD` のフォルダで、既定はホーム。Edit・Write なし、30分で打ち切り、同時に1回）。`POST /api/local/agent-run` は専用ヘッダー `X-ZzzMemo-Local: 1` が無い要求と、手元・本番以外の起点からの要求を断る（ほかのサイトのページから起動させないため）。記録は `~/.local/state/zzzmemo/agent-run.json`（利用上限で止まると `reason: usage_limit` と戻る時刻 `resets`）。`claude` のログインはデスクトップアプリのアカウント切り替えに追従しないため、上限で断られたら `~/.zzzmemo_env` の `ZZZMEMO_AGENT_FALLBACK_TOKEN`（もう一方のアカウントで `claude setup-token` を実行して得た鍵）を `CLAUDE_CODE_OAUTH_TOKEN` に入れて1回だけやり直す（記録は `account: fallback`）。CLIは `python -m core.agent_runner`。大きな作業は、ツール `start_work_session` がタスクのフォルダで `claude --bg`（名前は「ZzzMemo: 〈タスク〉」、auto モード）を1件ずつ起動し、同じフォルダで作業中のものがあれば断る。デスクトップアプリの一覧には出ないので、ホームの「Claudeに頼む」の下に `GET /api/local/work-sessions`（`claude agents --json --all`）で出す。Fly.ioのサーバーからは起動できない（本番の画面からは、Macの `local_app.py` を通して起動する） |
| `core/gemini_sorter.py` | Claudeが利用上限のとき、`core/agent_runner.py` から呼ばれて新しい行の仕分けだけをGeminiで行う（Macだけ。鍵は `GEMINI_API_KEY` か `~/.secrets.env`）。`PRIVATE_WORDS` の語を含む行は送らない |
| `mcp_server.py` | エージェント用のツール群（`get_today`, `ack_item`, `snooze_item`, `add_file`, `add_external_file`, `sync_folder`, `classify_file`, `scan_watched_folders` 等。`sync_folder` の記録は `~/.local/state/zzzmemo/sync.json`）。引数なしでMCPサーバー、`call <tool> '<json>'` でCLI |
| `migrate_v1.py` | 第1版の表から一度だけ移す（本番では2026-11-19に実行済み） |
| `tests/` | `python -m pytest tests` |

## コマンド

```bash
python dev.py pull               # 本番のDBとファイルの写しを ~/.cache/zzzmemo-dev に取る
python dev.py                    # 写しで http://localhost:5001 を起動（loopback ではログイン不要）
python local_app.py              # Mac ローカルプロキシ（http://127.0.0.1:5002 -> 本番、ローカル閲覧＋自動分類監視）
python -m pytest tests
fly deploy --app zzzmemo
fly logs --app zzzmemo
fly secrets list --app zzzmemo   # 名前だけ出る
```

作者のMacでは `local_app.py` をログイン時に LaunchAgent（`~/Library/LaunchAgents/io.github.sean-from-japan.zzzmemo-local.plist`、ログは `~/Library/Logs/zzzmemo-local.log`）で起動し、画面は本番（`zzzmemo.fly.dev`）を開けば、Macでは手元の機能も同じ画面に出る（初回にChromeがローカルネットワークへのアクセスの許可を聞く）。コードを変えたら `launchctl kickstart -k gui/$(id -u)/io.github.sean-from-japan.zzzmemo-local` で読み直す。手で `python local_app.py` を起動すると5002番が重なる。

## 進め方

- **画面の変更は、本番の写しで動く手元のサーバー（`python dev.py`）で確かめてから出す。** 本番に出してから本人に確かめてもらう、を繰り返さない。手元でPC幅とスマホ幅、明るい配色と暗い配色を見て、本人にも `http://localhost:5001` で見てもらい、直し終えてからまとめて1回デプロイする
- 写しへの変更は手元に残るだけで本番には届かない。本番のデータを変えるのは、エージェントのツール（`mcp_server.py`）か本人の操作だけ

## 設計上の決まり

- **本人とエージェントの区別はサーバーで行う。** `X-Api-Key` か `X-Actor` が付いた要求はエージェント。エージェントは種類を「確認待ち」でしか追加できず、種類の変更・削除、本人が書いた行の書き換え・削除はできない（403）。`X-Actor: human` を名乗っても本人扱いにしない
- **書き込みは必ず `core/db.py` の `_write` を通す。** 変更前と変更後が `change_log` に残り、取り消せる。取り消しは、その後に同じ行が変わっていれば断る。例外は `opened`（開いた日時）と `page_state`（ページの入力内容）だけ
- **列を足すときは `_ADDED_COLS` に書く。** `init()` が既存のDBに列を足し、取り消しは古い記録に無い列を既定値で補う。書かないと、それまでの変更が取り消せなくなる
- **エージェントは種類を変えられないが、変更を提案できる**（`POST /api/kinds/{id}/proposal`、`kinds.proposed_fields`）。承認すると `fields` に入る
- **提案の承認と却下は画面とCLIで同じAPI**（`POST /api/kinds/{id}/decision`、ツールは `list_proposals`・`decide_proposal`）。エージェントは本人に頼まれたときだけ承認する。記録には決めた者（`human` かエージェントの名前）が残る。画面でしかできない操作を新しく作らない（2026-11-21の本人の指示）
- **ファイルはHTML・PDF・画像（PNG・JPEG・GIF・WebP）・Word（.docx）・Markdown・テキストで25MBまで（推奨・自動同期上限は5MB）。** 5MB超のファイルやアーカイブは Google Drive / ローカルに分離し、`url` 型の `外部URL` や `ローカルパス` としてメタデータ登録する（`add_external_file` は macOS DriveFS の拡張属性 `com.google.drivefs.item-id#S` から Drive URL を自動取得する）。
- **ホーム画面（`#today`）と更新確認・再浮上。** ホームの主役は「1行入力欄」「エージェント更新サマリー＋資料」「リマインド（期日近い＋14日以上動きがない項目）」。「今日のメモ」「未完了のタスク」は下部の折りたたみへ移す。「確認済み（`POST /api/items/{id}/ack`・`ack_item`）」と「7日見送り（`POST /api/items/{id}/snooze`・`snooze_item`）」は `updated_at` を変えず `_write` 経由で `change_log` に記録する。
- **アプリで書く文書は、種類の `document` 型の項目に入れる**（Markdown、1MBまで）。行を押すと `#doc/<項目のid>` の書く画面が開き、保存した内容から作ったページを横に出す。PDFはブラウザの印刷で作り、Wordは `GET /api/items/{id}/document.docx`（ツールは `export_document`）。生のHTMLは文字として出すので、文書にスクリプトは入らない
- **ファイルの項目の日付は `items.file_at`。** `add_file` が上げる前のファイルの更新日時を入れ、画面は「8月29日更新」と出す。項目の作成日（上げた日）とは別
- **背景（Macだけ）。** `local_app.py` は `ZZZMEMO_AMBIENT_DIR`（既定は `~/Documents/ambient`）の `manifest.json` を `GET /api/local/ambient` で、その `media/` の中のファイルだけを `GET /api/local/ambient/{path}` で渡す。画面は手元のサーバーが `ambient: true` と答えたときだけ、写真と動画をホーム・一覧・確認の後ろに流し、読む画面と書く画面では隠して動画を止める。ヘッダーの「背景だけ」で画面を隠し、下端にカーソルを持っていくと前後と「戻る」の帯が出る（Escかクリックで戻る）。見た目だけの切り替えでデータを変えないので、APIやツールは無い
- **種類はデータ。** 画面とAPIの検査は `kinds.fields` の定義から作る。種類ごとのコードを足さない
- **一覧は2つの画面。** `#list` は種類を大きなカードで選ぶ画面で、`kinds.main` が1のもの（よく使う種類）を大きく、残りを「ほかの種類」に小さく出す。`#list/<種類のid>` がその種類の画面で、ファイルの項目を持つ種類では分類を大きなカードで選ぶ画面、それ以外は一覧になる。`#list/<種類のid>/<分類>` がその分類の一覧（`*` はすべて、`_none` は分類なし）。深い画面へは右から、戻るときは左から滑らせる。本人だけが一覧のタイトル横の☆で「よく使う」を切り替えられる。`main` の列を足したときに1回だけ、タスクとファイルの項目を持つ種類を1にした
- **一覧は「分類」（無ければ最初の選択肢の項目）でカードに分ける。** カードの順は選択肢の順、色も選択肢の位置で決まる。選択肢のアイコンは項目の定義の `icons`（選択肢→絵文字）に持たせる。並び替えもアイコンも、エージェントは `propose_kind_change` で提案し、本人が確認画面で承認する
- **認証なしで外部に公開しない。** `deps.assert_auth_configured()` が、loopback 以外の HOST でログイン設定が無いと起動を止める
- **資料のHTMLは `/files/{id}` で、CSPの `sandbox`（`allow-same-origin` なし）を付けて返す。** 中のスクリプトがクッキーやAPIに触れないようにするため。PDFはChromeが隔離された枠で表示しないので付けない。保存したファイルは書き換えず、直すときは新しいidにする。隔離した枠では `localStorage` が使えないので、返すときに `page_storage.js` を先頭に入れ、前回の内容を渡す。ページの変更は `postMessage` で読む画面に届き、`PUT /api/items/{id}/page-state`（本人だけ）で保存する
- **ページと `app.js` は `Cache-Control: no-cache`。** `sw.js` は古いキャッシュを消すだけで、何もキャッシュしない
- `data/` のファイルは消さない・上書きしない（本番データ、退避したDB）。テストは一時ファイルのDBで行い、リポジトリの中でサーバーを起動して `data/` を変えない
- 公開リポジトリなので、テストや例文に作者の実際のメモ・予定・個人の情報を入れない
- Fly.io では `fly secrets` が `fly.toml` の `[env]` を上書きする（同名キー）
- コミット・プッシュは明示的に求められたときだけ。`--no-verify` は使わない
