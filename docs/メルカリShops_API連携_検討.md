# メルカリShops API 連携の検討（在庫の自動更新・出荷通知の自動送信）

記録日: 2026-12-07  
更新日: 2026-12-09（サンドボックスで出荷通知を通しで確認）  
状態: 調査中（サンドボックスで在庫更新・出荷通知とも確認済み。受注班への確認と本番の準備が残り）  
依頼元: 受注班（2026-12-04 メール）／タスクボード No.39

## 1. 依頼の内容

1. **在庫の自動更新**: メルカリShops は itemRobot と連携していない。他モールと在庫を共有するには API での在庫更新が要る。
2. **出荷通知の自動送信**: 商品数・受注数の増加を見越し、受注班の作業を減らす。
3. 対象外: 商品の一括登録（CSV の一括登録で足りる）。

## 2. 結論（現時点）

| 項目 | できるか | 根拠・要点 |
|---|---|---|
| 在庫の自動更新 | **できる** | SKU 単位の更新 mutation があり、1 回 20 SKU まで。SKU は `skuCode`（＝今の CSV の「SKU1_商品管理コード」）で引ける |
| 出荷通知の自動送信 | **できる** | 新 API（`createOrderShipping` → `updateOrderShippingTrackingCode` → `completeOrderShipping`）で発送完了まで送れることをサンドボックスで確認（2026-12-09）。配送会社の項目は無く、送り状番号だけ送る。1 注文を複数の荷物に分けられる |
| 受注の取得 | できる | `orderTransactions`（期間・ステータスで絞り込み）。出荷通知の対象を特定するのに使う |

ただし、**本番で使うには API 利用の契約と固定 IP の申請が要る**（3-1）。技術面より先に、ここを進める必要がある。

## 3. API の要点（公式仕様 https://api.mercari-shops.com/docs/index.html より）

### 3-1. 利用の前提（重要）

- 形式は **GraphQL**。本番 `https://api.mercari-shops.com/v1/graphql`、サンドボックス `https://api.mercari-shops-sandbox.com/v1/graphql`。
- 認証は `Authorization: Bearer <Personal API Access Token>`。**有効期限なし**（ロジレスのような 30 日更新は不要）。1 ショップ 10 個まで。サンドボックスと本番のトークンは別物。
- **User-Agent が必須**: `<API_CLIENT_NAME>/<VERSION>`。`API_CLIENT_NAME` は**ソウゾウとの利用契約時に付与される事業者識別名**（ショップ名ではない）。
- **固定 IP の事前申請が必須**（本番・サンドボックスとも。日本国内の固定 IP、共有 IP・範囲指定は不可）。未登録の IP からは 404。→ 実行するサーバー（在庫更新・Amazon 出荷通知と同じサーバー）の外向き固定 IP を申請することになる。
- 既存手順書（docs/各モールAPI認証情報の取得手順.md）にも「自社バッチから直接呼ぶ場合は、ソウゾウとの利用契約と、契約時に案内されるクライアント名が必要」とある。

### 3-2. 在庫の更新

- 在庫は **SKU（ProductVariant）単位**。商品単位の `updateProduct` では在庫を変えられない。
- `updateProductVariants(inputs: [...])` … **1 回 20 SKU まで**。1 件ずつなら `updateProductVariant(by, input)`。
- 加減算の `increaseProductVariantStock` / `decreaseProductVariantStock` もあるが、今の在庫更新ツールと同じく**絶対値で上書き**する方が合う。
- 在庫数は **0〜9999**。
- SKU の指定は `ProductVariantBy`（ID または SKU コード）。`skuCode` は管理画面の「商品管理コード」。JAN も持てる。
- 同時更新でぶつかると `FAILED_PRECONDITION`（`PRODUCT_DIFFERENCE_FOUND`）。読み直して再送。
- 商品一覧は `products`（カーソル方式、1 回最大 200 件、SKU コードは前方一致で検索可）。

#### サンドボックスでの試行結果（2026-12-07）

テスト商品 3 つ（SKU `TESTB01`・`TESTD01〜10`・`TESTE01〜10`、計 21 SKU、カテゴリ「大人用おむつ」、配送方法 UNDECIDED）を作って試した。

| 試したこと | 結果 |
|---|---|
| 1 件を skuCode 指定で 7 に | 成功。コスト 2 ポイント |
| 20 件まとめて 11 に | 成功。**コスト 2 ポイント**（1 件と同じ） |
| 21 件まとめて | `BAD_USER_INPUT`（1 件も変わらない） |
| 10000／-1 | `BAD_USER_INPUT`（仕様書にある `PRODUCT_VARIANT_STOCK_OUT_OF_RANGE` ではなかった） |
| 0 に | 成功 |
| 無い SKU 1 件 | `NOT_FOUND` |
| 3 件中 1 件が無い SKU | **全体が `NOT_FOUND` で、残りの 2 件も変わらない**（まとめて送ると全部か無しか） |
| 商品一覧の読み直し（10 商品・各 SKU と在庫数） | コスト 11 ポイント |
| 商品の作成 SKU 10 個 | 成功。20 個・25 個は `BAD_USER_INPUT`（1 商品の SKU は 10 個までと見られる。今の CSV の SKU1〜10 と一致） |

分かったこと:

- **レート制限は問題にならない**。20 SKU の更新が 2 ポイントなので、1 時間 10,000 ポイントで 9 万 SKU 以上送れる。商品一覧の読み取り（10 商品で 11 ポイント）を足しても余裕がある。
- **送る前に、メルカリ側にある SKU だけに絞る必要がある**。無い SKU が 1 件混ざると、同じ回の 20 件が全部はじかれる。夜間在庫更新（Amazon）と同じく、先に `products` で SKU の一覧と今の在庫数を読み、その SKU だけ送る。はじかれた回は 1 件ずつ送り直して原因の SKU を特定する作りにする。
- 範囲外の数（10000 以上）は送る前に 9999 に丸める。エラーは `BAD_USER_INPUT` としか返らず、原因が分からないため。
- テスト商品はサンドボックスに残してある（出荷通知の試行に使う）。

### 3-3. 受注の取得

- `orderTransactions`（旧 `orders` は非推奨）。絞り込みは `orderedDateGte/Lt`・`updatedDateGte/Lt`（**UTC**）、`statuses`、`salesChannels`。
- 注文の明細（`products`）に `variant { skuCode janCode }`、`purchasedQuantity`、`unshippedQuantity` などがある。
- 匿名配送（メルカリ便）の注文は配送先住所が null。

### 3-4. 出荷通知

新 API の流れ（旧 `completeOrder` / `updateShippingTrackingCode` は非推奨で、配送方法によってはエラー）:

1. `createOrderShipping`（`idempotencyKey`・`orderTransactionId`・出荷する `products`［productId と数量］）→ 荷物（orderShipping）ができる
2. `updateOrderShippingTrackingCode` … 追跡番号（任意）
3. `completeOrderShipping`（`orderShippingId`・`orderTransactionId`）… 発送完了

- 1 注文を複数の荷物に分けられる（Amazon 出荷通知の「2箱目以降」に近い扱いが要る）。
- **配送会社を指定する項目は無い**（2026-12-07 サンドボックスのスキーマで確認。2026-12-14 本番のスキーマでも同じ。`OrderShipping` にも配送会社の欄は無い）。送るのは追跡番号（`trackingCode`）だけ。指定の方法・今後の予定はメルカリへ問い合わせ中（2026-12-14）。
  - `UpdateOrderShippingTrackingCodeInput` = `orderShippingId`・`orderTransactionId`・`trackingCode`（すべて必須）
  - `CompleteOrderShippingInput` = `orderShippingId`・`orderTransactionId`
  - `CreateOrderShippingInput` = `idempotencyKey`（失敗時は同じキーで再送）・`orderTransactionId`・`products`（`OrderShippingProductInput` の配列）
- 配送方法（`ShippingMethod`）は商品ごとの設定: `UNDECIDED`（ショップが任意の配送方法を選ぶ＝佐川・ヤマト等の自社手配）／`MERCARI_SHIPPING_YAMATO`（らくらくメルカリ便）／`MERCARI_SHIPPING_YAMATO_COOL_*`／`MERCARI_SHIPPING_YAMATO_FOR_BUSINESS`（メルカリBiz配送）／`COOL`。メルカリ便の荷物は伝票をメルカリ側で発行するため、自社の送り状番号を送る流れとは別になる見込み。
- 状態の値: 注文 `OrderTransactionStatus` = WAITING_FOR_PAYMENT／WAITING_FOR_SHIPPING／COMPLETING／COMPLETED／CANCELING／CANCELED／CREATING。荷物 `OrderShippingStatus` = CREATED／WAITING_FOR_SIZING／COMPLETING／COMPLETED／CANCELED。

#### サンドボックスでの試行結果（2026-12-09）

テスト注文（`TESTD01`×2・`TESTD02`×1、注文 ID `2JafXpTU34ffhcavoFCp4f`）を作り、2 つの荷物に分けて発送完了まで通した。

| 試したこと | 結果 |
|---|---|
| テスト注文を作る | 成功。状態は WAITING_FOR_SHIPPING。**注文と同時にメルカリ側の在庫が減った**（D01 11→9、D02 11→10） |
| `orderTransactions(statuses:[WAITING_FOR_SHIPPING])` | 作った注文が返る |
| 荷物を注文数より多く作る（D01 を 5 個） | `FAILED_PRECONDITION` |
| 荷物1（D01×2）を作る | 1 回目は `FAILED_PRECONDITION`。**同じ `idempotencyKey` で送り直すと成功し、荷物は 1 つだけ**（重複しない）。1 回目が失敗した理由は分からない（直前の数量超過の失敗の影響の可能性） |
| 荷物1 に送り状番号を登録 | 成功（荷物は CREATED のまま） |
| 荷物1 を発送完了 | 成功（COMPLETING を経て COMPLETED） |
| 同じ荷物をもう一度発送完了 | `FAILED_PRECONDITION`（2 回目は失敗として返る＝冪等ではない） |
| 発送完了の後に送り状番号を直す | 成功（COMPLETING 中に変えられた。最終の番号が残った） |
| 荷物2（D02×1）を送り状番号なしで発送完了 | 成功 |
| 全部の荷物が完了した後の注文 | **COMPLETED**（一部だけ完了の間は WAITING_FOR_SHIPPING のまま） |
| `orderShippings(orderTransactionId)` | 荷物ごとに状態・送り状番号・発送日時が読める（`edges { node { … } }` の形。コスト 41 ポイント） |

作りに効くこと:

- 荷物を作るときの `idempotencyKey` は、**基幹の送り状 1 件ごとに決まった値**（例: `T940運送便伝票.ID`）にする。失敗したら同じキーで送り直せば、二重に荷物ができない。
- 発送完了は 2 回目がエラーになるので、送り済みを記録する（Amazon 出荷通知の ship_sent と同じ）。エラーになったら `orderShippings` で状態を読み、COMPLETING／COMPLETED なら送り済みとして扱う。
- 送り状番号は発送完了の後でも直せる。
- 注文が入るとメルカリ側で在庫が減る。在庫更新は絶対値で上書きするので、計算から送信までの間に売れた分を戻してしまうことがある（Amazon と同じ性質）。在庫の計算元（販売管理・ロジレス）にメルカリの受注が反映されるまでの時間差を、仕様で決める必要がある。
- サンドボックスに残っているもの: テスト商品 3 つ（`TESTB01`・`TESTD01〜10`・`TESTE01〜10`）と、テスト注文 3 件（完了 2 件・キャンセル 1 件）。

#### サンドボックスでの追加の試行（2026-12-09 午後）

本番の作りを決めるため、追跡番号の形式チェック・キャンセル済みの注文・一覧のページ送りとポイントを試した。この時間帯のサンドボックスは不安定で、503 や `INTERNAL_SERVER_ERROR`（「temporarily unavailable」「DEADLINE_EXCEEDED」）がたびたび返った。

| 試したこと | 結果 |
|---|---|
| テスト注文を作る | `INTERNAL_SERVER_ERROR` や 503 が返ったのに、**注文は実際にはできていた**（2 件） |
| 追跡番号に全角数字・50 桁・300 桁を登録 | **すべて受け付けた**（形式のチェックは無い） |
| 追跡番号に空・`abc`・`1234`・ハイフン入りを登録 | `INTERNAL_SERVER_ERROR` が返った。不安定な時間帯だったので、形式チェックで断られたのかは判断できない（12/09 昼は、追跡番号なしで発送完了できた） |
| 荷物を作った後に注文をキャンセル（`cancelOrderTransaction`） | 注文は CANCELING を経て CANCELED。**作ってあった荷物は `orderShippings` から消えた** |
| キャンセル後に、その荷物へ追跡番号の登録・発送完了 | `NOT_FOUND` か `FAILED_PRECONDITION` |
| キャンセル後に新しい荷物を作る | `FAILED_PRECONDITION` |
| キャンセル後のメルカリ側の在庫 | 戻らなかった（`TESTD01` 9→7 のまま） |
| `orderTransactions` の 1 回の件数 | 100 件まで。101 件以上は `BAD_USER_INPUT`。ポイントは 件数＋1 |
| `orderTransactions` を日付（`orderedDateGte`）で絞る | 使える |
| `products` の 1 回の件数とポイント | SKU まで読むと応答の cost は **1＋2×件数**（実際の商品数に関係なく、指定した件数で決まる）。200 件（cost 401）は通り、500 件は `FAILED_PRECONDITION`。1 回の上限は 2,000 ポイント。この cost は見積もりで、実際に引かれるのは少ない（下の 2026-12-11 本番の実測） |
| `products` のページ送り | `pageInfo { hasNextPage endCursor }` と `after` で 2 ページ目が読めた |

作りに効くこと:

- **エラーが返っても、処理が済んでいることがある**。送り直しは必ず同じ `idempotencyKey` で行い、結果は `orderShippings` を読んで確かめる。「エラーだったから未送信」とは決めない。
- **追跡番号はこちらで形式を確かめてから送る**。メルカリ側では確かめていない（全角や桁違いでも通る）。佐川・ヤマトの桁数の決まりは、Amazon 出荷通知と同じものを使う。
- **キャンセルされた注文は送らずに知らせる**。荷物を作る前に `orderTransaction` の状態を読み、CANCELING／CANCELED なら送らずに Chatwork へ流す。作った後にキャンセルされた場合も、上のエラーで判断できる。
- **商品一覧は 200 件ずつ読む**（1 ページ cost 401。1 回の上限 2,000 に収まる件数）。本番は 2026-12-11 時点で 5 ページ（SKU 1,187）。実際に残りから引かれたのは 5 ページで 30 ポイント足らずで、1 時間の枠（10,000）を気にする量ではない。
- **基幹の注文番号との突き合わせ**: メルカリの注文 ID は 22 文字（例 `2JafrKcAns8A4mNbWGowqf`）。先頭は作成時刻に沿って並ぶらしく、近い時刻の注文・荷物は先頭 4〜5 文字が同じだった（`2JafX…`・`2Jafr…`・`2Jafs…`）。基幹の客先注文番号は先頭 10 文字なので、ふつうは区別できる。ただし同時刻の注文では重なる恐れが残る。突き合わせは、TW230 に残るロジレスの受注コード（全桁のはず）を使う方が確実。ロジレスの受注コードと API の注文 ID が同じ値かは、**本番の注文 1 件で確かめる**（サンドボックスでは確かめられない）。

### 3-5. その他

- レート制限: ショップ単位で **1 時間 10,000 ポイント**、1 リクエスト最大 2,000。超過は HTTP 400 `TOO_MANY_REQUESTS`。ヘッダー `X-Ratelimit-Remaining` 等で残りが分かる。
  - 実測（2026-12-07・12-09 サンドボックス）: 在庫更新は 20 SKU で 2 ポイント。商品一覧は cost 1＋2×件数（200 件で 401）。注文一覧は 件数＋1（最大 100 件）。
  - **応答の cost は見積もり（1 リクエストの上限 2,000 の判定に使う値）で、1 時間の枠から実際に引かれる量ではない**。2026-12-11 本番: 接続確認（cost 5）の後の残り 9,985、続けて商品一覧 200 件を 5 ページ（各 cost 401）読むと、残りは 9,974 → 9,970 → 9,966 → 9,962 → 9,958 と 1 ページ 4 ずつしか減らなかった。メルカリの資料での裏付けはまだ無い。
- Webhook あり（`order_transaction_created` / `paid` / `canceled` など）。ただし受け口のサーバーが要るため、当面は使わずポーリングで足りる。
- **予定されている破壊的変更**: カート機能（複数商品の注文）の導入に伴い、旧 API 群（`order`／`orders`、`completeOrder`、`updateShippingTrackingCode`、`cancelOrder`、`addTransactionMessage`、webhook `order_*` など）が **2026 年 12 月末〜2027 年初頭に廃止**される予定（資料「カート機能導入に伴うAPIへの影響」2026-08-17 更新版、2026-12-10 に読んだ）。出荷通知は新 API 群（`orderTransaction(s)`・`orderShippings`・`createOrderShipping`・`updateOrderShippingTrackingCode`・`completeOrderShipping`）だけで作る。`createOrderShipping` の `idempotencyKey` は必須で、同じキーで内容を変えると `FAILED_PRECONDITION`。1 つの荷物には同じ配送方法の商品しか入れられない。商品・在庫の API は注文管理ではないので影響しない。詳細は `docs/メルカリ出荷通知_仕様.md`。
- サンドボックスは API 専用（管理画面なし）。テスト注文は `debugCreateOrderTransaction` で作れる。メルカリ便・コンビニ払い等は使えない。

## 4. 社内の今の仕組みとのつながり

### 4-1. 在庫

- 今は「全モール在庫更新ツール」（engine.py `update_mercari`）が、メルカリから出した `product_data.csv` の「SKU1〜10_商品管理コード」を読み、Amazon と同じ計算（`parse_sku` → `calc`）で在庫数を書き換えた CSV を作り、人がアップロードしている。
- API の `skuCode` は同じ商品管理コードなので、**計算ロジックはそのまま使える**。夜間在庫更新（nightly_amazon.py）と同じ形で、
  1. `products` で全 SKU と今の在庫数を読む
  2. 販売可能在庫を計算（卸の調整在庫＋ロジレスのフリー在庫）
  3. 急減・同数を除いて 20 SKU ずつ `updateProductVariants`
  
  という流れにでき、Amazon 側の仕組み（急減チェック・監査 CSV・Chatwork 通知・営業日判定）を流用できる。
- 夜間在庫更新の仕様書は「メルカリ API を呼ぶ」を Never にしている。組み込むならこの仕様の改訂（またはメルカリ用の別仕様）が要る。

### 4-2. 出荷通知

- メルカリの受注は**ロジレス経由**で入っている（ロジレスの店舗「メルカリ」id 22394）。注残取込の自動化（logiless_mall_import）でも、基幹の客先注文番号は `order_` ＋メルカリ注文番号の**先頭 10 文字**になっている（logiless_tw230.py `customer_order_key`）。
  - 先頭 10 文字では API の注文 ID と一致しない可能性がある。出荷通知では、`orderTransactions` で読んだ注文の ID と前方一致で突き合わせるか、ロジレスから元の注文番号を引く必要がある。
- **ロジレスから出荷した分はロジレスがメルカリへ返している**（2026-12-09 受注班に確認）。そのため自動化の対象は基幹の送り状（`T940運送便伝票`：自社倉庫・メーカー直送）の分だけになり、Amazon 出荷通知（amazon_ship_confirm.py）の作りをそのまま流用できる。配送会社も佐川・ヤマトで Amazon と同じ。API には配送会社の欄が無いので、送るのは追跡番号だけになる。

## 5. 確認したいこと（Open Questions）

| # | 内容 | 誰に |
|---|---|---|
| 1 | ソウゾウとの API 利用契約は済んでいるか。クライアント名（User-Agent 用）は何か（2026-12-07 時点で未定。サンドボックスは仮の `PANDORA_TEST/0.0.0` で通った） | 受注班／丸岡 |
| 2 | ~~サンドボックスのトークンの置き場所~~ → 解決: 認証フォルダの `mercari_shops_sandbox.json`（`access_token`・`client_name`）。本番は別ファイル `mercari_shops.json` にする | 丸岡 |
| 3 | 固定 IP: 開発 PC からサンドボックスへ通った（申請済みの IP と見られる）。本番を動かすサーバーの IP の申請が要る | 丸岡／インフラ |
| 4 | ~~ロジレスはメルカリShops へ出荷通知を返しているか~~ → 解決（2026-12-09 受注班）: ロジレス出荷分はロジレスが自動で送っている。自動化の対象は自社出荷分だけ | 受注班 |
| 5 | ~~今メルカリの出荷通知をどう入力しているか~~ → 解決（2026-12-09 受注班）: 自社出荷分だけを、メルカリShops の管理画面で手入力。**1 日の件数は未回答** | 受注班 |
| 6 | ~~メルカリの出荷で使う配送会社~~ → 解決（2026-12-09 受注班）: 佐川・ヤマト（Amazon 等と同じ）。らくらくメルカリ便は使っていない | 受注班 |
| 7 | ~~在庫更新の頻度~~ → 解決（2026-12-09 受注班）: Amazon と同じ平日 16:00 の 1 回でよい | 受注班 |
| 8 | ~~7 桁の見積番号の SKU・1 商品に複数 SKU があるものの扱いが、今の CSV と同じでよいか~~ → 解決（2026-12-09 丸岡）: 今の CSV（engine.py `update_mercari`）と同じ扱いでよい | 丸岡 |

## 6. 次の手順

1. ~~サンドボックスで疎通（`products` の読み取りだけ）~~ → 2026-12-07 開発 PC から成功（HTTP 200、商品 0 件、このクエリのコスト 1 ポイント）。サンドボックスに商品が無いので、試すにはまず `createProduct` でテスト商品を作る
2. ~~スキーマの確認~~ → 2026-12-07 確認（3-4 に反映）。`UpdateProductVariantInput` は `stockQuantity`・`janCode`・`name`・`catalogId`・`maxQuantityPerOrder` 等、`ProductVariantBy` は `id` か `skuCode`
3. ~~サンドボックスで在庫更新を試し、ポイント消費を実測~~ → 2026-12-07 済み（3-2 の試行結果）
4. テスト注文（`debugCreateOrderTransaction`）で出荷通知の 3 段階を試す
   - **2026-12-09 確認済み**（3-4 の試行結果）。12/07 の内部エラーはサンドボックス側の不具合で、メルカリが修正した（2026-12-09 に受け取った回答。追加の設定は不要とのこと）。
   - 以下は 2026-12-07 の記録。**テスト注文が作れず未実施**。`debugCreateOrderTransaction`・旧 `debugCreateOrder` とも、毎回 `INTERNAL_SERVER_ERROR`（HTTP 200・「request failed due to internal server error」）。
   - 試した条件: SKU 10 個の商品／SKU 1 個の商品、数量 1・2、クレジットカード（金額＝商品価格 1,000 円）・残高払い・支払い指定なし、`debugEnableMultiplePurchase` 実行後（成功）。商品はいずれも OPENED・配送方法 UNDECIDED・送料出品者負担・在庫あり。ショップは OPEN。
   - 入力の誤りなら `BAD_USER_INPUT` が返るはずなので、サンドボックス側の不具合かショップの設定不足とみられる。メルカリShops の API サポートへ問い合わせる（問い合わせ ID の例: `688556448785408337`、2026-12-07 夕）。
   - 確かめられたのは入力型と戻り値の形まで（3-4）。`createOrderShipping` の戻り値は `orderShipping`、`completeOrderShipping` の戻り値は `orderShippingId`。
5. カート機能の破壊的変更の資料を読む
6. 依頼元へ可否を回答し、在庫・出荷通知それぞれの仕様書（docs/）を起こす

## 7. 見込み工数（概算・仕様確定前）

| 作業 | 時間 |
|---|---|
| メルカリ API の共通部（GraphQL 呼び出し・User-Agent・レート制限の待ち・エラー）＋テスト | 3〜4h |
| 在庫更新（SKU 読み取り・計算は既存流用・20 件ずつ送信・監査・通知）＋テスト | 6〜8h |
| 出荷通知（受注の突き合わせ・荷物の作成〜完了・送り済みの記録）＋テスト | 8〜12h |
| サンドボックス検証・仕様書・サーバー導入手順 | 4〜6h |
| 合計 | 21〜30h |

契約・固定 IP 申請の待ち時間は含まない。
