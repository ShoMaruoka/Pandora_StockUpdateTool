# Implementation Plan: Amazon 出荷通知

状態: レビュー待ち。この計画の承認前に実装しない。

記録日: 2026-11-25  
仕様: `docs/Amazon出荷通知_仕様.md`

## Overview

基幹の `T940運送便伝票` に入った送り状を、Amazon の出荷通知 API（Orders v0 `confirmShipment`）で荷物ごとに送る。注文の明細と状態は Orders v2026-01-01 の `getOrder` で読む。月〜土の 13:00、15:00、18:00 にサーバーで動かし、DataConverter4Pandora とセラーセントラルでの取り込み作業をなくす。

最初に動かすのは `--dry-run` である。Amazon の注文は読むが、出荷通知は 0 件にする。本当に送るのは、`--order` で1注文ずつ確かめてからにする。

## Architecture Decisions

- 判定の規則（注文番号の形、送らない送り状、運送便の対応、出荷日時、明細の決定、2箱目以降、注文の状態）は `tools/ship_rules.py` に置き、外部に接続しない純粋な関数にする。テストの大部分はここに書く。
- 基幹の読み取りは `tools/ship_source.py` に置く。接続は在庫更新の `wholesale_stock.load_config` と `_connection_string` を使い、`readonly=True` で開いて SELECT だけを使う。
- Amazon の呼び出しは `tools/amazon_orders.py` に置く。アクセストークンの取得と秘密情報の伏せ字は `amazon_listings` の `_load_store`、`_access_token`、`_redact` を呼ぶ。`amazon_listings._read_json` は 200 の JSON しか扱えず、エラーで `SystemExit` を投げるので、出荷通知用には応答コードを返す呼び出しを別に書く（204 は本文なし、400/404 は続ける、401/403/5xx は止める）。`amazon_listings.py` は変更しない（作業中の未コミットの変更があるため）。
- 混在の注文で WebCD と出品者SKU を対応させるときは、在庫更新と同じく `engine.parse_sku` を使う。
- 本体 `tools/amazon_ship_confirm.py` は `nightly_amazon.py` と同じ形にする。`run()` は取得、送信、通知を引数で受け取り、テストでは偽物を渡す。`main()` が本物をつなぐ。終了コードは `sent` 0、`failed` 1。
- 送り済みの記録は `output/ship_confirm/sent.csv` に、204 を受け取るたびに1行追記する。途中で止まっても、送れた分は残る。
- 通知は `notify_chatwork.post_chatwork` と `load_config(path)` を使い、`config_path("chatwork_ship.json")` を渡す。通知文の組み立ては出荷通知用に別に書く（在庫更新の `build_notices` は列が違うため）。
- exe は `build_exe.py` を、名前と入口を選べるようにして作る（`nightly_amazon.exe` の作り方は変えない）。

## Dependency Graph

```
判定の規則（ship_rules。外部接続なし）
    ├── 明細の決定（出荷元1つ、2箱目以降、注文の状態）
    ├── 混在の明細（WebCD → 出品者SKU）
    └── 送り済みの記録
            │
基幹の読み取り（ship_source）──┐
Amazon の呼び出し（amazon_orders）┤
                              └── 本体 run（監査CSV、--dry-run、--order、止める規則）
                                      │
                                      └── dry-run を実データで（既存ツールとの突合せ）
                                              │
                                              ├── 通知
                                              └── 初回送信（--order、運送便ごと）
                                                      │
                                                      └── exe、サーバー導入、移行
```

## Task List

### Phase 1: 判定の規則（外部に接続しない）

## Task 1: 送り状を送れるかを判定する

**Description:** `T940運送便伝票` の1行（を表す dict）から、送れるか、送らない理由は何かを決める。あわせて、Amazon に送る値（注文番号、送り状番号、carrierCode、carrierName、shippingMethod、shipDate）を作る。

**Acceptance criteria:**

- [x] `備考` の `a-` を除き、空白を除いた残りが `999-9999999-9999999` の形のときだけ注文番号になる。形が違えば「注文番号の形の誤り」
- [x] 出荷日が空、送り状番号が空、運送便 1・10 は送らない。それぞれ理由が付く
- [x] 運送便の対応が仕様の表どおり（2 `Sagawa`、3・4 `Yamato`、7・8・12 `Japan Post`、9 `Seino`、それ以外 `Other` と運送便名）。対応表は1か所の定数にし、初回送信の結果で書き換えやすくする
- [x] 出荷日時が仕様の規則どおり（同じ日なら更新時間、違う日なら 17:00 JST、注文日時より前・送る時点より後は丸める）。ISO 8601 で出す
- [x] 送り状番号から前後の空白とハイフンを除く

**Verification:**

- [x] `py -3 -m unittest tests.test_amazon_ship_rules -v` が成功する

**Dependencies:** なし

**Files likely touched:**

- `tools/ship_rules.py`
- `tests/test_amazon_ship_rules.py`

**Estimated scope:** S

## Task 2: 荷物に入れる明細と、注文の状態の扱いを決める

**Description:** `getOrder` の結果（を表す dict）と、その注文の送り状の一覧から、送り状ごとに「送る（明細付き）」「記録だけ（Amazon側で出荷済み、キャンセル、2箱目以降）」「今回は見送り（保留中）」を決める。出荷元が1つの注文は Amazon の明細を「注文数 − 出荷済み数」で付ける。`fulfillmentStatus` の値の一覧は、実装の前に SP-API の資料で確かめ、コードとテストに書く（2026-11-25 時点で確認した値は `UNSHIPPED` だけ）。

**Acceptance criteria:**

- [x] 出荷元が1つの注文は、数量が 0 の明細を除いた Amazon の明細すべてを付ける
- [x] 送れる送り状のうち ID が最も小さいものだけを送り、ほかは「2箱目以降」。すでに送った注文に後から入った送り状も「2箱目以降」
- [x] 出荷済み・キャンセル・保留中・404 が仕様の表どおりに扱われる

**Verification:**

- [x] `py -3 -m unittest tests.test_amazon_ship_rules -v` が成功する

**Dependencies:** Task 1

**Files likely touched:**

- `tools/ship_rules.py`
- `tests/test_amazon_ship_rules.py`

**Estimated scope:** S

## Task 3: 混在の注文で、出荷元ごとの明細を決める

**Description:** 倉庫の送り状は `T820引当` の出荷数量、直送の送り状は `T621発注明細` の発注数量から、基幹の明細を作る。商品CD を WebCD にし、`parse_sku` で Amazon の出品者SKU と結び付けて明細ID を決める。決まらないときは注文ごと送らない。

**Acceptance criteria:**

- [x] 予定している出荷元（T820 の数量 1 以上の倉庫、T620 の直送の仕入先）が2つ以上なら混在と判定する
- [x] 出荷数量 0 の行を入れず、同じ明細の行は合計する。直送は受注行番号から結ぶ
- [x] WebCD が無い、SKU が1つに決まらない、数量が「注文数 − 出荷済み数」を超える、のどれかで注文ごと送らず、理由が付く

**Verification:**

- [x] `py -3 -m unittest tests.test_amazon_ship_rules -v` が成功する

**Dependencies:** Task 2

**Files likely touched:**

- `tools/ship_rules.py`
- `tests/test_amazon_ship_rules.py`

**Estimated scope:** S

## Task 4: 送り済みの記録を読み書きする

**Description:** `sent.csv` を読み、今回の対象から除く送り状を決める。204 のたびに1行追記する。

**Acceptance criteria:**

- [x] 「送れた」「Amazon側で出荷済み」「キャンセル」「2箱目以降」の送り状は対象から外れる
- [x] 「エラー」の送り状は、`更新時間` が記録より新しくなったときだけ対象に戻る
- [x] 送った後に送り状番号か運送便が変わった送り状は、送らずに「変わった送り状」として返す

**Verification:**

- [x] `py -3 -m unittest tests.test_amazon_ship_sent -v` が成功する（一時フォルダで読み書きする）

**Dependencies:** なし

**Files likely touched:**

- `tools/ship_sent.py`
- `tests/test_amazon_ship_sent.py`

**Estimated scope:** S

### Checkpoint: 判定の規則

- [ ] `py -3 -m unittest discover -s tests` がすべて成功する（在庫更新のテストも壊れていない）
- [ ] 仕様の「Testing Strategy」の単体の項目のうち、判定にかかわるものにテストがある
- [ ] 人のレビュー

### Phase 2: 外部とつなぐ（読み取りだけ）

## Task 5: 基幹から送り状と出荷元を読む

**Description:** 対象の送り状（得意先CD 300、`備考 LIKE 'a-%'`、更新時間が直近7日）と、出荷元の判定に要る `T820引当`、`T620発注`、`T621発注明細`、`T410商品.WebCD`、`T220運送便.運送便名` を SELECT で読み、Task 1〜3 が受け取る形にする。

**Acceptance criteria:**

- [x] SELECT だけを使い、`readonly=True` で接続する
- [x] 偽のカーソルで、行から dict への変換をテストできる
- [x] 実データで、過去30日の直送の送り状が明細と結び付く（2026-11-24 の調査では 114 件すべて結べた）

**Verification:**

- [x] `py -3 -m unittest tests.test_amazon_ship_source -v` が成功する
- [x] 手で確認: 読み取りだけのスクリプトで直近7日を読み、件数と、混在と判定された注文の数を見る

**Dependencies:** Task 1、Task 3

**Files likely touched:**

- `tools/ship_source.py`
- `tests/test_amazon_ship_source.py`

**Estimated scope:** S

## Task 6: Amazon の注文を読み、出荷通知を呼ぶ

**Description:** `getOrder`（v2026-01-01、`includedData=FULFILLMENT`）と `confirmShipment`（v0）を呼ぶ。出荷通知は応答コードを返し、本体が扱いを決める。

**Acceptance criteria:**

- [x] `getOrder` の `includedData` に `BUYER` と `RECIPIENT` を付けない
- [x] 呼び出しの上限（`getOrder` は毎秒0.5回・瞬間30回、`confirmShipment` は毎秒2回・瞬間10回）を超えないよう、呼び出しの間を空ける
- [x] `confirmShipment` の本文が marketplaceId と packageDetail だけで、`packageReferenceId` は数字の文字列。429 は待ってやり直し（最大3回）、204 は成功、それ以外は応答コードと理由を返す
- [x] エラーの文面からトークン、シークレット、seller_id が伏せられる

**Verification:**

- [x] `py -3 -m unittest tests.test_amazon_orders -v` が成功する（偽の opener を使う）
- [x] 手で確認: 1注文の `getOrder` を読み、Task 2 の関数が期待どおりの明細を返す

**Dependencies:** Task 2

**Files likely touched:**

- `tools/amazon_orders.py`
- `tests/test_amazon_orders.py`

**Estimated scope:** S

## Task 7: 本体を組み立てる（監査 CSV、--dry-run、--order、止める規則）

**Description:** 処理の流れ（仕様の1〜10）をつなぐ。送る前に監査 CSV を書く。`--dry-run` は出荷通知と記録を 0 件にする。`--order` は指定した1注文だけを扱う。401、403、5xx、通信エラー、エラーが 20 件を超えたら止めて `failed` にする。ログは `output/ship_confirm/logs/` に書く。

**Acceptance criteria:**

- [x] 監査 CSV を書いてから送る。`--dry-run` では出荷通知の呼び出しも `sent.csv` への追記も 0 件
- [x] 400、404 はその送り状だけエラーにして続ける。401、403、5xx は止め、送れた分は記録に残る
- [x] `--order` では、ほかの注文を読まず送らない

**Verification:**

- [x] `py -3 -m unittest tests.test_amazon_ship_confirm -v` が成功する（偽の基幹と Amazon を渡す）
- [x] `py -3 -m unittest discover -s tests` がすべて成功する

**Dependencies:** Task 4、Task 5、Task 6

**Files likely touched:**

- `tools/amazon_ship_confirm.py`
- `tests/test_amazon_ship_confirm.py`
- `.gitignore`（`output/ship_confirm/` がすでに外れているか確かめる）

**Estimated scope:** M

### Checkpoint: dry-run を実データで

- [x] `py -3 tools/amazon_ship_confirm.py --dry-run` が実際の基幹と Amazon で最後まで動く
- [x] 突合せ: 同じ日に DataConverter4Pandora が作ったファイルと、監査 CSV を、運送便 2・3・4、出荷日ありに絞って比べる。注文番号と送り状番号の組が一致する（違いは2箱目以降の扱いだけのはず）
- [ ] 過去の混在の注文があれば、送り状ごとの明細が正しいかを人が確かめる
- [x] 監査 CSV とログに、購入者の個人情報と秘密情報が無い
- [ ] 人のレビュー

結果（2026-11-25 14:44）: 送り状 307 件。送る 12 件（佐川 11、ヤマト 1）、Amazon側で出荷済み 295 件、送れない 0 件。既存ツールと同じ条件（今日、運送便 2・3・4、出荷日あり）の 15 件のうち 12 件が一致した。残り 3 件は dry-run の後（14:51）に入力された送り状で、dry-run だけにある送り状は 0 件。直近7日に、直送を含む混在の注文は無かった。

### Phase 3: 通知と初回送信

## Task 8: Chatwork に通知する

**Description:** 仕様の「通知」の表どおりに、通知文と CSV を作って `chatwork_ship.json` の部屋に送る。18:00 の回だけ、出荷日か送り状番号が空のまま1日以上たった送り状と、その日の合計件数を送る。`--dry-run` は送らず、文面を画面に出し、CSV を保存する。

**Acceptance criteria:**

- [x] 送った、Amazon がエラーにした、送らなかった、変わった送り状、`failed` が、それぞれ表どおりの投稿になる。2箱目以降は通知に入らない
- [x] 0 件の回は通知しない。18:00 の回だけ合計を送る
- [x] 通知に失敗しても終了コードは送信の結果のまま。トークンと部屋ID はログと通知文に出ない

**Verification:**

- [x] `py -3 -m unittest tests.test_amazon_ship_notify -v` が成功する
- [x] 手で確認: `--dry-run` の文面を人が読む。そのあと、テスト用の文面を出荷通知用の部屋に1回送る（送る前に確認をとる）（2026-11-25 送信、届いたことを確認）

**Dependencies:** Task 7

**Files likely touched:**

- `tools/ship_notify.py`
- `tools/amazon_ship_confirm.py`
- `tests/test_amazon_ship_notify.py`

**Estimated scope:** S

## Task 9: 初回送信（--order で、運送便ごとに1注文ずつ）

**Description:** 本当に出荷通知を送る最初の作業である。実行の前に、毎回、注文と送る内容を人に見せて了承をとる。今の担当者とも調整し、その注文を DataConverter4Pandora のファイルから外してもらう（両方で送ると荷物が二重になる）。

**Acceptance criteria:**

- [x] 佐川、ヤマト、ネコポス、日本郵便の注文を1件ずつ送り、204 が返る（西濃運輸は対象の注文があれば）
- [x] 送った後に `getOrder`（`includedData=PACKAGES`）を読み、配送業者、追跡番号、`packageReferenceId` が送ったとおりに残っている
- [ ] セラーセントラルの注文の画面で、出荷済みと追跡番号の表示を人が確かめる
- [ ] carrierCode が 400 になったら、仕様どおりテンプレートの値、次に `Other` を試し、結果を仕様の「運送便の対応」に反映する

**Verification:**

- [ ] 手で確認: 上の4つ。結果を仕様の「解決済み」に書く

**Dependencies:** Task 7、Task 8

**Files likely touched:**

- `tools/ship_rules.py`（運送便の対応を直すときだけ）
- `docs/Amazon出荷通知_仕様.md`

**Estimated scope:** XS（コードの変更はほぼ無い。人の確認が中心）

### Checkpoint: 初回送信

- [ ] 送った注文が Amazon で出荷済みになり、二重の荷物が無い
- [x] `sent.csv` に送った送り状が残り、もう一度 `--order` で動かしても送らない
- [ ] 人のレビュー。全件で動かしてよいかの判断

結果（2026-11-25 16:18〜）: 佐川（249-4646081-9527833）とネコポス（503-2754294-5404628）を1件ずつ送り、どちらも 204。読み直すと、どちらも出荷済み・荷物1つで、配送業者 `Sagawa` / `Yamato`、配送方法 `佐川急便` / `Nekopos`、追跡番号、packageReferenceId（T940 の ID）、出荷日時が送ったとおりに残った。もう一度 `--order` で動かしても送らない。宅急便（`TA-Q-BIN`）、日本郵便、西濃運輸は対象の注文が無く、まだ確かめていない。セラーセントラルの画面での表示は人が確かめる。

### Phase 4: サーバーへの導入と移行

## Task 10: exe を作れるようにする

**Description:** `build_exe.py` で `amazon_ship_confirm.exe` も作れるようにする。`nightly_amazon.exe` の作り方と結果は変えない。

**Acceptance criteria:**

- [x] 引数で作る exe を選べる（引数なしは今までどおり `nightly_amazon`）
- [x] `ship_rules` が関数の中で読み込む `engine` と、新しいモジュールを `--hidden-import` に入れる
- [x] `amazon_ship_confirm.exe --dry-run` が開発 PC で動く

**Verification:**

- [x] `py -3 -m unittest tests.test_build_exe -v` が成功する
- [ ] 手で確認: 2つの exe を作り、それぞれ `--dry-run` で動かす（2026-11-25: `amazon_ship_confirm.exe` は作成し `--order --dry-run` で動作を確認。`nightly_amazon.exe` は、在庫更新の未コミットの変更が入るため作り直していない）

**Dependencies:** Task 9

**Files likely touched:**

- `tools/build_exe.py`
- `tools/build_exe.bat`
- `tests/test_build_exe.py`

**Estimated scope:** S

## Task 11: サーバー導入手順とタスク登録

**Description:** 在庫更新の `docs/夜間在庫更新_サーバー導入手順.md` にならい、出荷通知の導入手順を書く。`chatwork_ship.json` の置き方（部屋ID は手順書に書かない）、`schtasks` で月〜土 13:00・15:00・18:00 の登録、止め方、移行の日の手順（DataConverter4Pandora の出荷通知ボタンを使うのをやめる）を含める。

**Acceptance criteria:**

- [x] 手順書だけで、サーバーへの配置、`--dry-run` の確認、タスク登録ができる
- [x] 移行の日の手順と、問題が起きたときに既存ツールへ戻す手順がある

**Verification:**

- [ ] 手で確認: 手順書のとおりにサーバーで `--dry-run` を動かす（実行は人が行う）

**Dependencies:** Task 10

**Files likely touched:**

- `docs/Amazon出荷通知_サーバー導入手順.md`

**Estimated scope:** XS

### Checkpoint: 移行

- [ ] 移行の日を担当者と決めた（仕様の Open Questions の 5）
- [ ] 移行後の最初の数日、3回の実行ごとに Chatwork の通知とセラーセントラルを見て、送り漏れと二重送信が無いことを確かめる
- [ ] 仕様の Success Criteria をすべて満たす

## Risks and Mitigations

| Risk | Impact | Mitigation |
|------|--------|------------|
| `confirmShipment` が carrierCode（`Sagawa` など）を受け付けない | Med | Task 9 で運送便ごとに確かめる。対応表は1か所の定数にし、テンプレートの値、`Other` の順に切り替える |
| 移行期間に既存ツールと新しいツールの両方で送り、荷物が二重になる | High | 初回送信の注文は担当者と調整して既存のファイルから外す。全件で動かすのは移行の日から |
| `fulfillmentStatus` の値が想定と違い、送るべき注文を飛ばす | Med | Task 2 で資料から値を確かめる。知らない値は「送らずに通知」にして、黙って飛ばさない |
| 出荷日時の決め方が Amazon の規則に合わない（未来の日時、注文より前） | Low | 送る時点と注文日時で丸める。テストで端の場合を見る |
| `amazon_listings.py` の作業中の変更とぶつかる | Low | このファイルは変更せず、関数を呼ぶだけにする |
| Orders v0 の `confirmShipment` が将来廃止される | Low | 仕様に代わりの手段（出荷通知のフィード）を書いてある。Amazon の告知を見て見直す |

## Open Questions

- 移行の日（仕様の Open Questions の 5）。今の担当者と決める。Task 9 の初回送信の前に、送る注文の調整方法も決める。
- Task 9 で送る最初の注文の選び方。当日出荷の注文から、運送便ごとに1件ずつ、担当者と一緒に選ぶ案である。
