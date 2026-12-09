# 米国株：保存済みの候補からUSD建ての提案を作る

米国株も、銘柄・現地の立会日・価格基準・出典を分けて読む。一株の価格評価は買付判断ではない。どちらも[保存する判断の種類](#隔離appに米国株の判断を保存する)を区別し、査読済みの内容を[Webの「売買提案」→「米国株」](../../web/README.md#表示の意味)で読む。原本や通貨は日本株と異なり、円台帳・注文・順位は共用しない。

[日次の取得・再開とRunsへの採用](../../jobs/OPERATIONS.md#米国株の日次入力)は運用手順、[価格・履歴の採用基準](model-observations.md#us-current-price-policy)はモデル仕様を参照する。本書では、保存済みの原本からUSD建ての分析を作り、独立査読を経て判断を隔離Appに保存する。価格条件が成立しなくても、発行体・対象期・公表時点を確かめたSEC原本から財務・成長の調査は始められる。[本番Appへの反映と配信確認](../../jobs/OPERATIONS.md#production-proposal-acceptance)は保存後の別工程。

リポジトリ直下で[開発環境](../development.md#手元で始める)を準備する。日次の入力が揃っているときは、Alpacaから取り直さず、保存済みの終値と選抜を使って[分析・査読](#usdの調査比較を査読して保存する正式提案は発行しない)から[提案の保存](#隔離appに米国株の判断を保存する)へ進む。必要な原本が足りないときだけ[手動取得](#手動で原本を用意するとき)を使う。

## Alpaca SIPの日足終値で比較する

通常の比較基準は引け後に受領した **Alpaca SIPの無調整日足終値（USD/株）**。米東部の実際の引け（短縮日を含む）、現在調査する銘柄の記号、日付、完全な受領を確認する。取得に使った一覧の版は終値の証拠にしない。出来高ゼロの足は採用しない。[取引所の公式終値](#nasdaqの公式終値を固定受領から読む)・最終約定・注文値・分割調整済み日足とは別。別日、別の株式クラス、IEXで補完しない。IEX診断の翌日受領条件は適用しない。

**通常の日次でL1に保存済みなら、日足を取り直さない。** `uv run --offline python -m tools.experiments.us_research_report retained-close --session "$SESSION" --instrument-id "$INSTRUMENT_ID" --venue "$VENUE" --ticker "$TICKER" --cutoff "$CUTOFF"` で、指定した立会日・証券ID・主上場市場・ティッカーに一致する1件だけを読み、出力JSONを原稿の `daily_close` にそのまま使う。これは価格の出典であり、選抜・割安判定ではない。
出来高ゼロや原稿締切後に受領した足は比較に使わない。

## USDの調査・比較を査読して保存する（正式提案は発行しない）

1. 一社の分析原稿に、ティッカー・上場市場（XNAS／XNYS／XASE／ARCX／BATS／TXSE）・株式クラス・CIK・USD・情報締切と作成時刻を記入する。現行銘柄は現在の市場・記号で特定し、会社・株式クラスはSEC等の原典で別に照合する。過去の取扱銘柄一覧を照合せず、最新一覧の初観測が引けの後でも、それ自体を価格依存提案の拒否理由にしない。
2. 当期の開示・対象期間・必要な反対材料を実際に読み、原典・読取時刻と結論を区別する。比較時は同じ元手・終期で基本／下振れの一株価値・取得権のある分配と無利息USD現金を比べ、前提を示す。未確認の数量・執行条件・円換算・税費用は含めない。必要な根拠がなければ `comparison: null` と未確認理由を書く。

   分配は、今買う株主が受け取れる宣言済み分と、将来の宣言を仮定した分に分ける。後者を織り込むなら、基本・下振れごとに1回当たりの額と回数を示し、査読時に `unresolved` の説明と試算額が矛盾していないか確認する。受取権が未確定であることと、試算に含めていないことは別。採否が変わり得るときは、[一株価値の算術](stock-assessment.md#scenario-arithmetic)に従い、終期・終価・受取対象の宣言済み分を固定し、未宣言分だけを外して同じ元手と比較する。
   同業との価格差が仮説なら、[同業より割安かの調べ方](stock-assessment.md#peer-valuation)に従う。一時損益が結論を変える場合は日米共通の[税前利益の感度](stock-assessment.md#earnings-sensitivity)を使う。比較先と原典の対象を `financial_evidence[].fact_and_scope` に明記し、`period_end` は観測済みの資料の対象期間末、将来の予想期末は本文で区別する。順位が変わる前提は `thesis` / `strongest_countercase`、比較しきれない範囲は `unresolved` へ。`comparison` は従来どおり現金との比較にだけ使う。
   倍率の違いで結論が変わり得る場合は、[評価モデルと期間](stock-assessment.md#valuation-model-choice)に従い、各ケースの終期利益・簿価等、分配とその取得権、比較終期を変えず、倍率だけを変えたときの同額現金との差を仮定欄に示す。入口倍率を据え置くなら分母の定義、実績・予想の別、対象期間の取り方と長さを揃える。揃わなければ入口倍率据置きとは呼ばず、基本ケースの倍率など作者の仮定を固定した感応度と明記する。
   買戻しや株式発行が一株価値を左右する場合は、[CFと終期資本](stock-assessment.md#capital-bridge)に従う。承認枠と実行を分け、同じ期間の実際の支出・調達額と普通株数の増減を根拠欄で照合する。現金と株数を終価にどう反映したかは仮定欄に示す。株式を保有し続ける株主への分配に買戻し額を加えない。
   集中が採否を左右する場合は、[事業集中の比較](stock-assessment.md#business-concentration)に従う。
   CompanyFactsが遅れていても、提出済みの10-Q／10-K等を使える場合がある。必要な1件だけ、調査締切までに日次取得済みの原文を次で私有ファイルに取り出す。SECへの再取得、R2への書込、提案の作成は行わない。

   ```bash
   uv run --offline python -m tools.experiments.us_research_report sec-filing \
     --cik "$CIK" --accession "$ACCESSION" --period-end "$PERIOD_END" \
     --cutoff "$CUTOFF" --output "$PRIVATE_FILING_JSON"
   ```

   提出番号・期末をSubmissionsと提出索引で、原文を発行体・受領時刻・SHAで照合する。JSONの `original_html` は資料として読む。`received_at` はシステムが原本を受領した時刻で、今回の読取時刻ではない。成功が証明するのは、正本が参照する、締切までに実受領した指定提出の原本を確認できたことだけ。必要な事実・株式クラス・比較期間が合うかは本文で確かめる。原本のバイトが残っていても、正本の参照がなければこの手順では未確認。この補助手順は提案の必須条件ではない。

   終値が確認済みでも、判断を変え得る事実をまだ確認できていない場合は次のように進める。

   - **一次資料で確認できた**：取得済みの原本や、SECの8-K添付・発行体IRなどの代替資料で、発行体・対象期・会計定義が合う事実を確認し、比較を続ける。代替できたら元の経路の復旧は待たない。原典と実際の確認時刻を記し、原稿の締切後に確認した事実であれば、新しい締切で分析し直して査読する。
   - **必要な事実が取得障害で残った**：HTTP 503などで取れず、代替でも確認できなければ、未確認の事実と再取得先を私有の調査に残し、必要な資料だけを取り直す。XNAS／XNYSの1銘柄で、提出済みの最新10-Q／10-Kの原本が必要なのに未保存なら、[運用者向けの個別SEC取得](../../jobs/OPERATIONS.md#米国株の日次入力)を使う。取得結果ではなく、`sec-filing` で調査締切までに受領した正本参照先の本文を読む。必要な事実を確認できるまで正式な提案は作らない。
   - **未公表と確認できた**：会社の公表資料でまだ出ていないと確認でき、その内容で判断が変わり得る場合だけ、適格な終値を根拠に、確認する条件を添えて経済上の `defer` とする。単に上のコマンドが失敗したり、CompanyFactsに該当行がなかったりしても、未公表とは判断しない。

   これは調査・査読の手順で、`proposal-digest` / `proposal-save` が非価格資料の取得障害と未公表を自動で区別するわけではない。

3. 別担当が原典、価格と権利、期間、反証、比較前提を読み、出力の `report_id` と `draft_sha256` に査読者・時差付き日時・`conclusion: "pass"`・確認内容を結び付ける。査読時刻は原稿作成時刻以降、保存時刻以前とする。[原稿と査読JSONの例](../../tests/tools/test_us_research_report.py)。CLIは資料の真偽や査読者本人を認証しない。

財務を起点に調べるときは、財務選抜のある発行分で `selection-context --market US` の `--discovery-question earning_power`（利益の伸び）か `--discovery-question operating_recovery`（営業の回復）を選ぶ。問いを省いた一覧は保存順で、先頭が割安順や調査の優先順を示すわけではない。

`universe` は保存済みの全対象、`input_gap` はテクニカル・成長・回復の判定に必要な材料が不足した対象を返す。当日価格のある普通株で成長の選抜条件を満たさなくても、引けまでの開示で前年の同じ四半期に比べて営業利益と利益率がともに改善していれば、回復の手がかりになる。発行体全体の同日株式時価が未確認なら改善幅を時価で測れないが、持続性を調べる価値があれば後述の銘柄指定で進む。点検結果だけを正式な選抜や割安の根拠にしない。引け後の開示は、評価時刻までに確認できれば価格に依存しない成長判定には使える。

`matched_count` は指定した問いの調査候補数（省略時は全候補）、`financial_candidate_count` は選抜全体の財務経路の候補数。`input_gap` の `subject_count` には候補も含まれる。いずれも、買付や見送りの件数ではない。

財務選抜を含む発行分では、同じ点検結果の `financial_coverage` に全対象の集計を出す。財務モデルの保存有無、成長判定の状態、判定材料の不足理由をモデルの有無別に確認できる。回復経路の不足は別集計とし、理由は一銘柄に複数付くことがある。モデルが保存済みでも、原本や比較期間が揃っているとは限らない。

通常選抜から選んだ銘柄は、`selection-context --market US` の `generation_id`・`screening_selection_id`・`selection_sha256` を原稿の `screening_basis` に記録し、四つの作成・保存入口へ同じ `--runs-path "$PINNED_RUNS"` を渡す。選抜が評価価格より遅れているときは、同じ出力の `price_session` も `screening_basis` に写す。原稿の締切までに発行済みで、作成・保存時に渡したRunsにもその評価価格日までに新しい米国選抜がない場合だけ使う。認証Webも、調査候補を選んだ価格日と評価の対象立会日を別々に表示する。評価には別に直近完了立会の無調整SIP等を照合する。選抜元の市場・ティッカーと候補の行を照合し、その行に保存済みのSECモデルがある場合は原典のCIKを確認する。作成時・保存時とも銘柄一覧を再取得・照合しない。銘柄指定で独立に調査する場合、選抜の参照やRunsは不要。

新規の `draft-digest` / `save` には固定したPaperのNY暦を渡す。`--calendar-proof` には取得の `calendar.json`、または[合成例の形式](../../tests/tools/test_us_research_report_daily_close.py)で固定した、`date_type=TRADING` の完全な実受領を使う。暦も価格も、URL・全文受領時刻・応答全文とSHAを後付けしない。

```bash
# 同じBashで、提案保存までこの価格の出典と選抜を使う。
PRICE_EVIDENCE=(--native-daily-close --runs-path "$PINNED_RUNS")
uv run --offline python -m tools.experiments.us_research_report draft-digest \
  "$DRAFT" "${PRICE_EVIDENCE[@]}" \
  --calendar-proof "$CALENDAR_PROOF"
```

`--native-daily-close` は、分析・提案の作成と保存のたびにR2から対象立会の保存済み日足を読む。
`FAIL US native daily close storage` なら、原稿を書き直したりAlpacaから取り直したりせず、このシェルの認可済みR2読取設定と保存原本を確認する。

この時点では保存しない。別担当が原稿と出力を照合し、`ANALYSIS_REVIEW` を作成したら、同じBashで次を実行する。

```bash
uv run --offline python -m tools.experiments.us_research_report save \
  "$DRAFT" "${ANALYSIS_REVIEW:?別担当の査読を指定}" --output "${REVIEWED:?査読済み分析の新規ファイルを指定}" "${PRICE_EVIDENCE[@]}" \
  --calendar-proof "$CALENDAR_PROOF"
```

固定受領した日足原本で作った原稿なら、上の配列の `--native-daily-close` だけを `--daily-close-proof "$PRICE_PROOF"` に替える。通常選抜によらず銘柄を指定して調査する場合は、原稿の `screening_basis` と配列の `--runs-path "$PINNED_RUNS"` をともに省く。この場合も、同じ証券の保存済み価格があれば `--native-daily-close` を使える。発行体の一次資料で会社と株式クラスを確認し、価格は同一立会の実受領日時と原応答の指紋まで照合する。選抜経由としては表示しない。

NYの日付が変わって取得時の暦が確認時刻をカバーしない場合、`draft-digest` / `save` に `--checked-calendar-proof "$CHECKED_CALENDAR_PROOF"` を追加できる。確認時点までに正規取得した別の暦で、最新の完了立会と引け時刻が変わっていないことだけを確認する。元の `--calendar-proof`、価格原本、原稿締切は置き換えない。提案の作成・保存入口は従来どおり、その時点の暦を `--calendar-proof` に渡す。

固定受領したAlpaca Paperの暦を使う場合は、上場市場を問わず `calendar_source_url` に [Alpaca Paperの暦](https://paper-api.alpaca.markets/v2/calendar)を記録する。XNAS・XNYSで別に確認した上場取引所の暦を引用する場合も、`--calendar-proof` は省略しない。

XASE・ARCX・BATS・TXSEで価格を使う場合は、保存済みL1または `result.json` 付きのSIP日足原本を使い、取引所の直接終値・Nasdaqオークション・IEXで代用しない。提案作成・保存は同じ価格の根拠・記号・立会・価格基準を照合し、一覧の版や旧IDは査読の追加条件にしない。価格が未確認の間は、価格・IEX・現金比較を入れず途中の分析を私有保存できる。

取引所から直接受領した場合や、価格を用いない途中の分析を隔離保存するときは `--daily-close-proof` を外す。通常取得できる価格を取らずに正式判断を保留として出す手順ではない。Nasdaqの公式値をSIPから採る場合のみ[別の証拠](#nasdaqの公式終値を固定受領から読む)を指定する。保存は私有新規ファイル。原稿を変えたら再査読する。表示用の本文も必要なら、未使用の私有ファイルへ出し `check-render` で原稿と本文を照合する。両方とも原本の再取得はしない。

```bash
(
  tmp=$(mktemp -- "${RENDERED}.XXXXXX") || exit 1
  trap 'rm -f -- "$tmp"' EXIT
  uv run --offline python -m tools.experiments.us_research_report render "$REVIEWED" > "$tmp" &&
    ln -T -- "$tmp" "$RENDERED"
) &&
uv run --offline python -m tools.experiments.us_research_report check-render "$REVIEWED" "$RENDERED"
```

## 隔離Appに米国株の判断を保存する

[日米共通のL3の判断手順](../../.agents/skills/investment-judgment/SKILL.md#trade-proposal)に従う。価格以外の必要な事実が未確認の場合は、[上の調査・査読手順](#usdの調査比較を査読して保存する正式提案は発行しない)で、取得障害と未公表を分ける。経済判断まで進む場合は、方向と判断の信頼度を分け、選んだ案・最も競合する案・反証を `reason` と `revisit_when` に残す。低い信頼度だけを見送りに結び付けない。今買う・小口・待つ・現金の比較に円換算や日米の配分を含める場合は、正式な一株USD比較を置き換えず別に示す。 費用で優劣が変わり得るときは、買付手数料込みの同じ元手で比較し、売却する案では売却代金から手数料を差し引く。口座条件や買付余力が未確認なら条件別の試算とし、税・為替の前提は分けて示す。

- `buy` は本人確認した未保有の同一銘柄に対する条件付き購入。評価上限を保存した終値と比べ、価格が条件に達していない場合も区別する。評価上限は発注指値ではなく、数量・口座・残高は扱わない。
- **今の価格なら一株が割安か**を問うときは `price_watch` を使う。`price_conditional_value` の評価上限と確認済みの終値をUSD/株で比べ、上限以内なら「今の価格は評価条件を満たす」、超えていれば「どの価格なら満たすか」を答える。`watch` は一律の見送りを意味しない。
  市場の勢い・金利・業界環境がその一株の見返りを変えるなら、どんな条件で評価が変わるかを示す。確率の扱いは[共通の判断手順](../../.agents/skills/investment-judgment/SKILL.md#trade-proposal)に従う。比較に使うUSD現金は投資しなかった場合の基準であり、本人の口座残高ではない。保有の有無・資金額・購入数量は評価に要らず、実際にいくら配分するかは本人が決める。
- `hold` と `sell` は本人確認した同一銘柄の保有を前提とする。原仮説と査読済みの分析に含めた一次資料で維持・破綻を判断するなら、価格比較がなくても記録できる。残存の見返りを理由にする場合は、適格な価格と同期間のUSD現金比較で根拠を示す。
- `no_action` は、直近完了立会の適格な価格と同額のUSD現金を比較し、引け後の重要な公表・権利の変化まで確認したうえで投じない判断。`defer` は適格な価格を確認したうえで、未開示の事業情報など判断を変える不確実性が残る場合に理由と見直し条件を記す。比較を根拠にする場合の終期は、判断と保存の各NY日付より後にする。

### SIP根拠

価格が未確認の新規保留は、`proposal-digest` / `proposal-save` が `FAIL US proposal price unverified` で止める。分析は私有保存し、[不足した原本の取得手順](#現行対象の日足を作業用に取得する)に従う。取得に失敗した場合と、受領した応答に適格な足がない場合は区別する。いずれも価格を推定して公開せず、適格な終値が得られたら分析と判断を更新して別査読する。

新規の価格に依存する `buy`・`hold`・`sell` と `price_watch` には、直近完了立会のAlpaca無調整SIP日足が必要。保存済みL1（`--native-daily-close`）か固定受領原本（`--daily-close-proof`）で照合し、取引所ページのURLを書いただけの終値、IEX、前立会値は代用しない。XNAS・XNYSで価格に依存しない保有仮説の判断は、本人確認・一次資料と別査読で扱い、値付けや執行条件を示さない。それ以外の対象市場ではこの判断にも検証済みSIP日足が必要。既存の見送り・保留の署名は変えない。

買い・保有・売却では、本人が確認した市場・ティッカー・株式クラス・保有状態・確認時刻と判断の種類を `action_basis` に記して別査読する。確認内容・内部ID・原仮説や資料の私有参照を公開用の `reason`・`revisit_when` に転載しない。新規の本人向け `buy` では、現在のティッカーと主上場市場（MIC）に対応する商品区分を、[取引所の公表資料](https://www.nasdaqtrader.com/Trader.aspx?id=SymbolDirDefs)や発行体の開示で照合する。`ETF=Y` などでETFだと確認できた場合は[対象外](../doctrine.md#現在の非目標)とし、買いの提案には署名しない。`ETF=N` だけでは普通株とはいえず、ADRや区分未確認の銘柄も名前から判定しない。銘柄指定の調査や、市場・業種の観測に使うETFは別に扱う。

配信する `reason` には最も強い確認済みの反証と、それでもその判断にする理由を書く。別担当が原典を確認した一次資料1〜2件も簡潔に添える。反証が未確認なら、見直し条件と混ぜず何が未確認かを書く。

営業CFを理由や見直し条件に使う場合は、[日米共通のCFの扱い](stock-assessment.md#capital-bridge)を参照し、何を差し引いた値かが配信本文だけで伝わるように書く。原表で支払利息の区分を確認し、営業CFに含まれている場合は「営業CF（支払利息控除済み）から設備投資を引いた額」などと書く。査読メモにだけ補わない。

選抜に入った理由は調査の出発点であり、提案を支持する評価とは別。財務・成長など、最終判断を支える根拠や、投資仮説への重要な反証に関わる観点は、見送りも含めて `$DECISION` の `model_perspectives` に残す。分析の情報締切までに実際に確認した公開可能な資料名・該当箇所・確認日時と、その観点が判断にどう効いたかを `proposal-digest` の前に書き、判断と一緒に独立査読する。採否を左右する財務資料では、原典で確かめた対象期末も出典の `label` に添える（例：`10-Q 損益（対象期末 2026-10-02）`）。資料の確認日時 `observed_at` から期末を推測しない。根拠が不足した観点は「情報不足」として確認範囲と不足を書く。「対象外」は適用されない理由を示せるときだけ使い、未記録とは分ける。確認していない出典は補わない。七観点すべてを埋める必要はない。[観点の意味](stock-assessment.md#analysis-domain-integration)は日米共通。URLや私有メモは貼らず、旧原稿・日本株の観測・選抜結果で空欄を埋めない。既に発行済みの判断は変更しない。[原稿・公開項目の例](../../tests/tools/test_us_research_report.py)

金利・信用・為替・業界などが判断を変えるときは、[共通の市場判断の使い方](../../.agents/skills/market-context-assessment/SKILL.md#売買判断への接続)を参照する。米国株の署名対象には共有判断の別IDを追加せず、締切内の一次資料と個社への影響を既存の `model_perspectives` の `model: market_context`、または判断に効いた別の観点の行に所見・出典として入れる。共有判断を読めないことだけで調査や提案を止めない。

### 隔離Appを用意する

`PRICE_EVIDENCE` は分析時のまま、`CALENDAR_PROOF` は提案の確認時点をカバーする受領を指すようにする。新規Appで単独試行する場合だけ、未使用の私有パスを指定して `baibai-engine db init --db "$APP_COPY"` を実行する。本番データの受入には、初期化せず[現在の公開Appから取得した作業コピー](../../jobs/OPERATIONS.md#application-db-を反映する)を使う。

```bash
uv run --offline python -m tools.experiments.us_research_report proposal-digest \
  "$REVIEWED" "$DECISION" "${PRICE_EVIDENCE[@]}" \
  --calendar-proof "$CALENDAR_PROOF"
```

提案本文を別に査読してから保存する。価格の出典は変えず、暦は保存時点をカバーするものを使う。

```bash
uv run --offline python -m tools.experiments.us_research_report proposal-save \
  "$REVIEWED" "$DECISION" "$DECISION_REVIEW" --db "$APP_COPY" \
  "${PRICE_EVIDENCE[@]}" --calendar-proof "$CALENDAR_PROOF"
```

保存が成功したら、返された提案IDを同じAppから読む。IDが使用済みなら既存の提案を確認できるが、今回の保存成功や新規発行には数えない。

```bash
(
  set +x
  umask 077; set -o noclobber
  proposal_json="$(uv run --offline python -m tools.experiments.us_research_report proposal-show \
    --db "${APP_COPY:?}" --proposal-id "${US_PROPOSAL_ID:?読み戻す米国株の提案IDを指定}")" &&
    printf '%s\n' "$proposal_json" > "${PRIVATE_US_PROPOSAL_JSON:?未使用の私有ファイルを指定}"
)
```

分析査読と提案査読を使い回さない。提案ID・原稿SHAと元の査読済み分析を結び付け、保存時にも対象銘柄の価格と直近完了立会を確認する。休場日の再取得でも同一銘柄・同一立会なら同じ査読を使えるが、異なれば見直す。原本は保存済みの読戻しに不要。ID省略時は最新1件、該当なしは `null`（終了1）、DBや保存行の異常はエラー（終了2）。異常時に旧判断を代用しない。隔離Appの成功は本番配信・発注を意味しない。

次のNY立会が始まっても、直近の完了立会が同じなら、同じ価格と根拠の査読を使う。新しい引けを確認した後は、その価格で分析し直す。

後発の事実や価格を根拠に判断を変える場合は、その時点の根拠で分析と提案を別々に査読し、新しい提案IDで発行する。発行時点ですでにあった誤りが後から判明した場合は、判断の変更と区別し、元の提案ID・提案査読の `draft_sha256`・誤りの根拠を私有の作業記録に残す。米国株には正式な提案訂正の登録経路がなく、発行済み本文や査読は書き換えない。別IDで発行しても元の提案はAppに残り、訂正済みにはならない。

## 手動で原本を用意するとき

`uv --offline` は依存取得を止めるだけで、取得コマンドの通信を止めるものではない。ローカル取得は同じシェルにexportした `APCA_API_KEY_ID` / `APCA_API_SECRET_KEY` を使う。[認可済みの設定を読み込む手順](../../jobs/OPERATIONS.md#actions-write-boundary)に従い、同じAlpaca Paper口座でTrading CalendarとSIP Market Dataそれぞれの利用権を確認する。鍵・認証ヘッダー・原本はコミット、共有ログ、公開artifactに入れない。取得・保持・第三者配信は別の用途であり、認証Webであることだけで配信できるわけではない。[Alpacaの配信方針](https://alpaca.markets/support/redistribute-alpaca-api)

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

調査原稿の `daily_close` は対象の `sip_daily_close_fields` から作り、`--daily-close-proof` にはその銘柄を含む `capture.json` を指定する。日次取得の受領バッチは、調査・提案の作成と保存のどちらでも、同じ `result.json` に載った原本を使う。同じ記号・立会の価格は受領原本で確認する。照会時の取扱銘柄一覧の記録がある場合も価格の証明には使わない。比較には一種類の価格だけを書く。別の許可済み手段で固定した原本を使う形も[取得から保存・読戻しの例](../../tests/tools/test_us_research_report_daily_close.py)にある。SIP利用権の否認や証拠不足はIEXで埋めない。

### 暦だけが足りない場合

必要な日付を含む暦の受領が手元にあれば、そのまま使う。なければ、原稿の情報締切を決める前に、Alpaca Paperの鍵を設定した環境で次を実行する。NY当日までの暦だけを新規の私有ファイルに保存し、日足・銘柄一覧・R2にはアクセスしない。

```bash
uv run --offline --no-sync python -m tools.experiments.us_research_report calendar-proof \
  --output "$CALENDAR_PROOF"
```

この受領を過去の原稿締切に後付けしない。確認時にNY日付が変わった場合は、原稿の暦を残し、必要な新しい暦を別ファイルに取得する（後述の `--checked-calendar-proof`）。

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

手動で固定した分割調整済みのSIP系列は直近完了NY立会まで最大253立会を対象にできる。読む側は通信しない。全ページの受領が確定しないと採用しない。受領済みの一部に最新足がない場合は `missing_current` としてモデル・探索を保留し、取得できた銘柄は計算する。全件に最新足がなければ `no_current_prices`。履歴が足りない個別指標は未算出。個社の株価だけで使える探索条件を試し、日本株の指数・円売買代金の条件や順位を流用しない。この隔離試験はDB/R2への書込や選抜の発行をしない。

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

IEX（AAPL・GOOG・GOOGL・NVDA）とSIP（NVDA・KO）は、それぞれ指定日のサンプルだけを確認する。全銘柄の価格、保管・配信、SECや新規提案の受入を示すものではない。

## 最新のIEX観測だけを確認する

```bash
uv run --offline python -m tools.experiments.us_research_mvp --bundle "$MANIFEST" \
  --accept-iex-session "$NY_PRICE_SESSION"
```

固定束の各銘柄で、締切まで、かつ対象立会のNY翌日以降に受領した最新IEX観測が指定日に揃えば終了0。不備・欠落・日違いは1、引数やmanifest不正は2。当日受領を後日に読み直しても採用しない。このモードはSECや調査候補を判定しない。

## 許可済みの実受領を束ねる

IEX＋SECは固定原本の診断と調査の下調べに限る。`uv run --offline python -m tools.experiments.us_research_mvp` は合成例、`--bundle "$MANIFEST"` は私有の原本束を読み、`research_candidate` / `hold_for_evidence` を返す。`売買判断: 未実施（調査のみ）` は、査読済みの見送りとは別。IEX分割調整済みの観測20日分は平均・乖離の参考で、広域SIPや売買代金ではない。

- [Alpaca v2の日足](https://docs.alpaca.markets/us/reference/stockbars)は `DailyBarsQuery` の固定IEX要求と対応する全ページを整形せず保存する。実要求・応答URL、実際の全文受領・日時・SHAを記録し、終端欠落、部分応答、再保存時刻で補った束を使わない。
- [SEC Submissions / CompanyFacts](https://www.sec.gov/search-filings/edgar-application-programming-interfaces)と提出証拠を別受領。CIK・symbolの対応、提出書表紙の市場・株式クラス、実際に使用した提出の対象列を照合する。公表時刻不明なら受付時刻で埋めず、締切までに実受領した正規提出索引で確認できた事実だけを使う。索引のcontent系ヘッダーは実応答にある値をそのまま保存し、本文や長さの後付けはしない。
- `--compare-sec "$CIK" "$QUARTER" "$PRIOR_Q_START" "$PRIOR_Q_END" "$CURRENT_FY_START" "$PRIOR_FY_START"` は同じ10-Q/10-Q/Aの単独四半期と同期期首来の額を区別する。`--compare-sec "$CIK" FY "$PRIOR_FY_START" "$PRIOR_FY_END"` は10-Kの提出索引で当期を固定した連続通期比較。期間・科目・単位が揃わない項目は未算出。終了0は報告の作成だけで根拠の充足ではない。

### 入力例

`us-research-receipts-v1` の形状は[固定JSON・原本生成のfixture](../../tests/tools/test_us_research_mvp.py)、索引受領は同テストの `_native_index_bundle`。UTCオフセット付きの時刻と元の受領証拠を使い、欠けた `submissions` / `companyfacts` / `filing` を推測で補わない。合成fixtureを実際に受領した証拠として使わない。

## Nasdaqの公式終値を固定受領から読む

通常の日足比較に公式値は不要。Nasdaq上場（XNAS）で、同一銘柄・株式クラス・NY立会を別に確定し、SIP経由の[オークション原本](https://docs.alpaca.markets/us/reference/stockauctionsingle-1)を利用できる場合だけ、[UTP Q/M](https://www.utpplan.com/DOC/UtpBinaryOutputSpec-4.1b.pdf)の無調整公式値を使う。SIPアクセスはPaper鍵の有無や15分経過だけでは決まらない。

`NasdaqOfficialCloseQuery` の正規要求、実応答と全文受領時刻・本文SHA、同じ日の引けを含む区間、終端ページと一意のQ/Mを照合する。受領JSON・元の応答は分け、`read_nasdaq_official_close` → `sip_official_close_fields` で `official_close` に写す。[形状と拒否条件の例](../../tests/tools/test_us_research_report_sip.py)

日足の代わりにこの公式値を使う原稿は、作成・保存の四つの新規入口で、日足の価格引数の代わりに `--sip-proof "$AUCTION_RECEIPT" "$AUCTION_ORIGINAL"` を使う。既存の読戻しや取引所から直接受領した公式値にこの引数は不要。本番で初めて使う場合は、同じ提案ID・原稿SHAとこの価格種別を配信・認証Webで確認する。
