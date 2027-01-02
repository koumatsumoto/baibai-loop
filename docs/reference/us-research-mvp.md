# 米国株のリサーチ：原本から一株の見返りを評価する

米国株は株式クラス・現地立会・無調整の価格・出典をそろえ、USD建ての一株の見返りを評価する。口座や保有状況は入力ではない。公開する場合は[日米共通の手順](../../jobs/OPERATIONS.md#reviewed-opportunities)に従う。

[日次の取得・再開とRunsへの採用](../../jobs/OPERATIONS.md#米国株の日次入力)は運用手順、[価格・履歴の採用基準](model-observations.md#us-current-price-policy)はモデル仕様を参照する。価格が未確定でも、発行体・対象期・公表時点を確かめたSEC原本から調査を始められる。

個別の調査メモは私有資料として扱う。正式な割安評価の原稿・査読・保存は日米共通の入口を使い、調査メモや選抜への採用はその前提としない。

まず保存済みの原本を読み、不足する資料だけを[手動で取得する](#手動で原本を用意するとき)。`retained-close`（保存済み手元原本の指定なし）と `sec-filing` は提供元に再照会せず、[認可済みの設定](../../jobs/OPERATIONS.md#actions-write-boundary)で非公開のR2（`baibai-stores`）に接続する。`uv --offline` が止めるのは依存の取得だけ。R2に接続できなければ、原本の有無は分からない。

## Alpaca SIPの日足終値で比較する

[米国株の価格採用基準](model-observations.md#us-current-price-policy)に従う。まず[取引暦](#暦だけが足りない場合)で、評価締切までに最後に引けたNY立会を決める。取引所固有の終値が必要な調査では、[Nasdaqの公式終値](#nasdaqの公式終値を固定受領から読む)を別の観測として読む。

価格証跡の抽出は[無調整SIP終値の観測](../../engine/src/baibai_engine/machine_analysis/observations/prices/us_sip_close.py)、固定取得とその読取で行う最新完了立会の照合は[US立会の条件](../../engine/src/baibai_engine/machine_analysis/observations/prices/us_price_session.py)が担う。取得・原本読取は評価の採否を決めない。

**通常の日次でL1に保存済みなら、日足を取り直さない。** `uv run --offline python -m tools.experiments.us_research_report retained-close --session "$SESSION" --instrument-id "$INSTRUMENT_ID" --venue "$VENUE" --ticker "$TICKER" --cutoff "$CUTOFF"` で同じ株式・市場・立会の原本を読む。同じ立会の固定Runsが手元にあれば、[銘柄・主上場市場が一致する `subjects[].instrument_id`](../../jobs/OPERATIONS.md#reviewed-opportunities) を指定する。このコマンドは指定日が最新かを判定しない。`--cutoff` には評価締切を指定する。返った `price_usd` を評価の `quote_price`、`session_et` を `quote_date` に対応させ、出典を `evidence` に記す。

同じ保存立会・締切の複数銘柄を比較する場合は、単銘柄の3引数に代えて `--listing "INSTRUMENT_ID" "VENUE" "TICKER"` を繰り返す。一度の固定日足から `observations` に指定順で各銘柄の `quote` または `quote: null` と既存の欠測理由を返す。取得済みの同じL1日足を手元に置いている場合は `--retained-day "PATH" "SHA256"` を足し、確認済みの全day原本を固定してR2を再読取しない。この比較出力では `quote.price_usd`（無調整の日足終値）と同じ原本行の `reported_daily_aggregate` も返す。`open_usd`・`low_usd`・`high_usd` は米ドル／株、`volume_shares` は無調整の原報告株数（小数も保持）で、日中の価格域・流動性を調べる材料。範囲が不整合なら3価格はnullとし、終値を置き換えない。未返却・欠測を0にせず、日足集計だけから指値の成立、この注文の約定数量、将来の約定確率を推定しない。単一銘柄の比較でも `--listing` を一件指定できる。単銘柄の3引数で返す価格証跡の出力と原値採用・査読の条件は変わらない。

日次ログの `sip_prices.status=already_saved` や `sip_prices.unverified=0` は保存範囲の状態で、その銘柄の終値があるとは限らない。個社評価に使う原値は上のコマンドで確認し、選抜への採用を待たない。無調整・調整済みの両方が選抜で使えるかは[同じRuns・世代の選抜確認](../../jobs/OPERATIONS.md#reviewed-opportunities)で別に調べる。

## SECの原本と市場の材料を照合する

SECのCIKは発行体の識別子で、株式クラスは特定しない。日次は `company_tickers_exchange.json` にあるCIK・ティッカー・上場先の組を、同じCIKの `Submissions` に照らす。`tickers` と `exchanges` は配列の位置で組にしない。提出書類の表紙で対象のティッカー・上場先と株式クラスを照合する。同じ可視文脈の `Nasdaq Global Market` はNasdaq（XNAS）の市場区分として扱い、非表示タグや別市場で補完しない。同じ可視タグの文脈で主上場先がNYSE（XNYS）と確認できる場合に限り、照合済み記号に続く ` (NYSE)` は同じ記号の表記として扱う。別市場、別の括弧書き、複数の証券を同一視しない。NYSEの既に照合済みのA/B普通株の記号について、既存表記が同じ提出書類の可視タグに存在せず、固定一覧に区切り記号を除いた別の証券がなく、同一文脈の普通株式のクラス・議決権の明示・額面表記が厳密に一致するときだけ、その表紙の区切り記号なしの記号を採用する。証券名だけで普通株か判断できない場合は、個別調査でそのクラスの権利を原典の注記から確かめる。過去の取扱銘柄一覧は突合しない。

同じ記号の一意な発行体をSECディレクトリがNYSE一般（AlpacaのNYSE American）又はCBOE一般（AlpacaのCboe BZX）として載せている場合は、通常の日次の既存取得候補に限る（個別の指定取得は従来のXNAS・XNYSのみ）。同一発行体のSubmissionsに同じ記号と一般又は該当する明示市場があり、採用期の法定提出書類の可視表紙で記号・正確な主上場市場・普通株が一致して初めて財務を結合する。表紙欠測・曖昧なクラス・別市場を補完しない。結合した場合は `directory_match_basis` に候補由来を明示し、原表紙の証拠を `operands.listing_cover_witness` に必ず残す。この扱いをNYSE Arca、Cboeの別市場、TXSE、記号表記違いには広げない。

公開原稿の `primary_mic` は約定場所ではなく主上場市場を指す。固定した米国の選抜行、または銘柄指定時に発行体・取引所の原典で確認した値を使い、出典を `evidence` に記す。査読者は同じティッカー・株式クラスの上場先か確かめる。確かめられなければ省略し、配信時に補わない。

当期の開示、比較期、普通株主の取得権を調べる。同じ現地通貨・期間で条件別の一株価値、買い手が受け取れる分配、損益幅を比較し、重要な反証と未確認の仮定を記す。

報告通貨が米ドルと異なる場合は、原通貨1単位当たりの米ドル額と換算時点を示す。将来も同じ為替を使うなら仮定と明記する。

[米国の探索候補](screening-runtime.md)に載ったことは、普通株の証明にならない。米国預託株式（ADS）と確認できた銘柄は普通株の選抜から外れるが、証券の種類が未確認ならテクニカル経由で候補に残り得る。比較可能な先行年度や普通株持分が確認できない場合も、採用原本の同じ記号・主上場市場で非普通株と明示確認した証券は、財務項目や他クラスを補わず普通株探索から除外する。ADSを調べるときは、一口が表す原株数を原典で確認し、価値と分配を終値と同じ米ドル／口にそろえる。既に米ドル／口なら再換算せず、換算根拠がなければ一口価値は未算出とする。

宣言済みで新規買い手が受け取れる分配と、未宣言の仮定分を分ける。未宣言分を含めると結論が変わる場合は、それだけを除いた場合も比較する。[条件付き価値](stock-assessment.md#scenario-arithmetic)を参照。
[同業比較](stock-assessment.md#peer-valuation)と[一時損益の検証](stock-assessment.md#earnings-sensitivity)では、対象と原典、期間・定義の一致を確認する。
倍率が結論を左右する場合は、[評価モデルと期間](stock-assessment.md#valuation-model-choice)に従い、期末の利益や簿価、分配とその取得権、評価期間末をそろえ、倍率だけを変えて同額の米ドル現金との差を比べる。起点の倍率を据え置くなら、分母の定義、実績・予想の別、対象期間の取り方と長さをそろえる。そろわない場合は、起点の倍率とは呼ばず、基本ケースなどで仮定した倍率を固定した試算と明記する。
買戻しや株式発行が一株価値を左右する場合は、[CFと終期資本](stock-assessment.md#capital-bridge)に従う。承認枠と実行を分け、同じ期間の実際の支出・調達額と普通株数の増減を原典で照合する。現金と株数の変化を終価にどう反映したかを示す。保有を続ける株主への分配に買戻し額を加えない。
集中が採否を左右する場合は、[事業集中の比較](stock-assessment.md#business-concentration)に従う。

固定した選抜で銘柄だけを探すときは、`selection-context --market US --scope discover_new --request "selected US listing" --discovery-question universe --screening-selection-id "$SELECTION_ID" --ticker "$TICKER"` を使う。複数のティッカーは `--ticker` を繰り返す。同じ記号で主上場市場が異なる行も別に出るので、原典と合う `primary_mic` の `instrument_id` を読む。銘柄指定時の `outside_universe` は、固定選抜に完全一致する記号の行がない指定。入力欠測・上場廃止・銘柄や株式クラスの置換を示すものではない。探索候補に入れ直したり、無調整の終値を読み出したりする操作ではない。

金利・信用・需要を調べるときは、US世代の株価・ETF観測とは別に、[固定公開版](../../jobs/OPERATIONS.md#fixed-release-read)のJP世代が保持する日米・世界の[経済Reading](model-observations.md#reading)を一度読む。 `JP_GENERATION_ID` はその公開版のJP世代、`PINNED_RUNS` は照合済みRunsの作業コピー。

```bash
uv run --offline --no-sync baibai-engine investment-judgment shared-context \
  --market JP --generation-id "$JP_GENERATION_ID" --runs-path "$PINNED_RUNS" --subject market
```

これはUS選抜ではなく調査の別根拠。返された `as_of` がマクロの調査対象日以前、`evaluation_time`・JP選抜の `published_at`・Machineの公開結果が研究の `known_at` 以前であることを照合し、`input_identities.economic` と `reading.series` の観測日・vintage・欠測・履歴範囲を確認する。Readingの `known_at_applied=false` / `point_in_time_guaranteed=false` に従い、過去US選抜への遡及や当時の公表値の再現には使わない。著者が査読・保存した世界経済の判断を個社調査に使うときは、[日米共通の固定締切での市場判断読取](../../.agents/skills/market-context-assessment/SKILL.md#個社調査の時点で使える判断を選ぶ)を利用する（市場判断の日は日本時間で、NYの価格日とは別）。

### 財務の期間と出典

個社財務は固定US世代の `opportunity evidence --market US --model company_financials` で `issuer_observations.periodic` を読む。モデルがなければ選抜行の `financial.growth.missing` 等を確認する。行が見つからないことは不足解消を意味しない。

- 原値は同一発行体・提出書・保持原本のUSD観測。10-Qの単独四半期・期首累計、10-Kの通期、貸借の期末残高を区別する。
- `preceding_annual_cash` は最新10-Qとは別に採用済みの10-Kの通期比較・受領時刻。四半期累計や期末貸借と合算してTTMを作らない。
- 営業利益の直近連続期間（`operands.annual`）は確認された前年度と両年の累計営業利益から求める。暦日年度でも第2・第3四半期の報告日付が両年とも91日間で同じ期首の暦日からつながり、実際の364日または371日を厳密に確認できる場合は採用する。年率換算・比較期間の調整はしない。
- 前年度の同一前年累計営業利益が未確認のとき、同じ前年単独四半期の直接売上原科目が旧10-Kと最新10-Qで異なり、継続・非継続事業の同範囲税引後利益が両書類で合計不変のまま付け替えられた証拠まであれば、年度基準不一致としてTTMを保留する。売上差・非継続事業の存在だけでは除外せず、報告四半期・年次原値を変更しない。

### CF：報告原値と設備控除の補足

原値の科目・対象期間・符号を維持し、明示0と欠測を区別する。日本株の設備・無形の研究補足と同じく、原表で範囲と重複を確かめ、資産計上額・非現金取得・発生額を現金支出と混同しない。下記の設備控除の補足を除き、原値の自動控除・相殺・合成をしない。研究補足は選抜・評価倍率を変更せず、総FCF・持続的な普通株主の分配余力を自動計算しない。

- `reported_cash_after_ppe`、`reported_cash_after_productive_assets`、`reported_cash_after_other_productive_assets` は発行体全体の営業CFから対応する報告一科目だけを控除した10-Q期首累計または10-K通期の補足。相互に代用・合算せず、単独四半期・TTM・年率換算ではない。
- `operating_cash_flow_continuing_operations` は継続事業を示す発行体タグの報告値であり、科目の範囲は原表で総額・廃止事業と照合する（[EHCの2026年3Q](https://www.sec.gov/Archives/edgar/data/785161/000078516126000239/ehc-20260930.htm)では同タグの期首累計957.7百万USDは廃止事業の19.2百万USDを含む連結総額）。総営業CFとの不一致は個社・年次の研究補足で当期・比較期を示すが、総営業CFの欠測、継続事業の設備取得・売上の範囲は補わず、報告設備後CF・売上を変更しない。
- `reported_software_development_cash_facts` は同一提出書・CompanyFactsの当期/比較期に明示されたソフト開発の非負のUSD支出（0を含む）・科目・期間・原本参照。PPE・営業CFが欠けても支出は保持する。

同じ提出書・期間の独立した比較科目は、必要に応じて `reported_supplemental_cash_facts` として研究に使う。

| 原値 | 解釈時に区別するもの |
| --- | --- |
| `productive_assets_cash_paid`（`us-gaap:PaymentsToAcquireProductiveAssets`）、`other_productive_assets_cash_paid`、`software_development_cash_paid` | PPE・生産関連資産・その他の生産関連資産・ソフト開発には包含関係があり得る。別掲の周波数利用権等も原表で確認し、重複しない支出だけを一度控除する。 |
| `software_cash_paid`（`us-gaap:PaymentsForSoftware`）、`lease_equipment_acquisition_cash_paid`（`us-gaap:PaymentsToAcquireEquipmentOnLease`） | 分けて保持し、ソフト開発・ファイナンスリース元本返済と同義にしない。維持投資や売却収入との純額は推定しない。 |
| `income_taxes_paid_net`（`us-gaap:IncomeTaxesPaidNet`）、`interest_paid_excluding_capitalized`（`us-gaap:InterestPaidNet`） | 所得税純支払の負値は還付超過を含み得る。総額・発生額では補わず、資本化利息を除く営業活動の利息支払や税の営業CF計上分を再控除しない。税率・恒常利益・支払利率は推定しない。 |
| `investment_purchase_cash_paid`（`PaymentsToAcquireInvestments`）、`investment_sale_maturity_collection_cash_received`（`ProceedsFromSaleMaturityAndCollectionsOfInvestments`） | 投資取得支出と売却・償還・回収収入を別に保持。短期投資、貸付、事業取得・設備支出で代用せず、資金の拘束・解放を維持投資・反復収益とせず、純額も求めない。 |
| `accounts_receivable_increase_decrease`（`us-gaap:IncreaseDecreaseInAccountsReceivable`）、`inventories_increase_decrease`（`us-gaap:IncreaseDecreaseInInventories`）、`trade_accounts_payable_increase_decrease`（`us-gaap:IncreaseDecreaseInAccountsPayableTrade`）、`accrued_liabilities_increase_decrease`（`us-gaap:IncreaseDecreaseInAccruedLiabilities`） | XBRLで報告された債権・棚卸・仕入債務・未払債務の増減を、符号と期首累計/通期を変えず個別に保持する。増加をそのまま営業CF流入と解釈しない。含まれる範囲・原表の現金増減符号・別掲または合算科目との重複を照合し、欠測を0とせず、運転資金の合算・反転・営業CFの正常化・普通株主CFの推定を自動では行わない。 |
| `business_acquisition_cash_paid_net_of_cash_acquired`（`us-gaap:PaymentsToAcquireBusinessesNetOfCashAcquired`） | 取得現金控除後の企業取得支払の報告額を、符号・期首累計/通期・明示0と欠測の別を維持して保持する。設備取得や有価証券取得と別の資本配分であり、株式対価・条件付き/後払いの対価・取得後の事業範囲と現金創出は原表・契約で確認する。反復的維持投資とみなさず、報告FCF・普通株主の分配余力から自動控除しない。 |
| `share_based_compensation_non_cash`（`us-gaap:ShareBasedCompensation`） | 非現金でも株主負担になり得る。営業CFへの加算額、資産計上分、現金決済、実際の買戻し、希薄化、IPO等の一時認識と区別し、恒常費用を推定しない。 |
| `common_stock_repurchases_cash_paid`（`us-gaap:PaymentsForRepurchaseOfCommonStock`）、`common_stock_dividends_cash_paid`（`us-gaap:PaymentsOfDividendsCommonStock`） | 実支払は資本配分の証拠。買戻しは株式報酬の源泉税・他の取得・株数減少・承認枠、配当は全株種合計・決議・一株配当と別。継続現金から自動控除せず、期中資金留保を二重加算せず、将来配当・利回り・評価額を推算しない。 |
| `finance_lease_principal_paid`（`us-gaap:FinanceLeasePrincipalPayments`） | 元本と利息・営業リース・売却後リースバック等の他の金融債務を区別。既に営業CFに含む支払は再控除しない。 |
| `noncontrolling_dividends_cash_paid`（`us-gaap:PaymentsOfDividendsMinorityInterest`）、`preferred_dividends_cash_paid`（`us-gaap:PaymentsOfDividendsPreferredStockAndPreferenceStock`） | 実支払と、利益帰属・利益配分上の控除・決議・出資受入・取得/償還・買戻し・借入返済を区別。原表・契約で確認し、自動控除しない。 |
| `long_term_debt_repayments_cash_paid`（`us-gaap:RepaymentsOfLongTermDebt`）、`long_term_debt_issuance_cash_received`（`us-gaap:ProceedsFromIssuanceOfLongTermDebt`） | 借換を含み得る。短期債務・別借入・リース元本・非現金借換・手数料は別に確認。返済全額を反復負担、調達との差を維持投資・分配可能額とせず、総返済・純借入を合成しない。 |
| `common_stock_issuance_cash_received`（`us-gaap:ProceedsFromIssuanceOfCommonStock`）、`equity_issuance_or_sale_cash_received`（`us-gaap:ProceedsFromIssuanceOrSaleOfEquity`） | 後者は普通株限定ではない。株種・資本取引・株数を確かめ、交付株式・報酬・別掲の株式プラン/オプション/優先株等で代用しない。重複し得るため合算せず、反復的営業CF・配当原資とみなさず、純還元・希薄化を推定しない。 |

### 貸借：同じ期末の残高と帰属

`reported_balance_facts` は選択された同じ提出書の報告期末における標準22科目のUSD原値と原本参照。通常の非支配持分は負の帳簿額も保持し、他は非負のみ。欠測・無効値を別科目や0で補わず、差額・合計・総債務・純現金・利用可能額・分配余力は自動算出しない。

| 範囲 | 保持する原値と確認点 |
| --- | --- |
| 現金・拘束資金 | 現金及び現金同等物、拘束現金等を含む合計（`us-gaap:CashCashEquivalentsRestrictedCashAndRestrictedCashEquivalents`）、拘束現金等（`us-gaap:RestrictedCashAndCashEquivalents`、`us-gaap:RestrictedCashAndCashEquivalentsAtCarryingValue`）、流動・非流動（`us-gaap:RestrictedCashCurrent`、`us-gaap:RestrictedCashNoncurrent`）。合計はCFの期末合計の場合もあり現金単独を補わない。重複・利用制約・資金の主体を確かめる。 |
| 流動区分の売却可能債券 | `us-gaap:AvailableForSaleSecuritiesDebtSecuritiesCurrent` の報告値を現金・拘束現金と別に保持。流動区分でも満期が1年超の場合があり、償却原価・拘束・満期・資金使途を原表で確認する。現金・利用可能余剰金の代用や合算はしない。 |
| 債務・リース | 長期債務とファイナンス／オペレーティングリース負債の流動・非流動、流動区分の債務（`us-gaap:DebtCurrent`）、CP（`us-gaap:CommercialPaper`）、区分なし長期債務（`us-gaap:LongTermDebt`）、非流動の支払債務（`us-gaap:LongTermNotesPayable`、流動分を含まず、額面・転換条件は別に確認）、長期債務＋資本リース債務の非流動・流動・流動満期を含む科目（`us-gaap:LongTermDebtAndCapitalLeaseObligations`、`us-gaap:LongTermDebtAndCapitalLeaseObligationsCurrent`、`us-gaap:LongTermDebtAndCapitalLeaseObligationsIncludingCurrentMaturities`）。区分なしは流動・非流動・合計と同額の場合もあり、合算・区分推定はしない。各科目の包含関係、発行費用等の控除前後、他の短期借入、拘束・担保・資金使途・満期を原表で確認する。 |
| 非支配持分 | 償還可能（`us-gaap:RedeemableNoncontrollingInterestEquityCarryingAmount`）と通常（`us-gaap:MinorityInterest`）を分ける。償還・支払条件・負債振替を確認し帳簿額を債務や確定支払額としない。通常持分が非ゼロなら帰属先・資金移動制約を確かめるまで連結CF・現預金を普通株主に全額帰属させず、配当実支払や帳簿額比率で按分しない。 |

### 売上・親会社持分・株数

給与代行などの営業上の受取利息が売上に含まれる場合は、サービス収益と売上合計を区別する。当期・前年同期の同一提出書類・期間・USDの両列で「サービス収益＋明示された営業受取利息＝報告済み売上合計」かつ「その売上合計－報告済み費用合計＝営業利益」が厳密に一致し、粗利益の別掲がなく、収益税区分にも矛盾がない場合だけ、直接報告された売上合計の原値を比較に使う。合算値は代用せず、営業利益率の適用可否や割安判定は別に判断する。

設備貸出などで契約収益（ASC 606）が総収益（Revenues）の一部の場合、同一提出書類・期間・USDの当期・前年同期の各列で、契約収益と明示された営業リース収益（OperatingLeaseLeaseIncome）がともに正で、両者の和が報告済み総収益に一致し、その総収益－報告済み売上原価＝粗利益も厳密に成立する場合のみ、総収益の直接報告値を比較に使う。営業利益の原値も必要で、契約収益の税区分に矛盾があれば採用しない。片期の欠測・他の収益範囲・推測値では補完しない。

同じ発行体・提出番号・書式・期末のUSD親会社持分が未記載の場合は、その同じ原本の非支配持分込み純資産から明記された非支配持分を差し引く。親会社持分の直接報告があれば優先し、矛盾・無効な直接値や片方の欠測、別期・別提出書類はゼロや推測で補わない。時価総額や普通株の権利の証拠とはしない。

非支配持分込みの標準タグでも、同じ固定primaryの貸借対照表が親会社の持分（優先株・普通株・その他の包括損益累計・留保利益）の全行を明示し、その同じ期末のUSD原値で優先株が明示0、各構成の合計が報告総額に完全一致する場合（POR 2026 Q3など）は、親会社持分であることが確認できる。その場合のみ元の報告総額を使う。非支配持分の欠測を0として足りない式を成立させることや、資産と負債の差だけで親会社持分を推定することはしない。

発行体が提出書類の表紙に報告した株数は `reported_common_shares` で測定日と同じ提出書類の原典を読む。期末日と株数の測定日が異なる場合も報告どおりに保持する。同じ提出番号・書式と締切までの原典から株数と測定日を一意に確認できない場合は、この観測を持たない。欠測は株数ゼロを意味しない。株式クラス別の権利、期末後の分割や自己株取得、現在の株数を示すものではなく、価格に掛けて時価総額を計算したり、選抜を変更したりしない。

### 保持原本の確認方法

日次の253営業日の窓より前の値動きを検討する場合、[既存の年別SIP資料](../../jobs/OPERATIONS.md#us-sip-history)の完了manifestを指定し、私有local mirrorの一期間・一銘柄だけを読む。

   ```bash
   uv run --offline python -m tools.experiments.us_research_report retained-history \
     --sip-mirror "$MIRROR" --year 2025 --manifest-sha256 "$MANIFEST_SHA256" \
     --venue XNAS --ticker "$TICKER" --instrument-id "$INSTRUMENT_ID" \
     --from 2025-01-01 --to 2025-12-31 --cutoff "$CUTOFF" \
     --output "$NEW_PRIVATE_HISTORY_JSON"
   ```

年途中の完了版（2026年12月2日までなど）はその年・実際の `--history-through` ・対応するmanifestのSHAと期間内の日付を明示する。固定manifestに結び付く取得時のAlpaca銘柄一覧と保全済み暦記録を確認し、該当銘柄・期間の区画（半年ごと）だけを原本のSHAとサイズで検証する。受領時刻・原本箇所と各立会の日足、正の出来高、出来高ゼロ、投入済みの完全な照会で未返却を区別し、欠落・不一致・締切以後の受領は代替原本で埋めない。取得時の現在銘柄名に結び付いた分割調整済み発行原値であり、過去の上場履歴・株式単位の連続性・調整版の時点・配当込み収益・約定・当時公表済みの価格は確認済みとしない。期間を跨いだ価格は自動結合せず、原本を確認して長期の保有耐性を考える材料に限る。日次L2・選抜・配信を変更せず、提供元やR2にも接続しない。



指定した提出番号・期末に対応するSubmissions・提出索引・本文を現在の保存情報で照合でき、いずれも締切までに受領していれば、CompanyFactsの反映を待たず、10-Q・10-Kまたはその訂正の本文を1件だけ新しい私有ファイルに取り出せる。

   ```bash
   uv run --offline python -m tools.experiments.us_research_report sec-filing \
     --cik "$CIK" --accession "$ACCESSION" --period-end "$PERIOD_END" \
     --cutoff "$CUTOFF" --output "$PRIVATE_FILING_JSON"
   ```

現行のSEC原本が私有local mirrorに揃っている場合は `--sec-mirror "$MIRROR" "$CHECKPOINT_SHA256"` を加える。SHA-256は保存時に固定した `l1/sec/edgar/v1/current.json.zst` の圧縮原本のものとし、そこから参照する `l1/sec/edgar/v1/objects/<body_sha256>` のサイズ・SHAも照合する。欠落・不一致時にR2や提供元には接続せず、受領時刻や提出の証拠を補わない。指定した締切に利用できた保持原本の確認であり、当時の情報全体の復元ではない。

複数年の営業利益・現金回収・再投資を比較する前に、1発行体の保持済みCompanyFacts原本に含まれる各年のUSD期間原値を調べる。必要なQNameと期間末の範囲を明示し、保存版を変えずに読む。

   ```bash
   uv run --offline python -m tools.experiments.us_research_report sec-companyfacts-history \
     --sec-mirror "$MIRROR" "$CHECKPOINT_SHA256" --cik "$CIK" --cutoff "$CUTOFF" \
     --period-end-from 2022-01-01 --period-end-through 2026-12-31 \
     --concept us-gaap:NetCashProvidedByUsedInOperatingActivities \
     --concept us-gaap:PaymentsToAcquirePropertyPlantAndEquipment \
     --output "$NEW_PRIVATE_HISTORY_JSON"
   ```

これは現在保全している一つのCompanyFacts版の調査であり、過去の時点で取得できた情報の復元ではない。10-Kと10-K/Aの期間行は提出番号・開始日・終了日・原値・報告された提出日・原本の該当箇所を保持し、通常の年度長（364/365/366/371日）とその他の期間を分ける。通常の年度長でも当該年度の連結原表・訂正範囲の確認は必要。別提出の同じ期間は選ばず残し、同一科目・書式・提出番号・期間で一致する原値は全原本箇所を併記、金額や提出日の矛盾は未解決の候補として残す。提出日を受理・公開・受領時刻に変換しない。USD・正確なQNameだけを比較し、現金取得科目と他の資産取得科目、継続事業と合計、異なる収益範囲を補完・結合しない。欠測は非開示や0を意味しない。同じ提出の本文・注記で会計範囲を確かめてから複数年の普通株主CFを判断する。新規取得・R2接続・L2や選抜への追加は行わない。

提出番号・期末をSubmissionsと提出索引で照合し、原文で対象クラス・会計期間を確認する。SEC本文は受領・原本保持・表紙の読み取りとも同じ64MiBを完全な非圧縮原本の上限とする。上限内でも、本文の完全性や発行体・提出番号・株式クラスの照合が必要。`accepted_at` は同じ提出番号のSEC受理時刻（UTC）で、企業の発表や初回公開の時刻ではない。 固定選抜に対応する当期・先行通期の検証済み提出番号について、正準SEC索引または同じ発行体・提出番号の正準HTML文書URLを引用するときは、その受理より前の観測時刻を認めない。この時刻下限は引用先の本文や主張の検証を意味しない。 当期の比較列がなくても、同じ選択書類・発行体・報告期末の貸借またはDEI株数に対応する検証済み提出索引があれば、その提出の受理時刻を用いる。株数の測定日やシステムの受領時刻を受理時刻に置き換えない。別の提出や企業IRの観測時刻をこの受理時刻に置き換えない。`received_at` はシステムが本文を受領した時刻で、今回の実読時刻ではない。

既に作業用に取り出した本文で借入・信用枠・支払利息等を確認するときは、発行体の開示タグ（QName）と測定日を指定して原本の該当箇所だけを取り出せる。この処理では再取得せず、借入総額や満期を推論しない。

   ```bash
   uv run --offline python -m tools.experiments.us_research_report sec-filing-facts \
     --filing "$PRIVATE_FILING_JSON" --period-end "$PERIOD_END" \
     --concept us-gaap:LongTermDebt --concept us-gaap:LineOfCreditFacilityRemainingBorrowingCapacity \
     --output "$NEW_PRIVATE_FACTS_JSON"
   ```

測定日の残高は開始日を指定しない。期間の支払利息などは `--period-start` も指定する。同じタグの異なるディメンション・丸め表示・反復表示は別行で残す。単位参照、桁（scale）・精度（decimals）、符号、表示形式、context、原本の行・段落テキスト（HTMLの構造上の本文）を読む。増減科目のXBRL原値の符号はCF原表の調整符号と一致するとは限らない（COOの2026年度の売上債権は原値−28.1百万ドル、CF調整は+28.1百万ドル）。契約残高の期首期末差（HONの2026年9月期の契約負債など）は同期間でもCF原表の調整額ではなく、現金効果や継続株主cashを自動算出しない。継続するタグは続きの参照IDを残すが、断片を注記全文と扱わず原本も確認する。例えば債務のタグが付いた「その他長期債務」と実際の借入元本は同じとは限らず、金利タグが残っていても当期に返済済みの社債がある。欠測・タグ不一致はゼロや非開示の証明ではない。原本の会計上の表示と資金調達の注記を確認し、顧客資金・未実行枠・担保条件・運転資金と、公正価値・借入元本・借換期日を区別する。この出力は研究用で、評価・選抜・L2の入力にはしない。

関税還付では、[FNDの2026年6月25日終了期](https://www.sec.gov/Archives/edgar/data/1507079/000162828026051069/fnd-20260625.htm)の `us-gaap:RecoveryOfDirectCosts` 56百万ドル・`us-gaap:ReceivableForRecoveryOfImportDutiesNet` 80百万ドルに対し現金受領は7百万ドル（企業独自タグ）であるように、費用回収の認識（売上原価・棚卸資産）と関連利息、未収債権、実際の入金、顧客への返還や請求権の資金化・返済を原文で区別し、標準タグだけから現金受領を推定しない。

設備売却・取得純現金を確認するときも同じ原本・期間の `sec-filing-facts` を使う。米国基準の `us-gaap:ProceedsFromSaleOfPropertyPlantAndEquipment` は有形固定資産の売却収入で、売却益や別掲の事業等の売却収入とは区別する。`us-gaap:PaymentsToAcquireBusinessesNetOfCashAcquired` は取得した現金を除いた支払概念なので、負の報告値が取得関連の流入を表す場合がある。原表の符号・科目の範囲、取得時の現金や後日の対価調整を原典で確認し、日本基準の取得純支出・純収入の別科目と同じ経済内容でも原値の符号やタグを入れ替えない。設備取得後CFへの相殺・合算・正規化を自動で行わない。

BDCの信用回収が投資判断を左右するなら、利息の計上を止めた投資（non-accrual）の割合を、同じ貸し手の償却原価・公正価値それぞれの分母で比較する。2025年12月末→2026年9月末、[ARCC](https://www.sec.gov/Archives/edgar/data/1287750/000162828026067383/arcc-20260930.htm)は原価1.8→2.4%、公正価値1.2→1.4%（本文の `arcc:InvestmentOwnedNonAccrualStatusPercentOfCost` と `arcc:InvestmentOwnedNonAccrualStatusPercentOfFairValue` を指定可能）。[BCRED](https://www.sec.gov/Archives/edgar/data/1803498/000180349826000063/bcred-20260930.htm)はJV除外で原価0.6→2.7%、公正価値0.4→1.7%（`bcred:InvestmentOwnedNonaccrualNumberOfBorrowers` と `bcred:InvestmentOwnedNonaccrualNumberOfLoans` は件数で、比率はMD&A原表）。[OBDC](https://www.sec.gov/Archives/edgar/data/1655888/000165588826000069/obdc-20260930.htm)の比率・額はMD&A原表にあり、原価2.3→2.9%、公正価値1.1→0.8%（原価376→449、公正価値188→128百万ドル）で、公正価値比率の低下だけでは回収改善を意味しない。タグのない値は原表から読み、低下が評価減・処分・償却・回収のいずれかを確かめる。現金利息と元本に加算されるPIK収益を分け、PIKそのものをデフォルトとしない。この3社の観測を市場全体のデフォルト率に合成しない。

[個別SEC取得](../../jobs/OPERATIONS.md#米国株の日次入力)は、XNAS・XNYSの銘柄で最新決算期の対象書類が未保存のとき、保存済みの最新10-Kに対応する第4四半期の比較を構造化データから得られないとき（10-K本文に比較が載っている場合もある）、または最新四半期の対象書類が保存済みで、その直前年度の10-K/Aの提出索引・primary原本が不足しているときに使う。保存済みの現行銘柄一覧に対応する発行体の原本だけを対象とし、日足・全銘柄の再取得や市場全体の財務準備は行わない。第4四半期の補足では10-Kを取り直さず、当該銘柄だけの補足資料を調べる。提出番号は指定できない。過去の決算期の報告書、上記以外の年次報告書の訂正（10-K/A）、下記に当たらない8-Kの添付などは、必要に応じてSECや発行体の原典を直接調べる。未取得を未公表とみなさない。

最新の10-Kに対応する第4四半期の比較がなく、同じ発行体のSEC Item 2.02・Exhibit 99.1に当期と前年同期の連結GAAP売上高・営業利益がUSDで直接報告されている場合は、確認できた四半期の値を既存の財務探索に使う。通期の数値は10-Kのまま。USDの明記された通常の連結損益計算書でも、併記の当期・前年年次列が確認済み10-Kの比較額と表示単位の半分を超えて食い違う場合は、その追加Q4を採用しない。未知の年次額は矛盾とせず、それ以外の既存様式の監査済年次一致条件も緩めない。四半期の開始日や金額を通期または期首累計から補わない。個別取得の `ready` は原本を保存できたという意味で、財務探索への採用を保証しない。USDや会計年度の長さ、比較の根拠が未確認なら既存の比較を維持する。採用した提出番号と原本は `issuer_observations.year_end_release` を確認する。対象は候補を見つけるための比較で、割安の判定ではない。

同じ固定提出原本の表に「一般管理費控除前」と明示された営業利益小計だけがあり、同一発行体・期間・USDの別の標準営業利益が存在しない場合（BRN 2026 10-K Note 9など）、CompanyFactsの標準 `OperatingIncomeLoss` を全社営業利益として使わない。該当期間のみ `no_fact_for_scope` とし、その累計値・前年度通期が必要な直近連続期間も算出しない。単純な費用の差引きや他の科目への置換はしない。根拠となるprimary原本は既に保存したものを一度読む。先行通期の原本も保全済みなら同様に確認し、従来のindexのみの先行通期は別途取得せず、表の範囲まで確認したとは扱わない。明示の反証がない通常の原値や他の財務項目は維持する。 締切までに保全済みの先行10-Kのprimaryが一時的に再読できない場合は、反証がないとはみなさず、TTM営業利益の先行年度入力だけを保留する。先行年度の年次CF・当四半期・株主資本と既存の不完全再読参照は維持する。最初からprimaryのない先行年度、または締切後の受領は従来の扱いとする。 XMLの分割・大文字小文字・文字参照を表示上の意味とは区別する。同一の検証済みprimaryを一度だけ構造として読み、先行年度は締切までに保全済みのprimaryがあれば同じ証拠を検査する。同一発行体の別測定日・別発行体の科目だけを理由に、当期の親会社持分の完全な原表証拠を除外しない。

年次の訂正提出（10-K/A）があるときは、対象年度の年次CF・TTM入力を原則保留する（最新通期なら `annual_amendment_unresolved`）。`native-fiscal-v59` は、元10-Kと同じ発行体・年度、および訂正注記に記載された元10-Kの提出日を照合し、保持した全訂正の提出索引・primary原本・DEIと可視の説明注記から、Part IIIのItems 10–14の補足または限定された経営者証明書の差替えのみと確認できた場合に限り元年度の財務を再利用する。訂正原本の未取得・受領前、提出情報の矛盾、財務訂正や不明な範囲は保留のまま。財務・発行体識別の両保存版と証明原本の受領時刻を考慮し、既知になった時刻より前に復元しない。原額・四半期の選択や第4四半期補足の条件は変更せず、研究候補への採用は買付の判断ではない。

`selection-context --market US` で[増益・営業回復の候補と、時価総額がなく価格に対する改善幅を測れない場合](screening-runtime.md#入力不足と品質)を読み分ける。問いを省いた一覧は保存順で、割安順ではない。引け後の開示も、評価時刻までに確認できれば価格に依存しない成長判定には使える。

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

同じ銘柄・直近完了立会の保存済みL1か `result.json` 付き原本を優先する。`retained-close` の未返却（`not_returned`）と出来高ゼロ（`zero_volume`）は再照会せず、未確認（`capture_unverified`）は[日次の手順](../../jobs/OPERATIONS.md#米国株の日次入力)に従う。作業環境から取得元に接続できず、XNAS・XNYSの一銘柄を指定された場合は[個別依頼の `sip-close-proof`](../../jobs/OPERATIONS.md#本番の米国株調査に必要な原本だけを取得する)で受領した暦・日足を使う。[暦の不足](#暦だけが足りない場合)で日足を取り直さない。一銘柄の欠測で全件を取り直さない。下記は保存済み原本では足りず、現行対象全件の取得が必要な場合の例。

```bash
uv run --offline --no-sync python -m baibai_jobs.integration.source_handoff acquire \
  --source alpaca-us-daily --current-listing-master "$CURRENT_LISTING_MASTER" \
  --directory "$PRIVATE_DAILY"
```

この処理が取得する暦から直近完了立会を選ぶため、暦を別に先取りしない。価格のNY立会日を照合する場合は `--asof "$NY_PRICE_SESSION"` を加える（銘柄一覧の版の日付ではなく、直近完了立会と違えば日足を取得しない）。対象日は `result.json` の `asof` で確認し、同じ取得の `calendar.json` を使う。これらと元の応答・`batch-*/capture.json` は私有ディレクトリに残す。全体が揃わなければ終了は非0。受領済みの対象バッチ、欠測・未確認、全件の受入を分ける。

この全件取得を使う場合、または個別の `sip-close-proof` で原本を得た場合は、同じ暦・対象銘柄のraw SIP受領から無調整終値を読む。

```bash
uv run --offline --no-sync python -m tools.experiments.us_research_report captured-close \
  --capture "$CAPTURE_JSON" --calendar-proof "$CALENDAR_PROOF" \
  --session "$NY_PRICE_SESSION" --venue "$VENUE" --ticker "$TICKER" --cutoff "$CUTOFF"
```

全件取得の場合は `batch-*/capture.json` を指定し、同じ取得の `result.json` と元の応答を元の位置に残す。対象バッチのハッシュと固定受領を照合する。個別受領はXNAS・XNYSに限り、それ以外はコミット済み日次取得が必要。同じ銘柄・市場の指定は調査対象であり、この読取のみで株式クラスや銘柄一覧への採用を証明しない。評価締切と実確認時点の直近完了立会が一致することを確認し、元の暦が確認時点をカバーしない場合は別途取得した `--checked-calendar-proof` を指定する（評価締切の暦は置き換えない）。出力の価格・受領時刻・原応答SHA-256・該当箇所を評価の出典とする。全て手元の原本で照合し、取得元やR2に接続せず原本を書き換えない。L1保存済みなら `retained-close` を使う。銘柄一覧やIEXをSIP終値の代用にしない。

### 暦だけが足りない場合

必要な日付を含む暦の受領が手元にあれば、そのまま使う。なければ、原稿の情報締切を決める前に、Alpaca Paperの鍵を設定した環境で次を実行する。NY当日までの暦だけを新規の私有ファイルに保存し、日足・銘柄一覧・R2にはアクセスしない。

```bash
uv run --offline --no-sync python -m tools.experiments.us_research_report calendar-proof \
  --output "$CALENDAR_PROOF"
```

既に締めた評価時点に後日取得した暦を遡及させない。

### 米国株テクニカルを隔離して計算する

保存済みのpacketは取得時と同じ銘柄一覧で再読する。Alpacaには接続しない。以下は通常の全件取得後の例。

```bash
uv run --offline --no-sync python -m tools.experiments.us_technical_check \
  --packet "${PRIVATE_TECHNICAL:?取得済みのpacketを指定}" --current-listing-master "${CURRENT_LISTING_MASTER:?取得時と同じ一覧を指定}"
```

再読の引数は曜日ではなく、packet内の `result.json` で決める。

| 取得方法 | `result.json` の記録 | 再読に追加 | 取得に追加 |
| --- | --- | --- | --- |
| 通常 | 下の2項目がともにない | なし | なし |
| 直近の完了立会を固定 | `closed_session_pin` が `true` | `--closed-session-pin` | `--closed-session-pin --asof YYYY-MM-DD`（直近完了のNY立会日） |
| 1銘柄の試行 | `technical_sample` に `MIC=UUID` | `--technical-sample MIC=UUID`（記録と同じ値） | `--technical-sample MIC=UUID` |

必要な対象・立会日のpacketがないときだけ、未使用の保存先を指定して取得する。通常取得以外は表の右端の引数を加える。

```bash
uv run --offline --no-sync python -m baibai_jobs.integration.source_handoff acquire \
  --source alpaca-us-technical --current-listing-master "${CURRENT_LISTING_MASTER:?固定した一覧を指定}" \
  --directory "${PRIVATE_TECHNICAL:?未使用の私有ディレクトリを指定}"
```

直近のNY立会終了時点まで、最大253立会の分割調整済みSIP日足を使う。全ページの受領が前提となる。最新足が一部欠けた場合は `missing_current` に件数を示し、該当銘柄のテクニカルだけを保留する。最新足が一つもなければ、全件取得は `no_current_prices`、1銘柄の試行は `incomplete` を返し、どちらもpacketを残さない。

1銘柄の試行は一覧を変えず、取得で `trial_complete`、再読で `trial_admitted` を確認する。通常の日次入力には昇格させない。別の記号・分割基準の足はつながず、履歴が足りない指標は未算出とする。個社の株価だけで使える探索条件を試し、日本株の指数・円売買代金の条件を流用しない。この隔離試験はDB/R2への書込や選抜の発行をしない。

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

IEX＋SECは固定原本の診断と調査の下調べに限る。`us_research_mvp` は `--bundle "$MANIFEST"` で固定した私有の原本束を読み、`research_candidate` / `hold_for_evidence` を返す。束の指定がなければ終了2となり、候補は出さない。どちらも調査を続けるための状態で、割安かどうかの結論ではない。IEX分割調整済みの観測20日分は平均・乖離の参考で、広域SIPや売買代金ではない。

- [Alpaca v2の日足](https://docs.alpaca.markets/us/reference/stockbars)は `DailyBarsQuery` の固定IEX要求と対応する全ページを整形せず保存する。実要求・応答URL、実際の全文受領・日時・SHAを記録し、終端欠落、部分応答、再保存時刻で補った束を使わない。
- [SEC Submissions / CompanyFacts](https://www.sec.gov/search-filings/edgar-application-programming-interfaces)と提出証拠を別受領。CIK・symbolの対応、提出書表紙の市場・株式クラス、実際に使用した提出の対象列を照合する。公表時刻不明なら受付時刻で埋めず、締切までに実受領した正規提出索引で確認できた事実だけを使う。索引のcontent系ヘッダーは実応答にある値をそのまま保存し、本文や長さの後付けはしない。
- `--compare-sec "$CIK" "$QUARTER" "$PRIOR_Q_START" "$PRIOR_Q_END" "$CURRENT_FY_START" "$PRIOR_FY_START"` は同じ10-Q/10-Q/Aの単独四半期と同期期首来の額を区別する。`--compare-sec "$CIK" FY "$PRIOR_FY_START" "$PRIOR_FY_END"` は10-Kの提出索引で当期を固定した連続通期比較。期間・科目・単位が揃わない項目は未算出。終了0は報告の作成だけで根拠の充足ではない。

### 入力例

`us-research-receipts-v1` の形状は[固定JSON・原本生成のfixture](../../tests/tools/test_us_research_mvp.py)、索引受領は同テストの `_native_index_bundle`。UTCオフセット付きの時刻と元の受領証拠を使い、欠けた `submissions` / `companyfacts` / `filing` を推測で補わない。合成fixtureを実際に受領した証拠として使わない。

## Nasdaqの公式終値を固定受領から読む

通常の日足比較に公式値は不要。Nasdaq上場（XNAS）で、同一銘柄・株式クラス・NY立会を別に確定し、SIP経由の[オークション原本](https://docs.alpaca.markets/us/reference/stockauctionsingle-1)を利用できる場合だけ、[UTP Q/M](https://www.utpplan.com/DOC/UtpBinaryOutputSpec-4.1b.pdf)の無調整公式値を使う。SIPアクセスはPaper鍵の有無や15分経過だけでは決まらない。

正規の要求と応答、受領時刻と対象日・株式クラス、Q/Mの根拠を確認する。公式値とSIPの日足終値は区別して評価の出典に示す。
