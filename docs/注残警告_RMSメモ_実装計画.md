# Implementation Plan: 注残警告の消し込みのメモを RMS のひとことメモにも書く

仕様: `docs/注残警告_RMSメモ_仕様.md`（2026-12-15 承認）。タスクボード No.51。

状態: 承認済み（2026-12-15 丸岡さん）。

進捗（2026-12-15）: Task 1〜7 済み。2026-12-16 に開発 PC で、試し用の SQLite を使って画面を操作して確かめた（メモ付きの楽天だけが「送る待ち」・同じ受注の 2 行は 1 件・メモなしと Yahoo・Amazon は対象外・送る前に戻すと取り消し・送った後に戻すと「RMS には書いたまま」・送った／エラー／送らないの表示）。見つけたメモの列の潰れ・履歴の行の幅・左下の古い説明文を直した。残りは Task 8（サーバー）。
- Python 1,078 件・.NET 36 件のテストが成功（Python の 1 件は手元に 12/9 の在庫ファイルが無いため飛ばし）。
- 本番の RMS で `--only memo --dry-run` を試しの SQLite で確かめた: パンドラの注文に「テスト Ⅱ」を足す予定が「…　テスト 2」になり、パンドラ＋の無い注文は「RMS に注文がありません」で送らない。SQLite は書かない。
- 作った exe で送る待ちの無い回は約 1.6 秒で終わる（RMS・基幹・Chatwork につながない）。
- 気づいた点: updateOrderMemo の資料に、渡さない項目（サブステータス・お届け日・お届け時間帯）を変えないかの記載が無い。No.50 の ② でも同じ送り方で、まだ困った例は無いが、Task 8 の 1 件目で RMS の画面で確かめる（導入手順書の手順 8 の 3）。
- 導入手順書の配置先を、サーバーの実際の `D:\Tools\Pandora_StockUpdateTool` に直した（`D:\Tools\EC_Inventory` と書いていた）。

## Overview

注残警告一覧（No.46）の消し込みでメモを書いたとき、楽天の受注なら SQLite の新しい表 `rms_memo` に「送る待ち」を残す（API）。No.50 の `rakuten_order_update.exe` に `--only memo` を足し、5 分ごとのタスクでその待ちを RMS のひとことメモの後ろに書き足す。画面には RMS の状態の列を出す。

## Architecture Decisions

- **表の定義は `schema.sql` が正**（No.46 と同じ）。`order_warnings_store.py` の SCHEMA にも同じ文を持ち、テストでずれないことを確かめる。既存の DB には `CREATE TABLE IF NOT EXISTS` で足すので、移行の手順は要らない。
- **楽天の受注の見分け**: 注文番号が `210619-`・`431717-`・`242335-` で始まり、`店舗番号-8 桁-数字` の形のもの。API（C#）と exe（Python）の両方に要るので、C# 側は定数で持ち、店舗番号を `tools/rakuten_stores.py` と突き合わせるテストを Python 側に置く（ずれたら落ちる）。
- **SQLite を読み書きする Python は新しいモジュール `tools/rms_memo_queue.py`** に置く（注残取込の `order_warnings_store.py` は取込専用のまま）。メモの組み立て（後ろに足す・Ⅰ→1・1,000 文字・同じメモが入っていれば足さない）は純粋な関数として `tools/rakuten_rules.py` に置く。
- **ロック**: 30 分ごとの回とメモの回は同じ `run.lock`。メモの回はロックが取れなければ何もせずに終了コード 0（次の 5 分で送る）。30 分ごとの回はロックが取れないとき今までどおり。
- **メモの回は速く終わる**: 送る待ちが無ければ、RMS・基幹・Chatwork のどれにもつながず、ログも 1 行だけ書いて終わる。休業日の判定（基幹 DB を読む）もしない。

## Task List

### Phase 1: 保存と規則

## Task 1: 表 `rms_memo` を足す

**Description:** `schema.sql` と `order_warnings_store.SCHEMA` に `rms_memo`（id・order_ref・memo・user_id・created_at・status・sent_at・tries・reason）と、status の索引を足す。

**Acceptance criteria:**
- [ ] 既存の DB（No.46 の表がある）を開くと `rms_memo` が足され、既存の行はそのまま
- [ ] status は `pending`／`sent`／`error`／`canceled`／`skipped` だけ（CHECK）

**Verification:**
- [ ] `py -3 -m unittest tests.test_order_warnings_store`（SCHEMA と schema.sql の一致を含む）

**Dependencies:** None
**Files likely touched:** `server/OrderWarnings.Api/schema.sql`、`tools/order_warnings_store.py`、`tests/test_order_warnings_store.py`
**Estimated scope:** S（0.5h）

## Task 2: メモの組み立ての規則

**Description:** `rakuten_rules.append_memo(current, add)` を足す。後ろに全角空白で足す、Ⅰ／Ⅱ／Ⅲ／ⅰ／ⅱ／ⅲ を 1／2／3 に、今のメモの最後にもう同じメモがあれば足さない（やり直しで二重にしない）、1,000 文字を超えるなら「送らない」を返す。`is_rakuten_order(order_ref)` と、店舗番号から店舗を引く関数も足す。

**Acceptance criteria:**
- [ ] 今のメモが空・前後に空白・すでに足してある・ちょうど 1,000 文字・1,001 文字のテストが通る
- [ ] Amazon・Yahoo・形の違う注文番号は楽天ではないと判定する

**Verification:**
- [ ] `py -3 -m unittest tests.test_rakuten_rules`

**Dependencies:** None
**Files likely touched:** `tools/rakuten_rules.py`、`tests/test_rakuten_rules.py`
**Estimated scope:** S（1h）

### Checkpoint: Phase 1
- [ ] Python のテストがすべて通る

### Phase 2: API と画面

## Task 3: API が送る待ちを残す

**Description:** `Resolve` で、メモが空でなく、この呼び出しで済みにした行に楽天の注文番号があれば、受注ごとに 1 件 `rms_memo` に `pending` を足す（同じトランザクション）。結果に `RmsQueued`（件数）を足す。`Reopen` で、戻した行の受注の `pending`・`error` を `canceled` にし、`sent` があれば結果に「RMS には書いたまま」を返す。`GET /api/warnings` の行に RMS の状態（最新の 1 件の status・sent_at・reason）を足す。

**Acceptance criteria:**
- [ ] メモが空・楽天以外・すでに済みの行では足さない
- [ ] 同じ受注の 3 行を 1 回で済みにしても 1 件
- [ ] 戻すと送る前のものは送らない。送った後は RMS の状態が「送った」のまま

**Verification:**
- [ ] `dotnet test server/OrderWarnings.sln`（WarningTests に足す）

**Dependencies:** Task 1
**Files likely touched:** `server/OrderWarnings.Api/WarningStore.cs`、`Program.cs`、`server/OrderWarnings.Api.Tests/WarningTests.cs`
**Estimated scope:** M（2.5h）

## Task 4: 画面に RMS の列と案内

**Description:** `warnings.html` のメモ欄の下に「楽天の受注は、このメモを RMS のひとことメモの後ろに書き足します（5 分ほどで反映）」。一覧に「RMS」列（送る待ち／送った 日時／エラー 理由／送らない 理由／空）。戻した結果に「RMS には書いたまま」があれば出す。

**Acceptance criteria:**
- [ ] 楽天の行で、メモを付けて済みにすると「送る待ち」が出る
- [ ] 楽天以外の行は RMS の列が空

**Verification:**
- [ ] 開発 PC で API を動かし、ブラウザーで操作して確かめる（丸岡さん）

**Dependencies:** Task 3
**Files likely touched:** `web/warnings.html`
**Estimated scope:** S（1.5h）

### Checkpoint: Phase 2
- [ ] `dotnet test` が通り、画面で送る待ちが出ることを確かめた

### Phase 3: exe が送る

## Task 5: `rms_memo_queue.py` と `--only memo`

**Description:** `rms_memo_queue.py` に、送る待ち（`pending`・`error`）を古い順に読む、結果を書く（sent／error で tries を増やす／skipped）関数を置く。`rakuten_order_update.py` に `--only memo` を足す。
- メモの回: ロックが取れなければ終了 0。待ちが無ければ終了 0（休業日の判定もしない）。あれば店舗ごとに getOrder → `append_memo` → updateOrderMemo。
- 30 分ごとの回: 各店舗の ② の前に同じことをする。
- 通信エラーは `error`（3 回目で通知して止める）、RMS に注文が無い・不正文字で断られた・1,000 文字超は `skipped` で通知。
- dry-run は SQLite に書かず、監査 CSV と preview だけ。
- Chatwork「注残警告のメモを RMS に書きました（N 件）」と CSV。送るものが無ければ送らない。

**Acceptance criteria:**
- [ ] 待ちが無い回は RMS の偽物が呼ばれない
- [ ] ロックが取れないメモの回は何もしない
- [ ] 途中で止まった回をやり直しても、同じメモが二重に足されない
- [ ] 401・403 で止まる、エラー 3 回で知らせる

**Verification:**
- [ ] `py -3 -m unittest tests.test_rakuten_order_update tests.test_rms_memo_queue`
- [ ] 本番の RMS に `--only memo --dry-run`（開発 PC の SQLite に試しの待ちを 1 件入れて）

**Dependencies:** Task 1・2
**Files likely touched:** `tools/rms_memo_queue.py`（新規）、`tools/rakuten_order_update.py`、`tools/rakuten_order_notify.py`、`tests/test_rms_memo_queue.py`（新規）、`tests/test_rakuten_order_update.py`
**Estimated scope:** M（3h）

## Task 6: No.50 の ② にも 1,000 文字の確認

**Description:** ② の `build_memo` の結果が 1,000 文字を超えるときは送らずに「送らない（ひとことメモが 1,000 文字を超える）」として知らせる（仕様の調べで気づいた点）。

**Acceptance criteria:**
- [ ] 1,001 文字になる注文は RMS に送らず、通知の「送らなかった注文」に出る

**Verification:**
- [ ] `py -3 -m unittest tests.test_rakuten_order_update`

**Dependencies:** Task 2
**Files likely touched:** `tools/rakuten_order_update.py`、`tests/test_rakuten_order_update.py`、`docs/楽天注文更新_仕様.md`
**Estimated scope:** XS（0.5h）

### Checkpoint: Phase 3
- [ ] Python・.NET のテストがすべて通る

### Phase 4: 導入

## Task 7: exe・API を作り、手順書を直す

**Description:** `rakuten_order_update.exe` と `dist/order_warnings_api` を作り直す。`docs/楽天注文更新_サーバー導入手順.md` に 2 つ目のタスク `ECRakutenOrderMemo`（`--only memo`、毎日 8:00〜20:00 に 5 分ごと、実行中なら始めない、10 分で止める）と、`data\order_warnings\` の権限（タスクの実行ユーザー）を書く。`docs/卸在庫チェック_サーバー導入手順.md` の /api の入れ替えに追記。

**Acceptance criteria:**
- [ ] exe のビルドでテストがすべて通る
- [ ] 手順書に入れ替えの順番（API・画面 → exe → タスク）と戻し方がある

**Verification:**
- [ ] `py -3 tools/build_exe.py rakuten_order_update`、`dotnet publish …`

**Dependencies:** Task 3〜6
**Estimated scope:** S（1.5h）

## Task 8: サーバーに入れて試す（丸岡さん）

**Description:** 手順書どおりに入れ替え、楽天の受注の警告 1 件で、メモを付けて済みにし、5 分以内に RMS のひとことメモの後ろに足されることを確かめる。

**Dependencies:** Task 7

## Risks and Mitigations

| Risk | Impact | Mitigation |
|------|--------|------------|
| 担当者が RMS の画面でメモを直しているときに同時に書く | 中（どちらかの書き込みが消える） | 読んでから送るまでを短くする。② と同じ既知の制約として仕様に残す |
| タスクの実行ユーザーに `data\order_warnings\` の書き込み権限が無い | 中（送ったのに sent にならず、次の回に二重になりかける） | 「同じメモが最後にあれば足さない」で二重を防ぐ。導入手順で権限を確かめる |
| 5 分ごとのタスクが 30 分ごとの回と重なる | 低 | 同じロック。メモの回は取れなければ何もしない |
| C# と Python の店舗番号がずれる | 低 | Python 側のテストで C# の定数と突き合わせる |

## Open Questions

- なし（仕様で決めた）。タスクの時間帯「毎日 8:00〜20:00」はたたき台なので、導入のときに担当者の時間帯と合わせる。

## 見込み工数

Task 1〜7 で約 10.5h（Task 8 は丸岡さん）。
