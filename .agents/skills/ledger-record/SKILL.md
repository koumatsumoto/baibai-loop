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

`broker-fact-draft`は、IDなしで記帳済みの約定と注文・内容が一致し、発生時点が重なる場合、新しいIDを添えてもdraftを作らない。実時刻同士は同じ瞬間、どちらかが報告日だけならJST同日を照合する。注文・参照を指定しない直接買付でも、既存の手入力約定に一致すれば保留する。再送は元のID指定（なしを含む）と注文・参照を保つ。別約定かはbroker明細で確認し、区別できなければ時刻やIDを変えて通さない。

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

買予約は未予約cash、売予約は保有数量を拘束し、partial fill後は残注文を保つ。見込代金/未約定数量でcash/lotを変えず、取消/失効は人間確認のreleaseで解放する。失効の正確な時刻は不要だが、記録済みの期限を迎える前に失効したとは報告できない。期限到来だけでも解放しない。

注文未登録の直接約定も記帳でき、架空の発注時刻/注文を補わない。拘束株なら対応注文または取消事実を確認する。

売買/incomeはgross、費用/確認税は別event。売却cashは約定時に計上するがavailable cashは未予約現金で、受渡済み資金/broker発注可能額ではない。FIFO実現gross損益は開始から通算し、全売却/買直しでリセットしたりcashへ再加算したりしない。

予定入金/未報告取引は加算しない。注文・約定・取消、入出金・配当・費用・税は実際の発生後に記帳する。draft作成・適用時とも、時刻が分かる事実はその瞬間以後、日付だけなら日本時間の当日以後に受け付ける。明示費用0は記録できるが、eventなしは費用/税ゼロの確認でない。推定exit taxは表示だけでcash/confirmed taxと分ける。

## 確認と反映

`DRAFT` には今回の報告専用の未使用パスを指定する。確認するのは報告された取引と台帳の整合だけで、銘柄の割安評価や市場データの更新は記帳の前提にしない。

- `draft_created`：`output` があれば `DRAFT` と同じパスか確かめる。人間が草案と現金・予約・保有の差分を確認してから、`portfolio apply-draft "${DRAFT:?}" --db "${APP_DB:?}" --confirmed` で適用する。草案の作成後に台帳が変わったら作り直して再確認し、矛盾があれば書き込まない。
- `no_change`：指定した作業DBに記帳済み。草案を適用しない。

`applied` と `no_change` で確認できるのは作業DBの状態まで。本番反映も依頼された場合は上記の手順に従う。反映の成否が不明なら正本を読み戻し、Appに反映済みなら再送せず[表示更新](../../../jobs/OPERATIONS.md#web-serving)の状況を確認する。

未作成/未登録と破損を分け、不正storeを空保有にしない。現在条件で過去取引を変えず、必要なら[ローカルcheckpointを確認する](../../../jobs/OPERATIONS.md#inspect-local-application-db)。

## 時価と権利basis

raw closeと保有episodeの数量basisを合わせ、[価格source](../../../engine/src/baibai_engine/portfolio/holdings/market_observations.py)を守る。日次終値に架空時刻を付けず立会終了による利用可否と観測日を分ける。価格調整から株数/rights行使を推測しない。終値日後も評価日までの受領済みactionを確認する。当日bar不在でも既知分割は扱うが、休場/未到着から変更を作らず未解決数量を自動換算しない。

円未満の時価は保有評価・成績の算術に残し、円単位の出力だけ四捨五入する。合計は個別額を丸める前に求める。実約定・予約・cashの金額は丸めて整合させない。

quote不足/古さ/権利未解決は該当時価を未評価とし、cash・予約・数量・原価を保つ。全保有を評価できなければNAV/集中比率を作らず、cash-only/旧台帳価格で埋めない。再評価でledger_as_ofを進めない。

保有中の受領済み分割/併合等は、記帳上の全売却や買直しでも解決したとみなさない。該当時は保有評価とDashboardのNAV/実現損益を未評価にする。個別銘柄の割安評価は止めない。これは通常の現金のみ・全売却や価格欠測を一律停止する制約ではない。確認済み数量変更は下記のdraftで記帳する。原本係数から自動補正したり架空の売買/入出金で調整したりしない。

<a id="confirmed-share-conversions"></a>
## 確認済み分割・併合

`share-conversion-draft`へaction ID・銘柄・新株/旧株の比率・直前/直後数量・市場単位の基準日・確認日時・出典を渡す。基準日は新しい株数/株価単位で取引する日で、法的効力日と同一とは推測しない。基準日当日の取引より先に再生し、後日報告でも旧eventのID・同時刻順・物理append順を変えない。確認時計を実際の取引時計には使わない。予定の分割や未来の確認日時は、確認済みの事実としてdraft・適用しない。

数量だけを強制上書きせず、原価・FIFO順・当初買付の参照を持ち越す。株数変更そのものはcash・実現損益・税を動かさない。3分割等の部分売却原価は累積比例額を円単位で切捨て、最後の売却へ残額を配賦するため、約定を分けても総原価は同じ。これはrepositoryのgross分析原価で、税務取得単価やNISA判定ではない。変更後の確認済み単元未満売却は記帳できるが、実際の記帳は注文の適否判定ではない。

合計実保有が整数株となる分割/併合だけを扱う。同じactionの同内容再送はno-change、異内容や同銘柄同日への別action IDは保留する。端株精算・金銭交付・誤記訂正、基準日を跨ぐ同銘柄の未解決注文には対応せず、取消や注文条件変更を推測しない。確認済みの注文取消は従来のreleaseで記帳する。

受領済みactionと基準日・種別・比率が一致した分だけ数量basisを解決する。別action・粗い係数で照合不能・価格/calendar欠測は未評価のまま残す。確認済みeventより前のraw quoteを新数量に掛けない。確定済みの実績を遡って書き換えず、再計測した実績に反映する。

<a id="historical-outcome"></a>
## Historical Outcome

JPX営業日closeごとに全資産をreplayする。入出金だけexternal flow、売買/予約/income/費用/税は内部event。記録済み費用/税だけを反映し、resolvedでも未報告分の不存在を保証しない。

開始日closeから終了日closeを測り、開始NAVのeventを期間flowへ重ねない。非営業日eventは次営業日BODへ繰り越す。開始前分割/全売却日のactionも含むepisodeを確認するが、購入当日actionを過去保有の変更にしない。calendar・価格・basisは同じSQLite snapshotを使う。取得coverageが完了でも、休場日を含むcalendar行に欠落があれば計測せず、次の観測日へflowを繰り延べない。失効の本人報告は終了closeまでに失効した注文だけで要求し、後の注文/失効で過去実績や同内容再送を止めない。

日付だけの報告の順序キーは、引け前後を判定する時計にしない。同日引け後の注文に結び付いた約定や取消、同日引け後の確定期限を迎えた失効は、引け時点に含めない。取消の時刻を期限から推測しない。同じ売却draftの費用・税は約定と同じ断面に置く。

開始前に全売却と記帳されても、保有中に受領済みの株数変更が未解決ならcash-onlyの実績にしない。この確認だけのために過去全期間の株価を要求せず、計測終了後の取引は持ち込まない。

価格/権利/分母不足や不正NAVは補完せずunresolved。確認済み損失/費用で正の資本が0になった場合は-100%の実績で、欠測でない。

primary benchmarkは同期間のJPX TOPIX gross total return。ETF price-onlyを代用せず、portfolioとの税/費用差を示す。売却済み銘柄/勝率だけで成果を測らない。

依頼時に確認したbenchmarkを[BenchmarkObservation](../../../engine/src/baibai_engine/machine_analysis/observations/prices/benchmark_observation.py) YAMLへ記す。期間/horizon・公表/受領時計・公式sourceを揃え、年率の要否/整合は同契約に従う。[fixture](../../../tests/fixtures/benchmark-observation/topix-1y.yaml)は形式例で実績へ流用しない。

```bash
uv run baibai-engine portfolio outcome --db "${APP_DB:?}" \
  --sqlite stores/market/market.sqlite --benchmark-observation "${BENCHMARK_YAML:?}" \
  --out "${NEW_OUTCOME_YAML:?}"
```

終了コード0でも、出力が `status: unresolved` なら実績は保存されない。`status: resolved` と `outcome_id` が保存の確認になる。`--out`は任意exportで既存pathを上書きしない。export失敗はDB保存の取消ではない。過去IDを現在値/新形式で書換えず、遅延報告等で再計測するなら`--outcome-id <NEW_OUTCOME_ID>`、同内容再送なら同じIDを使う。

保存後のexportだけが失敗した場合は終了code 2のまま、stdoutの`saved_output_failed`に保存IDとpayload SHAを返す。台帳・市場・benchmarkで再計算せず、保存した結果を新規pathへ出す。SHAは保存JSON本文のbytesの照合用で、YAMLファイルのSHAではない。

```bash
uv run baibai-engine portfolio outcome-get "${SAVED_ID:?}" --db "${APP_DB:?}" \
  --sha256 "${PAYLOAD_SHA256:?}" --out "${NEW_OUTCOME_YAML:?}"
```
