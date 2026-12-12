# 米国株のリサーチ：原本から一株の見返りを評価する

米国株は株式クラス・現地立会・無調整の価格・出典をそろえ、USD建ての一株の見返りを評価する。口座や保有状況は入力ではない。[日米共通の手順](../../jobs/OPERATIONS.md#reviewed-opportunities)で独立査読、保存、配信先からの読戻しを行う。

[日次の取得・再開とRunsへの採用](../../jobs/OPERATIONS.md#米国株の日次入力)は運用手順、[価格・履歴の採用基準](model-observations.md#us-current-price-policy)はモデル仕様を参照する。価格が未確定でも、発行体・対象期・公表時点を確かめたSEC原本から調査を始められる。

米国個別の調査メモは手元で価格・原典を比較する資料で、保存しても公開されない。新しい日米共通のレポートには [査読済みの銘柄評価](../../jobs/OPERATIONS.md#reviewed-opportunities) を使う。私有メモを先に作る必要はない。

まず保存済みの原本を読み、不足する資料だけを[手動で取得する](#手動で原本を用意するとき)。`retained-close` と `sec-filing` は提供元に再照会せず、[認可済みの設定](../../jobs/OPERATIONS.md#actions-write-boundary)で非公開のR2（`baibai-stores`）に接続する。`uv --offline` が止めるのは依存の取得だけ。R2に接続できなければ、原本の有無は分からない。

## Alpaca SIPの日足終値で比較する

通常の比較基準は引け後に受領した **Alpaca SIPの無調整日足終値（USD/株）**。まず[取引暦](#暦だけが足りない場合)から、評価の締切時点に最後に引けたNY立会を決める。短縮日も実際の引けに従い、対象の株式クラスと受領の完了を確認する。取得に使った一覧の版は終値の証拠にしない。出来高ゼロの足は採用しない。[取引所の公式終値](#nasdaqの公式終値を固定受領から読む)・最終約定・注文値・分割調整済み日足とは別。別日、別の株式クラス、IEXで補完しない。IEX診断の翌日受領条件は適用しない。

**通常の日次でL1に保存済みなら、日足を取り直さない。** `uv run --offline python -m tools.experiments.us_research_report retained-close --session "$SESSION" --instrument-id "$INSTRUMENT_ID" --venue "$VENUE" --ticker "$TICKER" --cutoff "$CUTOFF"` で同じ株式・市場・立会の原本を読む。このコマンドは指定日が最新かを判定しない。返った `price_usd` を評価の `quote_price`、`session_et` を `quote_date` に対応させ、出典を `evidence` に記す。
出来高ゼロや原稿締切後に受領した足は比較に使わない。

## SECの原本と市場の材料を照合する

SECのCIKと最新の提出表紙で発行体・上場市場・普通株クラスを確認する。過去の取扱銘柄一覧は突合しない。

公開原稿の `primary_mic` は約定場所ではなく主上場市場を指す。固定した米国の選抜行、または銘柄指定時に発行体・取引所の原典で確認した値を使い、出典を `evidence` に記す。査読者は同じティッカー・株式クラスの上場先か確かめる。確かめられなければ省略し、配信時に補わない。

当期の開示、比較期、普通株主の取得権を調べる。同じ現地通貨・期間で条件別の一株価値、買い手が受け取れる分配、損失幅を比較し、重要な反証と未確認の仮定を記す。

報告通貨が米ドルと異なる場合は、原通貨1単位当たりの米ドル額と換算時点を示す。将来も同じ為替を使うなら仮定と明記する。米国預託株式（ADS）は普通株の自動選抜には含めない。銘柄指定で調べる場合は、一口が表す原株数を原典で確認し、価値と分配を終値と同じ米ドル／口にそろえる。既に米ドル／口なら再換算せず、換算根拠がなければ一口価値は未算出とする。

宣言済みで新規買い手が受け取れる分配と、未宣言の仮定分を分ける。未宣言分を含めると結論が変わる場合は、それだけを除いた場合も比較する。[条件付き価値](stock-assessment.md#scenario-arithmetic)を参照。
[同業比較](stock-assessment.md#peer-valuation)と[一時損益の検証](stock-assessment.md#earnings-sensitivity)では、対象と原典、期間・定義の一致を確認する。
倍率が結論を左右する場合は、[評価モデルと期間](stock-assessment.md#valuation-model-choice)に従い、期末の利益や簿価、分配とその取得権、評価期間末をそろえ、倍率だけを変えて同額の米ドル現金との差を比べる。起点の倍率を据え置くなら、分母の定義、実績・予想の別、対象期間の取り方と長さをそろえる。そろわない場合は、起点の倍率とは呼ばず、基本ケースなどで仮定した倍率を固定した試算と明記する。公開評価では比較結果を `rationale` に示す。最も強い反証なら `countercase` に記す。
買戻しや株式発行が一株価値を左右する場合は、[CFと終期資本](stock-assessment.md#capital-bridge)に従う。承認枠と実行を分け、同じ期間の実際の支出・調達額と普通株数の増減を原典で照合する。公開評価では出典を `evidence` に、現金と株数を終価にどう反映したかを `rationale` に記す。保有を続ける株主への分配に買戻し額を加えない。
集中が採否を左右する場合は、[事業集中の比較](stock-assessment.md#business-concentration)に従う。

CompanyFactsの反映を待たず、受領済みの10-Q・10-Kとその訂正のうち、指定した1件の本文を新しい私有ファイルに取り出す。

   ```bash
   uv run --offline python -m tools.experiments.us_research_report sec-filing \
     --cik "$CIK" --accession "$ACCESSION" --period-end "$PERIOD_END" \
     --cutoff "$CUTOFF" --output "$PRIVATE_FILING_JSON"
   ```

提出番号・期末をSubmissionsと提出索引で照合し、原文で対象クラス・会計期間を確認する。`received_at` はシステムの受領時刻であって、今回の実読時刻ではない。

[個別SEC取得](../../jobs/OPERATIONS.md#米国株の日次入力)は、XNAS・XNYSの銘柄で最新決算期の対象書類が未保存のときに使う。提出番号は指定できない。過去の決算期の報告書、8-Kの添付資料、年次報告書の訂正（10-K/A）など対象外の資料が不足していれば、SECや発行体の原典を直接調べる。未取得を未公表とみなさない。

財務を起点に調べるときは、財務選抜のある発行分で `selection-context --market US` の `--discovery-question earning_power`（利益の伸び）か `--discovery-question operating_recovery`（営業の回復）を選ぶ。問いを省いた一覧は保存順で、先頭が割安順や調査の優先順を示すわけではない。

`universe` は保存済みの全対象、`input_gap` はテクニカル・成長・回復の判定に必要な材料が不足した対象を返す。当日価格のある普通株で成長の選抜条件を満たさなくても、引けまでの開示で前年の同じ四半期に比べて営業利益と利益率がともに改善していれば、回復の手がかりになる。発行体全体の同日株式時価が未確認なら改善幅を時価で測れないが、持続性を調べる価値があれば銘柄指定の評価で進む。点検結果だけを正式な選抜や割安の根拠にしない。引け後の開示は、評価時刻までに確認できれば価格に依存しない成長判定には使える。

`matched_count` は指定した問いの調査候補数（省略時は全候補）、`financial_candidate_count` は選抜全体の財務経路の候補数。`financial_input_unresolved_count` は、成長か営業回復の入力が不足する銘柄数で、テクニカルだけの不足は数えない。`input_gap` の `subject_count` には候補も含まれる。いずれも、買付や見送りの件数ではない。

財務選抜を含む発行分では、同じ点検結果の `financial_coverage` に全対象の集計を出す。財務モデルの保存有無、成長判定の状態、判定材料の不足理由をモデルの有無別に確認できる。回復経路の不足は別集計とし、理由は一銘柄に複数付くことがある。モデルが保存済みでも、原本や比較期間が揃っているとは限らない。
## 手動で原本を用意するとき

Alpacaから手動で取得するときは、同じシェルにexportした `APCA_API_KEY_ID` / `APCA_API_SECRET_KEY` を使う。[認可済みの設定を読み込む手順](../../jobs/OPERATIONS.md#actions-write-boundary)に従い、同じAlpaca Paper口座でTrading CalendarとSIP Market Dataそれぞれの利用権を確認する。鍵・認証ヘッダー・原本はコミット、共有ログ、公開artifactに入れない。取得・保持・第三者配信は別の用途であり、認証Webであることだけで配信できるわけではない。[Alpacaの配信方針](https://alpaca.markets/support/redistribute-alpaca-api)

### Alpaca Assetsを調査母集団にする

Alpacaのactive US equity全件受領を起点にする。価格に使う現行US区画は、対応する上場市場・ティッカーが一意でSIP要求できる行の射影。OTC（別feed）や未対応市場・記号・重複を、対象内の日足欠測と分ける。楽天の取扱、価格の有無、商品種別、注文可否で母集団を作り直さない。現行一覧にあるAlpaca UUID・上場市場・ティッカーは現在の対象を記述する。過去の日足にUUIDを付与する根拠にしない。発行体（CIK）や株式クラスは別に確認する。

```bash
uv run --offline --no-sync python -m baibai_jobs.integration.source_handoff acquire \
  --source alpaca-us-assets --directory "${PRIVATE_ASSETS:?新しい私有ディレクトリを指定}"
```

取得済みの現行一覧を引き継ぐ場合は `--current-listing-master "${CURRENT_LISTING_MASTER:?}"` を追加する。指定した一覧のJP区画はそのまま残る。初回に旧一覧を探す必要はない。未使用の私有ディレクトリに `assets.json`（全件原本）、`listing-master.json`（現行射影）、`result.json`（集計・実受領時刻とハッシュ）を出す。これだけでは定期実行、DB保存、配信をしない。価格取得では現行の要求記号をそのまま使う。改名前の別記号の足をつながず、一覧の初回受領時刻で同じ記号の履歴を切らない。

### 現行対象の日足を作業用に取得する

同じ銘柄・直近完了立会の保存済みL1か受領原本を優先する。XNAS・XNYSの一銘柄の終値だけが足りない場合は、[一銘柄用の `sip-close-proof`](../../jobs/OPERATIONS.md#本番の米国株調査に必要な原本だけを取得する)を使う。`research_request` には私有の依頼のSHA-256を渡し、原稿には実行ステータスではなく受領した暦・日足の原本を使う。他の市場は[通常の日次入力](../../jobs/OPERATIONS.md#米国株の日次入力)の保存済みL1か `result.json` 付きの原本を使う。[暦だけが足りない場合](#暦だけが足りない場合)は日足を取り直さない。以下は対象全体を取得するCLIで、一銘柄の欠測を理由に再実行しない。

```bash
uv run --offline --no-sync python -m baibai_jobs.integration.source_handoff acquire \
  --source alpaca-us-daily --current-listing-master "$CURRENT_LISTING_MASTER" \
  --asof "$NY_PRICE_SESSION" --directory "$PRIVATE_DAILY"
```

`--asof` は銘柄一覧の版の日付ではなく、暦で確かめた価格の立会日。現在の比較では直近完了立会を使う。受領した `result.json`・`calendar.json`・元の応答・`batch-*/capture.json` は私有ディレクトリに残す。全体が揃わなければ終了は非0。受領済みの対象バッチ、欠測・未確認、全件の受入を分ける。

取得したresultと、その銘柄を含む捕捉済みの応答から、同じ株式・立会の無調整終値を確認する。銘柄一覧やIEXをSIP終値の代用にしない。

### 暦だけが足りない場合

必要な日付を含む暦の受領が手元にあれば、そのまま使う。なければ、原稿の情報締切を決める前に、Alpaca Paperの鍵を設定した環境で次を実行する。NY当日までの暦だけを新規の私有ファイルに保存し、日足・銘柄一覧・R2にはアクセスしない。

```bash
uv run --offline --no-sync python -m tools.experiments.us_research_report calendar-proof \
  --output "$CALENDAR_PROOF"
```

既に締めた評価時点に後日取得した暦を遡及させない。

### 米国株テクニカルを隔離して計算する

取得済みのpacketを同じ銘柄一覧で計算し直すだけなら、次の読取だけでよい。Alpacaには接続しない。

```bash
uv run --offline --no-sync python -m tools.experiments.us_technical_check \
  --packet "${PRIVATE_TECHNICAL:?取得済みのpacketを指定}" --current-listing-master "${CURRENT_LISTING_MASTER:?取得時と同じ一覧を指定}"
```

必要な対象・立会日のpacketがない場合だけ、新しい保存先を指定して取得する。成功したら、そのpacketと同じ一覧で上の読取を実行する。

```bash
uv run --offline --no-sync python -m baibai_jobs.integration.source_handoff acquire \
  --source alpaca-us-technical --current-listing-master "${CURRENT_LISTING_MASTER:?固定した一覧を指定}" \
  --directory "${PRIVATE_TECHNICAL:?未使用の私有ディレクトリを指定}"
```

手動で固定した分割調整済みのSIP系列は直近完了NY立会まで最大253立会を対象にできる。読む側は通信しない。全ページの受領が確定しないと採用しない。受領済みの一部に最新足がない場合は `missing_current` としてモデル・探索を保留し、取得できた銘柄は計算する。全銘柄で当日の足が欠けると、取得側が `no_current_prices` を返し、再読用のファイルは残さない。履歴が足りない個別指標は未算出。個社の株価だけで使える探索条件を試し、日本株の指数・円売買代金の条件や順位を流用しない。この隔離試験はDB/R2への書込や選抜の発行をしない。

1銘柄の試行では、現行一覧を変えずに取得・再読へ同じ `--technical-sample MIC=UUID` を渡し、`trial_complete` / `trial_admitted` を確認する。この結果は試行に限り、通常の日次入力には昇格させない。別の記号・分割基準の足はつながない。

<a id="us-iex-live-acceptance"></a>
## Alpaca Paperの実接続を確認する

手動画面を空欄のまま起動すると、既定の `assets` でAlpaca Paperの現行銘柄一覧を読み、件数だけを出す。価格は照会せず、原本・R2・App・Webを更新しない。Alpacaの鍵はGitHub ActionsのSecretsに登録し、引数には渡さない。起動する端末では[Actions用の認証](../../jobs/OPERATIONS.md#actions-write-boundary)を使う。

```bash
GH_TOKEN="${GH_ACTIONS_TOKEN:?}" gh workflow run us-iex-acceptance.yml --repo koumatsumoto/baibai-loop --ref main --json <<<'{}'
```

価格の接続確認では、NY立会日を明示して `feed=iex` か `feed=sip` を選ぶ。日付だけを渡すと、銘柄一覧の確認に切り替わらずエラーになる。IEXは[IEX暦](https://www.iex.io/resources/trading/trading-hours-holidays)で対象日を確認し、NY翌日以降。SIPはそのNY立会日の19:15以降に実施するサンプル診断。次はSIPの例。IEXを確認する場合は `feed=sip` を `feed=iex` に替えて1回だけ起動する。

```bash
GH_TOKEN="${GH_ACTIONS_TOKEN:?}" gh workflow run us-iex-acceptance.yml --repo koumatsumoto/baibai-loop --ref main \
  -f feed=sip -f "expected_date=${NY_PRICE_SESSION:?NY立会日をYYYY-MM-DDで指定}"
```

IEX（AAPL・GOOG・GOOGL・NVDA）とSIP（NVDA・KO）は、それぞれ指定日のサンプルだけを確認する。全銘柄の価格、保管・配信、SECや査読済み銘柄評価の公開を示すものではない。

## 最新のIEX観測だけを確認する

```bash
uv run --offline python -m tools.experiments.us_research_mvp --bundle "$MANIFEST" \
  --accept-iex-session "$NY_PRICE_SESSION"
```

固定束の各銘柄で、締切まで、かつ対象立会のNY翌日以降に受領した最新IEX観測が指定日に揃えば終了0。不備・欠落・日違いは1、引数やmanifest不正は2。当日受領を後日に読み直しても採用しない。このモードはSECや調査候補を判定しない。

## 許可済みの実受領を束ねる

IEX＋SECは固定原本の診断と調査の下調べに限る。`uv run --offline python -m tools.experiments.us_research_mvp` は合成例、`--bundle "$MANIFEST"` は私有の原本束を読み、`research_candidate` / `hold_for_evidence` を返す。どちらも調査を続けるための状態で、割安かどうかの結論ではない。査読済みの評価は[日米共通の手順](../../jobs/OPERATIONS.md#reviewed-opportunities)で公開する。IEX分割調整済みの観測20日分は平均・乖離の参考で、広域SIPや売買代金ではない。

- [Alpaca v2の日足](https://docs.alpaca.markets/us/reference/stockbars)は `DailyBarsQuery` の固定IEX要求と対応する全ページを整形せず保存する。実要求・応答URL、実際の全文受領・日時・SHAを記録し、終端欠落、部分応答、再保存時刻で補った束を使わない。
- [SEC Submissions / CompanyFacts](https://www.sec.gov/search-filings/edgar-application-programming-interfaces)と提出証拠を別受領。CIK・symbolの対応、提出書表紙の市場・株式クラス、実際に使用した提出の対象列を照合する。公表時刻不明なら受付時刻で埋めず、締切までに実受領した正規提出索引で確認できた事実だけを使う。索引のcontent系ヘッダーは実応答にある値をそのまま保存し、本文や長さの後付けはしない。
- `--compare-sec "$CIK" "$QUARTER" "$PRIOR_Q_START" "$PRIOR_Q_END" "$CURRENT_FY_START" "$PRIOR_FY_START"` は同じ10-Q/10-Q/Aの単独四半期と同期期首来の額を区別する。`--compare-sec "$CIK" FY "$PRIOR_FY_START" "$PRIOR_FY_END"` は10-Kの提出索引で当期を固定した連続通期比較。期間・科目・単位が揃わない項目は未算出。終了0は報告の作成だけで根拠の充足ではない。

### 入力例

`us-research-receipts-v1` の形状は[固定JSON・原本生成のfixture](../../tests/tools/test_us_research_mvp.py)、索引受領は同テストの `_native_index_bundle`。UTCオフセット付きの時刻と元の受領証拠を使い、欠けた `submissions` / `companyfacts` / `filing` を推測で補わない。合成fixtureを実際に受領した証拠として使わない。

## Nasdaqの公式終値を固定受領から読む

通常の日足比較に公式値は不要。Nasdaq上場（XNAS）で、同一銘柄・株式クラス・NY立会を別に確定し、SIP経由の[オークション原本](https://docs.alpaca.markets/us/reference/stockauctionsingle-1)を利用できる場合だけ、[UTP Q/M](https://www.utpplan.com/DOC/UtpBinaryOutputSpec-4.1b.pdf)の無調整公式値を使う。SIPアクセスはPaper鍵の有無や15分経過だけでは決まらない。

正規の要求と応答、受領時刻と対象日・株式クラス、Q/Mの根拠を確認する。公式値とSIPの日足終値は区別して評価の出典に示す。
