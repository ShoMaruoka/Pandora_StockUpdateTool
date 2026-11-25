# Amazon 出荷通知のサーバー導入手順

記録日: 2026-11-25  
仕様: `docs/Amazon出荷通知_仕様.md`

Amazon 出荷通知を1つの exe（`amazon_ship_confirm.exe`）にして、夜間在庫更新と同じ常時起動の Windows サーバーに載せる手順である。exe は開発 PC で作る。サーバーに Python は要らない。

夜間在庫更新がすでに動いているサーバーに足すことを前提にしている。配置先、`settings.json`、認証フォルダ、ODBC ドライバ、実行ユーザーは在庫更新と共用する（`docs/夜間在庫更新_サーバー導入手順.md` の手順 0〜5）。以下、在庫更新の手順書と同じ例の値で書く。

| 項目 | 例 |
|------|----|
| 配置先 | `D:\Tools\EC_Inventory` |
| 認証フォルダ | `D:\Tools\ec_inventory_secrets` |
| 実行ユーザー | `ドメイン\svc_ecinventory` |

## 0. 移行の日を決める

新しいツールで送り始める日（移行の日）を、今の担当者と決める（仕様の Open Questions の 5）。

**移行の日からは、DataConverter4Pandora の Amazon の出荷通知ボタンを使わない。** 両方で送ると、Amazon 上で荷物が二重になる（新しいツールは基幹の送り状 ID を、ファイル取り込みは別の番号を荷物の番号にするので、訂正として扱われない）。

移行の日より前に、手順 1〜5 を済ませておく。手順 6（タスク登録）は移行の日に行う。

## 1. 通信の確認

在庫更新で使っているものに加えて、新しく要る接続は無い。

| 接続先 | 用途 |
|--------|------|
| 販売管理の SQL Server | 送り状（`T940運送便伝票`）、受注、引当、発注の読み取り。SELECT だけ |
| `https://api.amazon.com` | Amazon の認証 |
| `https://sellingpartnerapi-fe.amazon.com` | 注文の読み取りと出荷通知 |
| `https://api.chatwork.com` | 結果の通知 |

## 2. 開発 PC で exe を作る

```
cd /d D:\development\Pandora_StockUpdateTool
py -3 tools\build_exe.py amazon_ship_confirm
```

`tools\build_exe.bat amazon_ship_confirm` でも同じである。最初にテストが流れ、失敗したときは exe を作らずに止まる。成功すると `dist\amazon_ship_confirm.exe` ができる（約 27MB）。引数を付けないと、在庫更新の `nightly_amazon.exe` を作る。

## 3. exe を置く

1. `dist\amazon_ship_confirm.exe` を配置先 `D:\Tools\EC_Inventory` にコピーする。
2. コピーした exe のプロパティで、「許可する」（ブロックの解除）があればチェックを入れる。

配置先は次の形になる。`settings.json` は在庫更新のものをそのまま使う。

```
D:\Tools\EC_Inventory\
  nightly_amazon.exe
  amazon_ship_confirm.exe
  settings.json
  output\
    ship_confirm\        （出荷通知の監査、送り済みの記録、ログ）
      sent.csv
      ship_audit_<日時>.csv
      logs\ship_<日時>.log
```

## 4. 認証ファイルと送り済みの記録を置く

1. 認証フォルダ `D:\Tools\ec_inventory_secrets` に `chatwork_ship.json`（出荷通知用の Chatwork の部屋）を置く。中身は開発 PC の認証フォルダにあるものと同じである。チャットやメールには貼らず、ファイルのまま移す。`sqlserver.json` と `amazon_spapi.json` は在庫更新と共用する。

| ファイル名 | 用途 |
|------------|------|
| `sqlserver.json` | 販売管理（在庫更新と共用） |
| `amazon_spapi.json` | Amazon（在庫更新と共用） |
| `chatwork_ship.json` | 出荷通知用の Chatwork の部屋（在庫更新の `chatwork.json` とは別） |

2. **送り済みの記録を移す。** 2026-11-25 に開発 PC から送った分の記録が、開発 PC の `D:\development\Pandora_StockUpdateTool\output\ship_confirm\sent.csv` にある。これをサーバーの `D:\Tools\EC_Inventory\output\ship_confirm\sent.csv` にコピーする（フォルダが無ければ作る）。移したあとは、開発 PC からは出荷通知を送らない（記録が2か所に分かれるため。手で試すときは `--dry-run` だけにする）。

記録を移し忘れても、二重には送らない（送った注文は Amazon 側で出荷済みになっているので、「Amazon側で出荷済み」として記録し直すだけである）。ただし、送った後に基幹で変わった送り状の通知が出なくなるので、移しておく。

## 5. 手で動かして確かめる

実行ユーザーでサーバーにログオンし、コマンドプロンプトで次を実行する。

```
cd /d D:\Tools\EC_Inventory
amazon_ship_confirm.exe --dry-run
echo %ERRORLEVEL%
```

1. 終了コードが 0 で終わる。直近7日の注文を Amazon から読むので、初回は10分ほどかかる（2回目からは、送り済みの送り状は読まない）。
2. 画面で次を確かめる。

| 表示 | 見ること |
|------|----------|
| `audit …` | 監査ファイルの場所が `D:\Tools\EC_Inventory\output\ship_confirm\` の下 |
| `送り状 N 件, 判定 N 件, 送れない N 件, 送る N 件, 記録だけ N 件, …` | 送る予定の件数。移行の前なら、ほとんどが「記録だけ」（Amazon 側で出荷済み） |
| `notice …` | Chatwork に送るはずだった文面（dry-run では投稿しない） |

3. 監査ファイル（`ship_audit_<日時>.csv`）の「扱い」が「送る」の行を、担当者に見てもらう。配送業者（`carrierCode`）と配送方法（`shippingMethod`）の列で、ネコポスが `Yamato` / `Nekopos` になっていることも見る。

dry-run なので、Amazon へは送っておらず、`sent.csv` も書いていない。失敗したときの見方は、在庫更新の手順書の手順 6 と同じである。

## 6. 移行の日にタスク スケジューラに登録する

1. 担当者が、その日の分を DataConverter4Pandora で取り込んでいないことを確かめる。
2. サーバーで、管理者のコマンドプロンプトから次を1行で実行する。`/RP *` にすると、実行ユーザーのパスワードを聞かれる。

```
schtasks /Create /TN "ECAmazonShipConfirm" /TR "\"D:\Tools\EC_Inventory\amazon_ship_confirm.exe\"" /SC WEEKLY /D MON,TUE,WED,THU,FRI,SAT /ST 13:00 /RU "ドメイン\svc_ecinventory" /RP * /RL LIMITED /F
```

3. タスク スケジューラの画面でこのタスクを開き、次を設定する。

| 場所 | 設定 |
|------|------|
| トリガー | 「新規」で、同じ曜日（月〜土）の 15:00 と 18:00 を足す。トリガーが 13:00、15:00、18:00 の3つになる |
| 全般 | 「ユーザーがログオンしているかどうかにかかわらず実行する」 |
| 設定 | 「タスクを停止するまでの時間」を 1 時間にする |
| 設定 | 「タスクが既に実行中の場合」は「新しいインスタンスを開始しない」 |

**引数を付けずに登録するので、このタスクは本当に出荷通知を送る。** 休業日の判定はしない（出荷が無ければ 0 件で終わるだけである）。

4. 予定時刻を待たずに確かめるときは、次を実行する。

```
schtasks /Run /TN "ECAmazonShipConfirm"
schtasks /Query /TN "ECAmazonShipConfirm" /V /FO LIST
```

| 前回の結果 | 意味 |
|------------|------|
| `0` | 送り終えた（Amazon がエラーにした送り状があっても、ほかを送り終えていれば 0） |
| `1` | 認証、基幹、通信の失敗、またはエラーが 20 件を超えて止まった。Chatwork に失敗の文章が届く。送れた分は `sent.csv` に残り、次の回は残りから送る |

## 7. 移行後の確認

最初の数日は、3回の実行ごとに次を見る。

| 見るもの | 確かめること |
|----------|--------------|
| Chatwork（出荷通知用の部屋） | 「出荷通知を送りました（注文 N 件、送り状 N 件）」と、送った送り状の CSV が届いている |
| セラーセントラル | CSV から数件を選び、出荷済み、追跡番号、配送業者（ネコポスは「ネコポス」）が出ている |
| 18:00 の回の Chatwork | 「本日の送信合計」。送らなかった送り状や、出荷日・送り状番号が空のままの送り状があれば、その CSV |
| `output\ship_confirm\logs\ship_<日時>.log` | `exit 0`。`start` だけで `exit` が無ければ、途中で強制終了された |

宅急便（`TA-Q-BIN`）、日本郵便（`Japan Post`）、西濃運輸（`Seino`）は、2026-11-25 時点でまだ送っていない。最初にこれらの送り状を送った回で、Amazon がエラーにしていないこと（Chatwork のエラーの投稿が無いこと）と、セラーセントラルの表示を確かめる。エラーになったときは、開発者に Chatwork の CSV を見せる（仕様の「運送便の対応」）。

## Chatwork の通知

| 通知 | いつ | すること |
|------|------|----------|
| 出荷通知を送りました（CSV 付き） | 送った回 | セラーセントラルと見比べる（最初の数日） |
| Amazon がエラーにした送り状（CSV 付き） | 送った回 | 理由を見て、セラーセントラルで入力するか、基幹を直す。直しても自動では送り直さない（基幹の送り状を直して更新時間が変わると、次の回にもう一度送る） |
| キャンセルされた注文の送り状（CSV 付き） | 見つかった回 | 送っていない。対応は不要か確かめる |
| 送った後に基幹で送り状が変わった（CSV 付き） | 見つかった回 | 自動では送り直していない。必要ならセラーセントラルで追跡番号を直す |
| 送らなかった送り状（CSV 付き） | 18:00 の回 | 注文番号の誤り（`a-` の後ろ）などを基幹で直す。直せば次の回に送る |
| 出荷日か送り状番号が空のまま1日以上（CSV 付き） | 18:00 の回 | 基幹に入力する |
| 失敗しました | 止まった回 | 理由を見る。認証や接続の問題なら開発者へ |

## ツールを直したとき（exe の入れ替え）

1. 開発 PC で手順 2 をやり直す。
2. サーバーでタスクが実行中でないことを確かめる（13:00、15:00、18:00 の直後を避ける）。
3. 配置先の `amazon_ship_confirm.exe` だけを置き換え、ブロックの解除をやり直す。前の exe は `amazon_ship_confirm_<日付>.exe` のように名前を変えて残す。
4. **`output\ship_confirm\sent.csv` は消さない。** 消すと送り済みが分からなくなる（二重には送らないが、送った後の変更が分からなくなる）。
5. 手順 5 の dry-run で確かめる。

## 元に戻すとき（DataConverter4Pandora の運用に戻す）

1. タスクを無効にする。消さない。

```
schtasks /Change /TN "ECAmazonShipConfirm" /DISABLE
```

2. 担当者が DataConverter4Pandora の出荷通知ボタンでの取り込みに戻る。**新しいツールですでに送った注文は、Amazon 側で出荷済みになっている。** その日のファイルに入っている注文のうち、新しいツールで送った分（Chatwork の CSV、または `sent.csv` の「送れた」の行）は、ファイルから消してから取り込む（荷物が二重になるおそれがある）。
3. 戻ったあとに新しいツールを再開するときは、手順 6 の 1 からやり直す。

## 引数と動き

**引数を付けずに起動すると、Amazon へ出荷通知を送る。** 手で試すときは、必ず `--dry-run` を付ける。

| 起動のしかた | 動き |
|--------------|------|
| `amazon_ship_confirm.exe --dry-run` | 送らない。記録しない。Chatwork にも投稿しない（文面を画面に出し、CSV を `output\ship_confirm\preview\` に保存する） |
| `amazon_ship_confirm.exe` | まだ送っていない送り状（直近7日）を送る |
| `amazon_ship_confirm.exe --order 250-1234567-1234567` | 指定した1注文だけを送る。`--dry-run` と一緒に付けられる |

## 運用メモ

- `output\ship_confirm\` には、回ごとに監査ファイルとログが増える。古いものは期間を決めて手で消す。`sent.csv` は消さない。
- 送り状は、基幹で入れ直すと ID が変わる。送った後の入れ直しで送り状番号か運送便が変わったときは、「送った後に変更」として一度だけ通知が届く。
- 実行時刻や回数、対象の得意先を変えるときは、仕様の「Ask first」に当たるので、先に仕様を直す。
