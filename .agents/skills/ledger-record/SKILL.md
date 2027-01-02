---
name: ledger-record
description: 人間が確認した注文・約定・資金の事実をdraftで確認し、台帳へ記録する。
---

# Ledger Record

確認済み事実をapplication DBへ追記し、cash・予約・保有をreplayする。銘柄評価から採用・注文・約定を推測せず、broker残高を自動取得/推定/完全照合しない。価格はmarketで読み台帳に複製しない。

`APP_DB` には、[application手順](../../../jobs/OPERATIONS.md#application-db-を反映する)で準備した作業用DBのパスを指定する。

## 事実からdraftを作る

| 報告 | 入口 |
| --- | --- |
| 買付注文・約定 | `portfolio broker-fact-draft` |
| 売付の未約定注文 | `portfolio broker-fact-draft`（`--status open --side sell` と `--decision-reference` を指定。`--direct-fact` は買付専用） |
| 売却・部分売却の約定 | `portfolio sell-execution-draft` |
| 確認済み分割・併合 | `portfolio share-conversion-draft` |
| 入出金・income・費用・確定税 | `portfolio event-draft` |
| 人間のwarning受容・税の見積り | `portfolio override-draft`・`portfolio meta-draft` |

初回残高/既存保有のbootstrap CLIは未提供で、通常入金/約定として再登録しない。業種等の既知入力は既存sourceで確認する。

### 事実と再送

eventはappend-onlyで、遅延報告でも既存ID/同時刻順を変えない。日付由来のoccurred_atは順序キーで実時刻でない。実時刻が分かる場合だけ`--occurred-at`を使い、時刻/期限を記帳の前提にしない。「今週中」/route等の原文から期限/実約定市場を推定しない。

約定は報告の日付・銘柄・数量・単価を使う。この台帳が扱う約定単価は円建てのみ。銘柄コードから市場や通貨を推定せず、米ドル建ての単価を円として転記したり、独自に円換算して記帳したりしない。IDなしの同日同内容は再送とし、別約定との区別がつかない場合だけ確認する。broker execution ID（注文内のみ一意なら注文IDとの組）で識別し、注文ID単独/推定時刻を使わない。同ID同内容は予約消滅後もno-change、異内容は拒否する。

`broker-fact-draft`は、IDなしで記帳済みの約定と注文・内容が一致し、発生時点が重なる場合、新しいIDを添えてもdraftを作らない。実時刻同士は同じ瞬間、どちらかが報告日だけならJST同日を照合する。注文・参照を指定しない直接買付でも、既存の手入力約定に一致すれば保留する。再送は元のID指定（なしを含む）と注文・参照を保つ。約定IDなしの報告で日付のみと実時刻を切り替えても、同じ注文・参照・取引条件で既知の発生時点が重なる買付・売却は別約定にしない。別約定かはbroker明細で確認し、区別できなければ時刻やIDを変えて通さない。

買付は、本人が確認した注文・約定の事実を直接記帳する。銘柄評価の作成やIDは必要ない。

```bash
uv run baibai-engine portfolio broker-fact-draft --db "${APP_DB:?}" \
  --direct-fact --status open \
  --ticker "${TICKER:?}" --quantity "${QTY:?}" --price-guard-yen "${GUARD:?}" \
  --occurred-on "${ASOF:?}" --sector "${SECTOR:?}" --out "${DRAFT:?}"
```

買付の続報や再送には初回の `manual-fact` 参照を引き継ぎ、同じ注文・予約に結び付ける。

売予約の約定を記帳する例。注文の明細と台帳を照合し、対応する `reservation_id` を指定する。未約定分が残る予約は `portfolio ledger --db "${APP_DB:?}"` の `active_reservations` で確認できる。銘柄だけで注文を選ばず、部分約定や全約定後の再送にも元の予約IDを使う。

```bash
uv run baibai-engine portfolio sell-execution-draft --db "${APP_DB:?}" \
  --reservation-id "${RESERVATION_ID:?}" \
  --ticker "${TICKER:?}" --quantity "${QTY:?}" --price-yen "${PRICE:?}" \
  --occurred-on "${ASOF:?}" --execution-id "${BROKER_EXECUTION_ID:?}" --out "${DRAFT:?}"
```

この例では予約の参照を引き継ぐので、`--decision-reference` は省略できる。予約とは別の売却なら `--reservation-id` を省く。既存の予約の残数は減らない。

売却の`--execution-id`は初回記帳からbrokerの約定IDを使う。売予約の部分約定をすでに一方のコマンドで記帳した場合、もう一方から同じ明細を別約定として足さない。IDなしで記帳済みの同条件の売却を、後からIDや費用・税・参照の違いだけで別約定として追加しない。片方が日付のみなら日本時間の同日を照合し、明細で区別できない報告は保留する。

<a id="human-result-semantics"></a>
### 予約・約定・cash

買予約は未予約cash、売予約は保有数量を拘束し、partial fill後は残注文を保つ。見込代金/未約定数量でcash/lotを変えず、取消/失効は人間確認のreleaseで解放する。期限は排他的で、注文時刻（時刻不明なら日本時間の注文日初）より後である必要がある。失効の正確な時刻は不要だが、記録済みの期限を迎える前に失効したとは報告できない。期限到来だけでも解放しない。新しい約定は、記録済みの排他的期限より前の発生時点（日付のみなら最終有効日まで）に限って同じ予約へ結び付ける。遅延報告の時刻や既存の確定約定はこの判定で変更しない。

注文未登録の直接約定も記帳でき、架空の発注時刻/注文を補わない。拘束株なら対応注文または取消事実を確認する。

売買/incomeはgross、費用/確認税は別event。売却cashは約定時に計上するがavailable cashは未予約現金で、受渡済み資金/broker発注可能額ではない。FIFO実現gross損益は開始から通算し、全売却/買直しでリセットしたりcashへ再加算したりしない。

予定入金/未報告取引は加算しない。注文・約定・取消、入出金・配当・費用・税は実際の発生後に記帳する。draft作成・適用時とも、時刻が分かる事実はその瞬間以後、日付だけなら日本時間の当日以後に受け付ける。明示費用0は記録できるが、eventなしは費用/税ゼロの確認でない。推定exit taxは表示だけでcash/confirmed taxと分ける。税の見積り設定の記録時刻・warning受容の承認時刻も実際の時刻以下とし、承認の有効期限は未来でもよい。

## 確認と反映

`DRAFT` には今回の報告専用の未使用パスを指定する。確認するのは報告された取引と台帳の整合だけで、銘柄の割安評価や市場データの更新は記帳の前提にしない。

- `draft_created`：`output` があれば `DRAFT` と同じパスか確かめる。人間が草案と現金・予約・保有の差分を確認してから、`portfolio apply-draft "${DRAFT:?}" --db "${APP_DB:?}" --confirmed` で適用する。草案の作成後に台帳が変わったら作り直して再確認し、矛盾があれば書き込まない。
- `no_change`：指定した作業DBに記帳済み。草案を適用しない。

`applied` と `no_change` で確認できるのは作業DBの状態まで。本番反映も依頼された場合は上記の手順に従う。反映の成否が不明なら正本を読み戻し、Appに反映済みなら再送せず[表示更新](../../../jobs/OPERATIONS.md#web-serving)の状況を確認する。

未作成/未登録と破損を分け、不正storeを空保有にしない。現在条件で過去取引を変えず、必要なら[ローカルcheckpointを確認する](../../../jobs/OPERATIONS.md#inspect-local-application-db)。

## 時価と権利basis

raw closeと保有episodeの数量basisを合わせ、[価格source](../../../engine/src/baibai_engine/portfolio/holdings/market_observations.py)を守る。日次終値に架空時刻を付けず立会終了による利用可否と観測日を分ける。価格調整から株数/rights行使を推測しない。終値日後も評価日までの受領済みactionを確認する。新しい買付・一部売却があっても市場全体の終値がまだ確定・受領されていなければ、最新の保存済み終値を使う。確定済み区間の途中行の欠測や受領済みの株数変更は引き続き未解決とする。休場/未到着から変更を作らず未解決数量を自動換算しない。

円未満の時価は保有評価・成績の算術に残し、円単位の出力だけ四捨五入する。合計は個別額を丸める前に求める。実約定・予約・cashの金額は丸めて整合させない。

quote不足/古さ/権利未解決は該当時価を未評価とし、cash・予約・数量・原価を保つ。全保有を評価できなければNAV/集中比率を作らず、cash-only/旧台帳価格で埋めない。再評価でledger_as_ofを進めない。

保有中の受領済み分割/併合等は、記帳上の全売却や買直しでも解決したとみなさない。[売却単位の照合](../../../engine/src/baibai_engine/portfolio/holdings/valuation.py)はCLIとDashboardで共通。部分売却でも原価単位が未確定なら、その約定の価格・数量は保ち、対応買付・損益と通算実現損益は未評価にする。照合済みの別の売却はそのまま示す。全売却後の数量も未確定ならCLIは資本評価を拒否し、Dashboardは事実を残してNAVを未評価にする。個別銘柄の割安評価は止めない。通常の現金のみ・全売却や価格欠測を一律停止する制約ではない。確認済み数量変更は下記のdraftで記帳する。原本係数から自動補正したり架空の売買/入出金で調整したりしない。

<a id="confirmed-share-conversions"></a>
## 確認済み分割・併合

`share-conversion-draft`へaction ID・銘柄・新株/旧株の比率・直前/直後数量・市場単位の基準日・確認日時・出典を渡す。基準日は新しい株数/株価単位で取引する日で、法的効力日と同一とは推測しない。基準日当日の取引より先に再生し、後日報告でも旧eventのID・同時刻順・物理append順を変えない。確認時計を実際の取引時計には使わない。予定の分割や未来の確認日時は、確認済みの事実としてdraft・適用しない。

数量だけを強制上書きせず、原価・FIFO順・当初買付の参照を持ち越す。株数変更そのものはcash・実現損益・税を動かさない。3分割等の部分売却原価は累積比例額を円単位で切捨て、最後の売却へ残額を配賦するため、約定を分けても総原価は同じ。確認済み株数変更の連続保有中に後取得したロットの部分売却にも同じ按分を使う。これはrepositoryのgross分析原価で、税務取得単価やNISA判定ではない。株数変更を確認した連続保有中は、変更時の買付ロットを消費し終えた後も本人確認済みの単元未満売却を記帳できる。全売却後の新規保有には引き継がず、記帳は注文の適否判定ではない。

合計実保有が整数株となる分割/併合だけを扱う。同じactionの同内容再送はno-change、異内容や同銘柄同日への別action IDは保留する。端株精算・金銭交付・誤記訂正、基準日を跨ぐ同銘柄の未解決注文には対応せず、取消や注文条件変更を推測しない。確認済みの注文取消は従来のreleaseで記帳する。

受領済みactionと基準日・種別・比率が一致した分だけ数量basisを解決する。別action・粗い係数で照合不能・価格/calendar欠測は未評価のまま残す。確認済みeventより前のraw quoteを新数量に掛けない。
