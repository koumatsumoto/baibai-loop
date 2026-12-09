# アーキテクチャ

[資産を増やすための投資方針](doctrine.md)を、広く割安候補を探す日次処理と、企業と市場の材料から現在価格での割安度と期待する見返りを確かめる調査に分けて実装する。本書は人間・AIの開発者が、ある判断を変えたいとき、その入力・責務・変更先をたどるための案内である。

## 情報と判断の流れ

割安分析には二つの仕事がある。**スクリーニング**は多くの会社から「なぜ現在の価格が安いかもしれないか」という問いを拾う。**リサーチ**は、その問いを一次資料で確かめ、反証を探し、普通株主に帰属する価値を見積もる。前者だけで割安とは結論しない。後者では同じ時点の一株の価格に対し、市場のモメンタムや金利などがその企業の収益・評価倍率に与える影響も含め、期間内に見込む損益を比べる。通常の出力は、その価格から利益を得る確からしさ、利益と損失の幅（リスクリワード）、期待する見返りとその根拠であり、売買指示ではない。保有や余力によって結論が変わるなら、企業の評価に注文条件が混ざっている。

| 流れ | 受け取るもの → 次に渡すもの | この段階では決めないこと |
| --- | --- | --- |
| 一次データ → **L1：取得** | 提供元の価格・開示・経済統計など → 原本または提供元の意味を保つ受領形式。出典・対象期間・受領時刻を伴う。[取得と受領](../jobs/src/baibai_jobs/integration/market_l1_cycle.py)で未取得と正常な観測なしを区別する。 | 取得できたことだけで、モデルに採用したとはしない。 |
| L1 → **L2：機械分析・探索** | 固定時点に使える観測 → [モデルの世代と選抜](../jobs/src/baibai_jobs/integration/models.py)。`ModelGeneration` は入力・対象・モデル結果、`ScreeningSelection` はその世代を問い別に引く索引。 | 選抜は総合順位でも価値の確定でもない。 |
| L2と一次資料 → **L3：リサーチ・割安判定** | 候補と問い、または指定銘柄 → 原典と市場観測から一株価値の仮説と反証を確かめ、現在価格での割安度・見返りを示す[企業評価](reference/stock-assessment.md)。不足する事実は発行体の開示などで調べる。 | 市場・事業のリスクはこの株の損益に効く限り評価する。本人の現金残高・保有・口座・リスク許容度は判定に使わない。 |
| 評価 → **銘柄評価の公開** | [銘柄評価](../engine/src/baibai_engine/opportunities/)は独立査読した本文を専用の保存先から読む。本人が明示して求めた場合だけ、別の正式提案を記録・配信する。[日本株](reference/trade-proposal.md)／[米国株・USD](reference/us-research-mvp.md)。本人が別途依頼した数量・配分の検討は、割安判定の後で独立に扱う。 | 残高不足や追加購入不可で銘柄を「割安でない」に変えない。実際に売買するか、いくら投じるか、どう保有を組み合わせるかは本人が決める。発注はしない。 |
| 人間の報告 → **台帳・表示** | 実際に報告された取引等 → 台帳・保有・成績。[Web](../web/README.md#表示の意味)は発行済みの提案と報告結果を表示する。 | 表示時の価格で過去の提案を作り直さず、提案だけで残高を動かさない。 |

たとえば「利益回復が株価に織り込まれていないのでは」という問いなら、L1が開示と価格を保持し、L2が財務・成長の観測から調査先を見つける。L3は一時益を除いても普通株主に現金が残るかを調べる。回復しても既に価格に織り込まれていれば割安とはしない。例えば借換金利が上がれば回復時に残る現金も見直す。確率を裏付けられなければ、見かけの期待値を作らず、条件と損益幅を示す（[期待値と必要勝率の読み方](doctrine.md#fact-analysis-separation)）。一株価値に対して価格が安ければ、すでに保有していても割安と示す。逆に、候補に載らなかったことは、銘柄指定の調査を退ける理由にはならない。

### 現在の解析モデル

市場環境・世界の動向（GI）と個社の見通しは、[七つの観点](reference/stock-assessment.md#analysis-domain-integration)から**一つの銘柄の期待値**に結び付ける。多くの銘柄が共有する反復可能な市場観測はL2、金利や業界需要がこの会社の利益・倍率・シナリオの確からしさにどう伝わるかはL3が扱う。個社を先にL2で見つけて市場条件をL3で照合しても、市場変化から影響を受ける企業を探してもよい。GIを先に完了する工程や、七つの得点を足す規則は置かない。

- **日本株**：企業財務、企業成長、テクニカル、外部評価、市場環境が日次の生成対象。個社と市場全体の観測は分ける。[数値外部評価](../jobs/OPERATIONS.md#external-assessment-acquisition)と[業種の相対動向](reference/model-observations.md#米国の半導体と広域市場の相対動向)は用途が異なる。TradingViewの個社観測や、産業・社会の変化が特定の企業に及ぼす影響は必要に応じてL3で調べる。実装済みの日次五モデルと、L3が個社を説明する七観点は同じものではない。
- **米国株**：テクニカルには分割調整済み日足、価格との比較には無調整SIP日足を使う。適格な入力を世代・選抜として固定し、同じ立会・証券集合に対応するSEC入力があれば企業財務と財務・成長の調査候補も載せる。[調査入口](../engine/src/baibai_engine/investment_judgment/workflow/us_selection_context.py)は同じRunsを読む。取得と公開は独立するため、[新規採用・維持・未発行](../jobs/OPERATIONS.md#米国株の日次入力)を分ける。
- **判断の進め方**：日本株の旧Appに調査記録を残す場合に限り、[調査対象・問い・比較相手と作業の進捗](../.agents/skills/investment-judgment/SKILL.md)をOperationに固定する。同じ世代なら問いに非該当の会社も比較できる。米国株では[選抜からの調査と銘柄指定](reference/us-research-mvp.md)を区別し、日本株のOperationは使わない。通常の調査は[査読した本文と同じ版の銘柄評価](../engine/src/baibai_engine/opportunities/model.py)で完結し、旧Appの企業判断や正式提案は必要ない。別途正式な提案を記録・配信するときは本文を独立査読し、[本番の配信](../jobs/OPERATIONS.md#production-proposal-acceptance)を確認する。市場全体の判断を別に記録することは個社評価の前提ではない。

### 現在の判断に必要なものだけを残す

現在の計算に使う価格・財務の観測履歴は保つが、古い判断・報告・スナップショットを再現するための状態や互換処理は持たない。取扱銘柄一覧は**いま何を取得するか**を決める資料で、過去または現在の一覧との照合を保存・読取・提案の条件にしない。実行条件が未確認でも、すでに確かめた価格や調査の根拠まで捨てない。

## 変更する場所

| 変えたいもの | 最初に読む実装 | 正本の境界 |
| --- | --- | --- |
| 取得範囲、受領、失敗後の再開 | [provider・受領](../engine/src/baibai_engine/data_collection/)／[取得Jobs](../jobs/src/baibai_jobs/acquisition/) | L1は受領内容と時計を持つ。規格化した値で原本を置き換えない。 |
| 原本の抽出・比較値 | [観測](../engine/src/baibai_engine/machine_analysis/observations/)／[解析モデル](../engine/src/baibai_engine/machine_analysis/models/) | 観測は出典・期間・範囲・精度を持ち、モデルが計算する。[値の読み方](reference/model-observations.md)には経済的な意味と限界を置く。 |
| 分析入力と索引の固定 | [経済L1](../jobs/src/baibai_jobs/integration/economic_sources.py)・[市場受領](../jobs/src/baibai_jobs/integration/sources.py) → [モデルと索引](../jobs/src/baibai_jobs/integration/models.py) | [JPのモデル入力](../engine/src/baibai_engine/machine_analysis/generation/inputs.py)と[索引の構築](../engine/src/baibai_engine/machine_analysis/screening/policies/discovery.py)は別。生成中に提供元へ取り直さず、表示や個社照会で再選抜しない。日次の実行・再開は[運用手順](../jobs/OPERATIONS.md#daily)。 |
| 銘柄評価の執筆・保存 | [評価CLI](../engine/src/baibai_engine/cli/opportunity.py) → [評価と査読](../engine/src/baibai_engine/opportunities/model.py) → [現行評価の保存・読取](../engine/src/baibai_engine/opportunities/store.py) | 日米とも市場・銘柄・株式クラスに対応する査読済みの評価を読む。候補順位や旧提案を変換せず、旧App・台帳・口座を経由しない。 |
| 市場別の調査・正式提案 | JP：[企業判断CLI](../engine/src/baibai_engine/cli/investment_judgment.py) → [調査の固定と進捗](../engine/src/baibai_engine/investment_judgment/workflow/)・[評価](../engine/src/baibai_engine/investment_judgment/stock_assessment/)・[提案](../engine/src/baibai_engine/investment_judgment/trade_proposal/)。US：[調査・正式記録](reference/us-research-mvp.md)。 | [評価の根拠とReview](reference/stock-assessment.md)、[提案時の経済比較](reference/trade-proposal.md)。一株の割安判定と、本人が求めた場合の数量・配分の検討は別。 |
| 約定・cash・保有・成績 | [台帳](../engine/src/baibai_engine/portfolio/ledger/) → [保有](../engine/src/baibai_engine/portfolio/holdings/)・[成績](../engine/src/baibai_engine/portfolio/performance/) | 報告された事実を保ち、提案の採否や調査完了と混ぜない。 |
| 保存・公開・表示 | [保存機構](../engine/src/baibai_engine/storage/)／[Machineの切替](../jobs/src/baibai_jobs/publication/machine_current.py)／[Webの表示生成と配信](../web/README.md#実装と配信) | storageはSQLite・snapshot・条件付き転送を担当し、採否や業務規則を決めない。公開と表示はデータの正本を決める処理と保存済みデータを読む処理に分ける。 |

[baibai-engine](../engine/src/baibai_engine/cli/app.py)は人間・AI向けCLI、[baibai-jobs](../jobs/src/baibai_jobs/cli.py)は取得・統合・公開用。引数は各CLIのhelp、実行・検証は[開発手順](development.md)、公開や障害対応は[運用手順](../jobs/OPERATIONS.md)に従う。importの向きはデータの流れとは別で、許可境界は[pyproject.toml](../pyproject.toml)が持つ。

## 責務を変えるときの設計原則

変更を考えたら、まず**何が見つかるようになるか、どの比較や判断が変わるか**を一つ挙げる。個社調査と横断探索では変更先が異なる。

- **一社の仮説**ならL3で原典を読む。個社だけの例を理由に、毎日全社を取得するバッチや必須モデルは増やさない。
- **繰り返し比較する観測**なら、まず既存のL1を使って該当モデルだけを変える。選抜を変えるのは、どの会社を何の問いで調べるかが変わるときだけ。日米ともテクニカル非該当の財務候補はあり得る。比較対象の四半期不足による未算出は「割安でない」を意味しない。新しい一次データが不可欠な場合だけL1の取得を広げる。
- **現在価格で割安か**を変えるのは、その株式に帰属する見返りと価格である。企業の新しい開示だけでなく、市場環境がシナリオの損益や確からしさを変える場合もL3に反映する。ユーザーの保有や購入余力が変わっても、同じ銘柄・根拠・価格に対する判定を変えない。執行情報だけを変える場合、L1・L2と企業評価に持ち込まない。米国株のUSD建て一株評価の上限を、日本株の執行条件（指値・株数）と同じものとして扱わない。

同じ規則を複数の入口で作り直さない。共通化するのは入力の意味・採用条件・失敗時の範囲・副作用が同じ部分だけ。CLIの入力、公開時の競合確認、市場別の立会・価格定義は各担当に残す。判断に寄与しなくなった変更は、使う先を確かめ、不要な計算・出力・テスト・説明と一緒に整理する。

<a id="external-input-contract"></a>
### 外部入力をいつ検証し、どこで計算するか

| 境界 | その場で確かめ、次へ渡すもの |
| --- | --- |
| **受領（L1）** | J-Quants日足は日付全件の応答原本、[Alpaca SIP日足](../engine/src/baibai_engine/data_collection/providers/alpaca_sip_native.py)は銘柄・立会・無調整の意味を保つ型付き受領に戻れる。全提供元のHTTP本文を永久保存するのが契約ではない。許諾・対象範囲・出典・受領時刻・必要なページを確かめ、未完了を「該当なし」にしない。同じ受領を再保存しても増やさない。 |
| **解釈（提供元の書式 → 観測）** | 書式を最初に読む実装が、型・形式・原単位・精度を確かめる。欠測をゼロにせず、同じ観測の矛盾を到着順で解消しない。[FREDの表](../engine/src/baibai_engine/data_collection/providers/fred.py)でも、読めない応答と対象期間に行がない正常な応答は別。 |
| **採用・計算（L2）** | 比較に必要な対象・基準・時点を観測に結び付け、モデルが算式を持つ。同じ根拠・条件の計算は再利用する。足りない値だけを理由付きで未算出とし、無関係な観測は止めない。 |
| **固定・保存・読取** | 書込側が競合を扱い、読取側は本文・参照が同じ版を指すことを確かめる。[L3の調査入力](../engine/src/baibai_engine/investment_judgment/workflow/selection_query.py)は候補と元のモデルを同じRunsの版で読む。確定済み参照の破損は、観測が元からないことと異なる。 |

実装で意味が変わりやすい例：

- **価格**：発行体と上場銘柄・株式クラスを分ける。立会・通貨・株式単位を固定し、無調整の終値と分割調整済みの系列を取り違えない。別の価格定義で穴埋めしない。[日米の日足の基準](reference/model-observations.md#daily-price-bases)
- **財務**：日本の[EDINET提出書類のCSV・XBRL](../jobs/OPERATIONS.md#edinet-list-native-l1)、米国の[SEC定期提出原文とCompanyFacts](../jobs/src/baibai_jobs/integration/us_sec_source.py)までたどれるようにする。提出本文と構造化された数値は別の資料で、一方の欠測から他方の未公表を推定しない。一社の判断に必要な注記はL3で参照し、繰り返し比較する観測だけをL2に載せる。四半期単独と累計、連結と単体、一株と総額、実績と予想は同じ数字ではない。文書・対象期間・通貨・単位から比較できる値を取り出す。提出・公表と実受領の時刻は区別し、後日の訂正は現在の適格な入力として評価する。昔の判断やレポートを再現するための処理は足さない。

### 日次の境界をまたぐときの成立条件

次の担当が**実際に読み取ったもの**で到達点を判断する。原本の取得、L2の新規採用、L3の査読済み評価の保存、公開先からの読み戻しは別。入力が遅れた場合は、前回分の維持を今回の新規採用と報告しない。通常の日米日次では米国入力の取得と共通の公開は互いを待たず、共通日次が先に保存した経済L1は後段の失敗で取り消されない。[運用と復旧](../jobs/OPERATIONS.md#daily)でジョブ・公開・受領を区別する。

- **L1 → L2**：[日米の取得処理](../jobs/src/baibai_jobs/integration/market_l1_cycle.py)は価格の受領結果を確定してから独立した一覧を更新する。共有するのは順序であって、暦・照会範囲・保存先ではない。J-Quantsは日付、Alpacaは照会記号で取得し、再開は未確認の区間を対象にする。提供元の明示停止ではその提供元の後続取得を止め、R2の明示停止では次のR2書き込みを止める。[価格の採用基準](reference/model-observations.md#us-current-price-policy)に従い、引け後の情報を既知の引け値に混ぜない。
- **L2 → L3**：[選抜の世代と時刻](../engine/src/baibai_engine/machine_analysis/screening/selection_query.py)を固定し、同じRunsの調査入口で銘柄とモデル根拠を確かめる。ルール変更は同じ原本で比較できるが、一時的な読取不能を値の消失や訂正とみなさない。
- **L3 → 表示**：銘柄評価は市場別に確定した非公開の正本から公開し、正式提案は発行したAppから読む。モデルの公開では提案の発行・配信を確認できない。新規提案が目的なら[本番受入](../jobs/OPERATIONS.md#production-proposal-acceptance)まで通す。

[変更の検証](development.md#変更を検証する)は正常時と、実際に結果が変わる対照（原本未着、立会更新、保存後の再開など）を次の正規入口まで通す。すべての工程の再実行、旧版の再現、新しい監査用DBは前提にしない。

<a id="store-authority"></a>
## 何を正本として再開するか

| 欲しいもの | 正本と読取の境界 |
| --- | --- |
| 市場入力・機械分析・候補 | [現行ポインタ](../jobs/OPERATIONS.md#machine-publication)が指すLake release・Market・Runsを組で読む。Marketは所管する未移行原本・運用状態も持つ。Runsは市場ごとの現行GenerationとSelectionを持ち、過去の任意の版は持たない。[探索の使い方](reference/screening-runtime.md)。 |
| 経済原本 | [`indicators.sqlite`](../jobs/OPERATIONS.md#economic-acquisition) は経済L1の独立した正本。L2は同じ日次が読戻した経済DBから固定した[経済入力](../engine/src/baibai_engine/machine_analysis/generation/economic_inputs.py)を読む。 |
| 個別の原典・受領 | 提供元ごとの原本・受領記録、または所管SQLite。米国株の[無調整SIP日足](../engine/src/baibai_engine/data_collection/providers/alpaca_sip_native.py)はNY立会日別のnative受領で、Market/Runsへ系列を複製しない。指定した出典・受領を読み、後日の値で埋めない。 |
| 銘柄評価 | [銘柄評価の保存と配信](../jobs/OPERATIONS.md#reviewed-opportunities)。[執筆用SQLite](../engine/src/baibai_engine/opportunities/store.py)は査読済みの差分を用意する場所。本番公開の正本は、[公開担当](../jobs/src/baibai_jobs/publication/opportunities.py)が既存の評価と突き合わせて保存する非公開の市場別ファイル。手元の一部の銘柄で市場全体を上書きしない。現地通貨・基準価格・期間は評価時点のもの。読取時の最新価格で再計算しない。 |
| 従来の企業判断とReview、正式提案、進捗、台帳 | 独立した[`baibai.sqlite`](../jobs/OPERATIONS.md#application-db-を反映する)（App）。Operationは保存した対象・根拠・進捗から再開する。未保存の旧世代を現在の値で補わない。 |
| Webの表示 | 銘柄評価は指定された市場・正本のSHA-256から表示に必要な項目だけを生成する。評価ID、正本のハッシュ、市場別の配信版は意味が異なる。それとは別に、既存の[保有・正式提案の表示データ](../web/README.md#実装と配信)はAppと取得できたMarket観測から作る。単独の表示生成ではMarketが読めなくてもAppの内容を出せるが、未確認の時価は埋めない。`baibai-serving` のviewは派生物であり、正本ではない。 |

Lakeの公開は、今回の必須入力・必要範囲と同じ世代であることを確認する。前世代にあった任意データや古い開始日は公開条件にしない。再利用する原本の検証と、leaseによる公開権限・条件付き切替は別に保つ。
