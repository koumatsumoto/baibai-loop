# アーキテクチャ

[お買い得銘柄を見つける方針](doctrine.md)を、**日次の自動観測**と**依頼ごとの投資判断**に分けて実装する。日米で責務を揃え、提供元・立会・通貨と、実装済みの範囲は市場ごとに分ける。

## 情報と判断の流れ

1. **取得（L1）**：提供元の原本または契約したnative表現を保持する。取得・正本への反映・分析への採用・公開後の受領確定は別。日本株の日次は到着済みの市場入力を使い、経済L1はL2より先に反映し、後段の失敗で戻さない。米国株の取得は同じ日次の別ジョブ。[取得の共通処理](../jobs/src/baibai_jobs/integration/market_l1_cycle.py)は、価格の受領結果を確定し、再開に必要な根拠を失わない順で銘柄情報を更新する。未取得・途中停止と、確認済みで有効な観測がないことは別。提供元の停止はその提供元の後続取得を、R2の明示停止は次のR2書き込みを止める。暦・対象範囲・価格基準・保存先は共通化しない。
2. **機械分析（L2）**：ModelGenerationは固定した入力・対象・予定モデルと結果を保持する。価格日、公表日、受領日は揃うとは限らない。ScreeningSelectionはその世代を問い別に探す別IDの索引で、総合順位や買い判定ではない。
3. **企業判断（L3）**：日本株は調査対象・問い・比較相手をResearch Selectionに固定し、Operationで進捗と成果を管理する。ある問いに該当しない会社も、同じ世代に記録があれば比較できる。米国株は保存済み候補の根拠を同じRunsに結び付ける。銘柄を直接指定した調査は別で、日本株のOperationは使わない。AIが企業調査と一株の価値・価格の評価を行い、別作業者が原典・算式・反証を独立検証する。その後、現金・保有・立会を踏まえた提案を作り、評価とは別に提案本文をレビューする。機械検証は構造・参照・計算を確認し、割安や採否は決めない。市場判断は独立した入口で、L2の市場モデルではない。
4. **人間の結果と表示**：提案の発行は注文・約定ではない。報告された取引等だけが台帳を変える。WebはAppの台帳を再生して保有を求め、取引・保存済みの成績と提案を表示する。時価等は取得できたMarket観測で補う。現在の価格で発行済み提案の採否を判定し直さない。

### 現在の解析モデル

- **日本株（JP）**：通常の日次は企業財務、企業成長、テクニカル、外部評価、市場環境の五つを生成対象にする。市場環境の個社観測と市場全体は対象を分ける。個社の数値外部評価は[Monex・株マップ](../jobs/OPERATIONS.md#external-assessment-acquisition)から、TradingViewの個社観測はL3補助。米国ETFを使う[業種の相対動向](reference/model-observations.md#米国の半導体と広域市場の相対動向)は共有市場環境の観測で、選抜・売買条件には使わない。産業・社会の動向の原因や個社への影響は必要時にL3で調べ、記事を日次で一括取得・生成しない。[七観点](reference/stock-assessment.md#analysis-domain-integration)は判断を説明する枠で、七つの必須モデルでも多数決でもない。
- **米国株（US）**：[別ジョブの日次入力](../jobs/OPERATIONS.md#米国株の日次入力)はAlpacaの立会暦・適格銘柄・無調整SIP日足を扱い、条件が揃えば分割調整済み入力も用意する。[統合](../jobs/src/baibai_jobs/integration/models.py)はUSジョブを待たず、固定時点で適格なテクニカル入力をUS GenerationとSelectionとしてRunsへ載せる。同じ立会・証券集合の検証済みSEC入力が揃えば企業財務も生成し、財務・成長からの調査候補を加える。新しい適格入力がなければ前の適格なUS組を残し、異なる立会の組を混ぜない。[調査入口](../engine/src/baibai_engine/investment_judgment/workflow/us_selection_context.py)は同じRunsからその組を読む。日米のモデルが揃ったことや、新規提案の受入を意味しない。
- **判断と保存**：日米とも評価と提案本文を別に査読し、各査読は元の原稿以降・記録時点以前の実時刻であることを[共通の規則](../engine/src/baibai_engine/investment_judgment/independent_review/lifecycle.py)で確認する。本文と査読のSHA-256照合は査読者本人の認証ではない。日本株は現行Runsから調査の問いを絞り、未確認の事実だけL1・一次資料へ戻る。[通常手順](../.agents/skills/investment-judgment/SKILL.md)と[新規提案の受入](../jobs/OPERATIONS.md#production-proposal-acceptance)は別。米国株の固定IEX・SEC診断も日次L2と別。[USD建ての判断](reference/us-research-mvp.md)は独立査読した五つの判断をAppへ保存し、[Webの売買提案](../web/README.md#表示の意味)では同じ査読に結び付いた公開項目だけを読む。本人が確認した保有は提案の根拠であり、発注・口座操作・台帳への記帳はしない。

### 現在の判断に必要なものだけを残す

運用の目的は、今、お買い得な銘柄を拾うこと。候補の発見、価格と事業価値の比較、実行条件の確認は分ける。実行条件が未確認でも、確かめた価格や調査の根拠まで落とさない。どの段階の判断も変えない照合は通常経路に置かない。過去の判断・報告・スナップショットは復元せず、そのためだけの状態・旧形式互換も持たない。現在の計算に必要な価格・財務の観測履歴は別で、出典・受領時刻・単位を保つ。最新の取扱銘柄一覧の責務は照会記号の選定まで。過去・現在の一覧の版・ID・時刻を突き合わせて取得・保存・読取・モデル・報告を止めない。

## 変更する場所

| 変えたいもの | 最初に読む実装 | 正本の境界 |
| --- | --- | --- |
| 取得範囲、受領、失敗後の再開 | [provider・受領](../engine/src/baibai_engine/data_collection/)／[取得Jobs](../jobs/src/baibai_jobs/acquisition/) | L1は受領内容と時計を持つ。規格化した値で原本を置き換えない。 |
| 原本の抽出・比較値 | [観測](../engine/src/baibai_engine/machine_analysis/observations/)／[解析モデル](../engine/src/baibai_engine/machine_analysis/models/) | 観測は出典・期間・範囲・精度を持ち、モデルが計算する。[値の読み方](reference/model-observations.md)には経済的な意味と限界を置く。 |
| 分析入力と索引の固定 | [経済L1](../jobs/src/baibai_jobs/integration/economic_sources.py)・[市場受領](../jobs/src/baibai_jobs/integration/sources.py) → [モデルと索引](../jobs/src/baibai_jobs/integration/models.py) | [JPのモデル入力](../engine/src/baibai_engine/machine_analysis/generation/inputs.py)と[索引の構築](../engine/src/baibai_engine/machine_analysis/screening/policies/discovery.py)は別。生成中に提供元へ取り直さず、表示や個社照会で再選抜しない。日次の実行・再開は[運用手順](../jobs/OPERATIONS.md#daily)。 |
| 調査対象・判断・提案 | JP：[企業判断CLI](../engine/src/baibai_engine/cli/investment_judgment.py) → [調査の固定と進捗](../engine/src/baibai_engine/investment_judgment/workflow/)・[評価](../engine/src/baibai_engine/investment_judgment/stock_assessment/)・[提案](../engine/src/baibai_engine/investment_judgment/trade_proposal/)。US：[調査・正式記録](reference/us-research-mvp.md)。 | [評価の根拠とReview](reference/stock-assessment.md)、[提案時の経済比較](reference/trade-proposal.md)。価値を支持するかと、今この資金を使うかは別の判断。 |
| 約定・cash・保有・成績 | [台帳](../engine/src/baibai_engine/portfolio/ledger/) → [保有](../engine/src/baibai_engine/portfolio/holdings/)・[成績](../engine/src/baibai_engine/portfolio/performance/) | 報告された事実を保ち、提案の採否や調査完了と混ぜない。 |
| 保存・公開・表示 | [保存機構](../engine/src/baibai_engine/storage/)／[Machineの切替](../jobs/src/baibai_jobs/publication/machine_current.py)／[Webの表示生成と配信](../web/README.md#実装と配信) | storageはSQLite・snapshot・条件付き転送を担当し、採否や業務規則を決めない。公開と表示はデータの正本を決める処理と保存済みデータを読む処理に分ける。 |

[baibai-engine](../engine/src/baibai_engine/cli/app.py)は人間・AI向けCLI、[baibai-jobs](../jobs/src/baibai_jobs/cli.py)は取得・統合・公開用。引数は各CLIのhelp、実行・検証は[開発手順](development.md)、公開や障害対応は[運用手順](../jobs/OPERATIONS.md)に従う。importの向きはデータの流れとは別で、許可境界は[pyproject.toml](../pyproject.toml)が持つ。

## 責務を変えるときの設計原則

**同じ規則は、それを決める実装で一度だけ持つ。** 共通化の前に、入力の意味、採用条件、失敗時に止める範囲、副作用が一致するかを確かめる。たとえば提供元の書式の解釈は提供元の実装、同じ版を読むための照合は保存層が持つ。CLI・日次・Webはその結果を使い、同じ条件を作り直さない。

入口固有の処理は残す。CLIの引数とエラー表示、公開時の競合確認、市場別の暦・取得範囲は、保存済みデータの読取や同じ値の判定に持ち込まない。不要な入口や分岐は先に削り、該当する呼出し元と失敗例で共通化の妥当性を確かめる。

<a id="external-input-contract"></a>
### 外部入力をいつ検証し、どこで計算するか

| 境界 | その場で確かめ、次へ渡すもの |
| --- | --- |
| **受領（L1）** | 取得ownerは許諾された原本、実受領時刻と失敗の記録を固定する。要求した提供元・版・範囲、必要なページ、本文の完全性が揃ったときだけ取得完了とする。同じ受領の再保存で重複を作らず、同じ本文でも別受領は区別する。途中の取得や障害を正常な空集合にしない。例えば [FRED CSV](../engine/src/baibai_engine/data_collection/providers/fred.py) の構文破損や、全期間の表に見出ししかない応答は取得側の失敗であり、観測がゼロ・欠測・消失した証拠ではない。日付を含む正常な表の対象期間に行がない場合とは区別する。 |
| **解釈（提供元の書式から内部の型へ）** | 原本を最初に解釈するadapterが、形式・必須項目・型・表せる範囲を検証する。曖昧な日付、真偽値の数値化、非有限値を受け入れず、出典・原単位・精度を伴う型付き観測を渡す。原本を書き換えず、同じ変換をcallerで繰り返さない。同じ観測キーで値が競合する場合は到着順だけで選ばない。 |
| **採用・計算（観測／モデル）** | 観測ownerが対象・版・時点を定め、モデルownerが用途に適した根拠と算式を選ぶ。受領成功は採用の証拠ではない。必須根拠がない値は理由付きで未算出とし、正当なゼロ、非該当、未到着、異常を区別する。独立した値まで止めない。算式を共有するのは問い・入力の意味（単位・分母・符号・基準）・適用条件・不足時の扱いが同じ場合だけ。対象・固定入力・時点まで同じ処理は一度行い、値・期間・根拠を一緒に再利用する。推計と実測、観測値と執行条件、企業価値と資金配分は別にする。 |
| **固定・保存・読取** | 保存ownerは参照・版と整合性を同じ読取トランザクション、または本文と同じ版を示す応答・manifestで確認する。例えば [L3の調査入力](../engine/src/baibai_engine/investment_judgment/workflow/selection_query.py) は同じRunsの版で候補と元の分析結果を読む。固定参照の欠落・破損は通常の欠測とは別に扱う。書込直前の競合・受付条件は別の検査として残す。CLIとWebは保存値を読み、現在の価格や規則で過去の判断を作り直さない。発行・配信・読戻しは別の成功条件。 |

- **銘柄・価格**：発行体と取引銘柄（市場・株式クラス）を分け、ティッカーを恒久IDにしない。現地の立会と同じ銘柄・出典・時点・通貨・株式単位を確認する。別feed・価格定義で不足を埋めない。[日米の日足の基準](reference/model-observations.md#daily-price-bases)。
- **開示・会計**：会計基準・連結範囲と実績／予想、期間（単独／累計）と期末残高、通貨・桁・総額／一株当たりを、元の文書・版・該当箇所に結び付ける。対象日と、提出・受付・公開・実受領・訂正の各時刻は別に扱う。cutoff時点の利用可能性と、その世代が参照する実受領版を確かめて採用する。後日取得した最新版や提出・受付時刻だけを「当時利用可能」の証拠にせず、訂正前の固定結果も書き換えない。換算が必要な場合は、為替も通貨ペア・基準・時点・由来を固定する。

変更時は、規則を持つ場所・同じ意味で通る入口・次に使う出力を特定する。[検証手順](development.md#変更を検証する)で、誤銘柄・異なる単位や立会・締め後の開示／後日の訂正など必要な反例、正常経路、保存済み結果の読取を区別する。処理を減らすなら、同じ条件で何を作り直さなくなったかを確認する。全体ルールのために全層の再検証・汎用バリデータ・共通計算基盤を増やさない。

### 日次の境界をまたぐときの成立条件

日米で揃えるのは手順の時刻や外部の書式ではなく、**次の担当がどの証拠を使えるか**。個別工程が成功しても、この表の次の段階を成功扱いしない。

| 境界 | 次の工程が固定する証拠 | 欠けたとき |
| --- | --- | --- |
| 暦・対象 → 取得 | 現地の立会と実引け、実際に照会する記号・範囲 | 待機中に対象立会をすり替えない。米国株の価格は、各立会当時の銘柄一覧や資産IDを照会条件にしない。 |
| 取得 → 保存・再開 | 実際に照会した範囲と受領した行。取引あり、出来高ゼロ、確認済み未返却、未確認を分ける | 一覧が変わっても保存済みの原本を改変しない。欠けた記号・区間だけを再開し、未返却と一時的失敗を区別する。 |
| 保存 → L2・選抜 | 固定した原本、範囲、評価時点。価格・開示・受領の時計をそれぞれ照合 | 同じ日でも引け後に判明した事実を引け値の根拠にしない。後から得た事実を評価する別用途まで止めない。予定原本の読取失敗を確定欠測や完了としない。 |
| 選抜 → Research・提案 | 同じ世代・選抜・銘柄で、該当した問いのモデル根拠。発行時は独立査読済みの提案を固定 | 調査の入口と正式保存で証拠条件を変えない。既存の提案は最新データで再判断しない。 |
| 保存・公開 → 受入 | 保存した対象と同じID・版を、次の正規の入口から読めること | ジョブ成功、前回分の維持、新規採用、表示の確認を別に報告する。 |

共有するのは順序・進行条件・証拠の照合。J-Quantsは日付で市場全体を照会でき、Alpacaは要求に記号の一覧を使う。米国株で現在の一覧を使うのは要求対象を決めるためで、過去の同一証券性の証明にしない（[米国株の価格入力方針](reference/model-observations.md#us-current-price-policy)）。価格の照合とSECの発行体・開示の照合は別にする。原本の読取失敗は確認済み欠測に変えない。

L1の日次遷移は[日米共通の進行](../jobs/src/baibai_jobs/integration/market_l1_cycle.py)、選抜の版・時計は[共通ヘッダー読取](../engine/src/baibai_engine/machine_analysis/screening/selection_query.py)、査読順序は[共通の時刻判定](../engine/src/baibai_engine/investment_judgment/independent_review/lifecycle.py)に置く。各市場の正規入口から呼び出し、入口独自の同じ条件を増やさない。米国価格への新方針の適用は各入口の切替を別に確認する。

取得済み原本の同一性、原本の採用・計算に使ったルールの版、今回の読戻しの成否は別に扱う。ルールだけを変えたら同じ原本を再評価するが、再評価中の一時的な読取失敗で、その原本から採用済みの完全な結果を置き換えない。別の原本や正式な訂正、または根拠を読めたうえでの正当な欠測は、新しい入力として判定する。

境界を修正する試験は、成功例だけでなく「書込み前後で中断して再開」「次立会への更新」「別の時点・IDの入力」「本当にデータがない」のうち、変更で結果が違う対照を**次の正規入口**まで通す。新しいDB・バッチや過去版の再生成を前提にしない。

<a id="store-authority"></a>
## 何を正本として再開するか

取扱銘柄一覧と、価格・財務原本の時点は別の概念。米国株は[米国株の価格入力方針](reference/model-observations.md#us-current-price-policy)に従い、取得に使った一覧の来歴を保存・計算・提案承認の条件にしない。価格のシンボル、出所、通貨、調整基準、立会は確認する。発行体を特定する財務・提案の根拠は別に照合し、保存済み原本を推測で補わない。

| 欲しいもの | 正本と読取の境界 |
| --- | --- |
| 市場入力・機械分析・候補 | [現行ポインタ](../jobs/OPERATIONS.md#machine-publication)が指すLake release・Market・Runsを組で読む。Marketは所管する未移行原本・運用状態も持つ。Runsは市場ごとの現行GenerationとSelectionを持ち、過去の任意の版は持たない。[探索の使い方](reference/screening-runtime.md)。 |
| 経済原本 | [`indicators.sqlite`](../jobs/OPERATIONS.md#economic-acquisition) は経済L1の独立した正本。L2は同じ日次が読戻した経済DBから固定した[経済入力](../engine/src/baibai_engine/machine_analysis/generation/economic_inputs.py)を読む。 |
| 個別の原典・受領 | 提供元ごとの原本・受領記録、または所管SQLite。米国株の[無調整SIP日足](../engine/src/baibai_engine/data_collection/providers/alpaca_sip_native.py)はNY立会日別のnative受領で、Market/Runsへ系列を複製しない。指定した出典・受領を読み、後日の値で埋めない。 |
| 企業判断、Review、提案、進捗、台帳 | 独立した[`baibai.sqlite`](../jobs/OPERATIONS.md#application-db-を反映する)（App）。Operationは保存した対象・根拠・進捗から再開する。未保存の旧世代を現在の値で補わない。 |
| Webの表示 | [配信用の表示データ](../web/README.md#実装と配信)はAppと取得できたMarket観測から作る。単独の表示生成ではMarketが読めなくてもAppの内容を出せるが、未確認の時価は埋めない。`baibai-serving` のviewは派生物であり、正本ではない。 |

Lakeの公開は、今回の必須入力・必要範囲と同じ世代であることを確認する。前世代にあった任意データや古い開始日は公開条件にしない。再利用する原本の検証と、leaseによる公開権限・条件付き切替は別に保つ。

新規提案は今使う入力と必要な出典を確認し、過去の世代や判断の復元をしない。発行済みの最新提案と台帳はAppに保存されたものを読む。Machineの公開・読戻し、市場受領の確定、Webの反映、新規提案の受入は各々別であり、一つの成功を別の成功とみなさない。
