---
name: investment-judgment
description: 人間の依頼に合わせて調査対象を選び、普通株一株の価値と価格を検証する。銘柄評価と、明示依頼時の売買提案を区別する。
---

# Investment Judgment

ここは人間の依頼で始まる日本株の企業判断（L3）の手順。[米国株の調査・査読](../../../docs/reference/us-research-mvp.md)は別の入力と手順を使う。日次の観測と索引（L2）は比較に使う材料で、調査対象や買い注文を決めない。[投資方針](../../../docs/doctrine.md)に沿って[一株の価値と反証](../../../docs/reference/stock-assessment.md)を検証し、今の価格で割安かを示す。[具体的な購入条件](../../../docs/reference/trade-proposal.md)や資金の配分は、本人が求めた場合に限り別に扱う。

**「割安か、どれぐらいか」を調べる場合：** [日米共通の銘柄評価](../../../jobs/OPERATIONS.md#reviewed-opportunities)に進む。L2では個社と同じ世代の市場・業界の観測を読み、L3では原典から一株の見返りを評価する。執筆・査読には[判断のためのレポートの書き方](../../../docs/reference/stock-assessment.md#opportunity-report)を使う。App・台帳・正式提案は用意しない。

**従来の日本株の調査記録を扱う場合：** 以下の `investment-judgment` と `operation` を使う。正式な提案を依頼されたときに限って提案の保存へ進む。そのときの `<APP_DB>` は[Appの運用手順](../../../jobs/OPERATIONS.md#application-db-を反映する)を使う。

判断・査読の執筆YAMLでは同じmapping内に同名キーを置かない。読取エラー時は原稿の構文や重複を直してから再確認し、保存済み本文は書き換えない。

## 開始と固定対象

進行中のOperationは[現在の保存記録をIDで開く](#完了と再開)。過去の判断・旧形式は復元しない。新しい依頼は、新規発見・銘柄指定・保有点検の範囲を決め、現在確認できる入力から始める。

```bash
uv run baibai-engine investment-judgment selection-context \
  --request "${USER_START_REQUEST:?}" --scope discover_new \
  --db "${APP_DB:?}" --runs-path stores/screening/runs.sqlite
```

新規発見では、今買う一株の価値が価格を上回り得る理由から[探索の問い](../../../docs/reference/screening-runtime.md#candidate-discovery)を選ぶ。利益成長が再投資後も一株の稼ぎに残るかと、帳簿資産が負債等を差し引いて株主に返るかは別の問い。同じ問いでは前提をそろえて会社を比べるが、異なる問いを共通の点数に換算しない。ページの先頭、該当する問いの数、調べやすさだけで対象を選ばない。

銘柄コードを先に知る必要はない。最初の出力の `repeat_command_args` で公表物と情報締切を固定し、問いの `append_args` を付けて会社を見る。続きは同じ基本引数に `next_args`、個社の内訳は問いの引数の**代わりに**行の `detail_args` を付ける。詳細に返るのは保存した索引行・モデル等であり、原典を今回確認したことにはならない。

開示資料を基にした資産の問いで株価水準によって調べる範囲を絞るときは、同じコマンドに `--discovery-question reported_assets --reported-pbr-max <倍率>` を指定する。赤字やテクニカル未生成でも、当時の財務に正の推計簿価と価格・株数基準が揃えば調査できる。別の記録に価格日の矛盾があれば比較不能とする。上限は閲覧条件で、買値や普遍的な基準ではない。各行の市場・業種中央値は**閾値適用前**の他社の観測。揃った株価日だけの比較と、簿価の期末・算出法・連単・会計基準まで揃う比較を分ける。標本なしを市場で補わず、違う事業や拘束資産・負担も調べる。値動きは下記の価格観測から別に読む。

日本の指定銘柄は探索の問いに合致していなくてよい。`--scope specified_stocks` に `--ticker` を繰り返せば、10社でも同じ公表物の入力を並べて比較できる。対照だけを加える照会は `--compare-ticker` を使う。現行の新規・指定調査では、1件に固定できるのは深掘り最大3社と、別の対照最大3社。10社すべてを深掘りするなら、各組を完了した後、同じAppで次の組を別のOperationとして開始する（例：3・3・3・1社）。枠外や未調査を経済的な見送りに数えない。資金配分も依頼された場合に限り、組をまたいで同じ現金を二重に配分しない。保有点検は `--scope review_positions` で新規調査と分ける。

定期の保有点検では、現在の台帳、確認できる価格、最新の開示、株式の権利と代替案を使う。台帳未確認は保有ゼロではない。全売却後の買い直しに以前の取得条件を引き継がない。前の提案は、継続点検の明示依頼がある場合や現在も有効な条件を確認する場合に限り、Appの保存済み記録を読む。

今回の採否を変える原典と問いを選び、対象別に `research_question` に残す。例えば配当の原資や普通株主に残る権利を確認する。事実や仮定が変わったら現在の根拠で独立Reviewへ進み、材料が増えないなら古い案を再発行したり、原価からの損益だけで判断を改めたりしない。

入力不足なら `--discovery-question input_gap`、発行時の索引で経済仮説が立っていない会社なら `outside_display` を選び、同じ個社比較へ進む。[二つの問いの条件](../../../docs/reference/screening-runtime.md#入力不足と品質)を参照する。仮説の反証と同業・地合いの影響から一株の価値を検証し、[評価](../../../docs/reference/stock-assessment.md#uncertainty-and-decision)と[提案](../../../docs/reference/trade-proposal.md#wait-paths)へ渡す。入力未確定・執行不可と、価値は推定できても価格・損失・代替に見合わないことは別。

再訪は`company-research catalog/get`と[振り返り](#判断の振り返り)を有限に読む。catalogの続きはknown_atを固定しnext_after_tickerを使い、未review Research/review済みpair、空/unreadableを分ける。

たとえば相場全体の下げと個社だけの下げを区別したいときは、同じGenerationから必要な価格観測だけを私的JSONLに取り出せる。特定の問いに出ていない会社も比較できる。下落の大きさは買い順位ではなく、事業価値も一緒に落ちたか検証する手掛かりである。

```bash
(
  out="${PRIVATE_JSONL:?私有の出力先を指定}"
  tmp="$(mktemp -- "$out.XXXXXX")" || exit
  trap 'rm -f -- "$tmp"' EXIT
  uv run baibai-engine technical-analysis saved \
    --generation-id "${GENERATION_ID:?}" --all-stocks \
    --section market_context.price_path_relative --section market_context.relative \
    --runs-path stores/screening/runs.sqlite > "$tmp" && mv -T -- "$tmp" "$out"
)
```

`--all-stocks`は当世代のstock plan、個社は繰返しの`--ticker`を使う。`--section MODEL.SECTION`で問いに必要な観測を選ぶ。上の例は指数・同業との比較。自社の移動平均・モメンタムなら `technical_analysis.moving_averages`・`technical_analysis.price_momentum`、変動・流動性やタイミングなら `market_context.price`、BB・RSI・価格経路など、[期間・価格基準と限界](../../../docs/reference/model-observations.md#technical-analysis)の合う欄を読む。

`relative`の実在bar窓と`price_path_relative`の同一端点比較（R20は共通calendar）は区別し、必要な観測がなければ不明とする。旧世代は復元せず、必要な価格原本だけを確認する。

各行のGeneration・subject・モデルrevisionで元結果へ戻れる。`price_context`の株価日/鮮度と、選んだセクション内の期間・欠測を合わせて読む。`missing_models`は当世代planと照合し、`not_recorded_sections`をnullや0に置換しない。失敗したcommandの途中出力を完全な全社結果として使わない。

調査へ進むときは、元依頼・情報締切・入力IDを保つResearch Selectionを作る。対象ごとに選定理由・最初の問い・主要リスクを記し、必要な対照は別に指定する。裏付けが見当たらず対象を選ばなければ、その理由を残し、件数を埋めない。不足時は必要な範囲だけ取得を検討し、資料がないだけで割高としない。新しい共通市場判断は[市場判断skill](../market-context-assessment/SKILL.md)へ。

`WORKSPACE` には今回の依頼専用の作業先を指定する。同じ日に別の調査を始めるときも、完了済みの作業先を再利用しない。

```bash
uv run baibai-engine investment-judgment prepare \
  --selection-file "${SELECTION_JSON:?}" --db "${APP_DB:?}" \
  --workspace "${WORKSPACE:?}" --runs-path stores/screening/runs.sqlite
```

prepareはResearch Selectionと開始材料をapplicationへ保存しdomain-inputs.yamlへ投影する。後発根拠はAssessment/Reviewへ追加しSelectionを変えない。完全結果は`operation --db <APP_DB> --format json show <ID>`のresearch_selection artifactが指すfull_result_refで読む。書込CLIの応答は操作ID・状態などのヘッダだけを返す。IDなしの`show`も履歴ヘッダのみ。固定証拠・進捗・結果の全文はIDを指定して読む。作業メモは `operation --db <APP_DB> checkpoint <ID> --note <NOTE>`。次手も更新する場合だけ `--next <NEXT>` を付ける。メモで固定入力・既存outcome・正式提案参照は変更できない。

個社の `external_assessment.monex_fiscal_eps` があれば、世代に固定済みの配信元・対象決算期・円/株・受領時刻を用いる。今期／来期のアナリスト予想、会社予想、目標株価、ローリング1年予想を取り違えない。欄なしは実世界での予想なしを証明しない。調査や提案のために原本の全件復元／再取得をせず、過去の判断へ後発データを足さない。

個社TradingViewは標準入力ではない。[L3の補助資料として必要な時だけ](../../../docs/reference/model-observations.md#tradingview)確認し、取得できなくても調査・提案を止めない。

nativeは保存descriptorから[固定reader](../../../jobs/OPERATIONS.md#jquants-native-operations)へ進みsummary/latestで代用しない。探索行がないこと、表示の省略、モデル未生成、値の欠測は別である。時点・Reading・保存範囲は[観測reference](../../../docs/reference/model-observations.md#judgment-use)に従う。

### 会社に未関連の共有材料を調べる

業界・社会・市場の問いに必要なら、選定時のGenerationを固定して共有subjectを有限に探し、明示した1対象だけ読む。会社との関連や調査対象を自動追加しない。

```bash
uv run baibai-engine investment-judgment shared-context \
  --generation-id "${GENERATION_ID:?}" --runs-path stores/screening/runs.sqlite
```

一覧から必要な対象を選んだときだけ、次の例で個別の内容を取り出す。

```bash
(
  out="${PRIVATE_JSON:?私有の出力先を指定}"
  tmp="$(mktemp -- "$out.XXXXXX")" || exit
  trap 'rm -f -- "$tmp"' EXIT
  uv run baibai-engine investment-judgment shared-context \
    --generation-id "${GENERATION_ID:?}" --subject "${SHARED_SUBJECT:?}" \
    --runs-path stores/screening/runs.sqlite > "$tmp" && mv -T -- "$tmp" "$out"
)
```

いずれの出力も読取に成功してから置き換える。失敗時に残る前回分を今回の結果に数えない。

これは指定runsからの追加探索で、applicationに固定した入力の[再開](#完了と再開)とは別である。元runsが不在・不読でも保存Selectionの断面はOperationから読めるが、未選定の共有材料まで保存されたとは限らない。追加探索の失敗を材料なしとせず、別Generationやlatestへ差し替えない。

一覧の続きは同Generationと`--after-subject <NEXT_AFTER_SUBJECT>`、件数は`--limit`で絞る。未記録scope・未生成・部分抽出を空の経済事実にせず、原subject/モデルrevision/時計・母集団・否定/条件・出典を保つ。追加材料は元Selectionを変えずResearch/Assessmentの根拠として扱い、会社への波及と価値仮定は別に検証する。

### 記事の原文へ戻る

新規調査は[発表元の見出しから原典を絞る](../../../docs/reference/stock-assessment.md#recent-news-research)。記事Lakeや原本一式の取得は不要。[既存Research](#途中成果の保存と再訪)の `sources[].ref` に原典URL、`retrieved_at` に実際に読んだ時刻（時差付き）を入れる。公表日で実読時刻を埋めない。`used_for` は読んだ箇所・公表時点・用途を記す説明欄で、CLIが原典を照合するわけではない。採った観測を `facts[].source_ids` で結び、対象期・母集団を残す。見出ししか読めない、締切以前の本文か不明などの不足は、`investigated_scope` と `unresolved_questions` に記し、事実に入れない。

今の判断に必要な保存原典があればその受領を読む。なければ発表元を確認する。現在のページを過去の発行時点と同じ本文とはみなさず、旧公表物の復元や全文・添付の一括取得はしない。私有原本・未公開の調査記録は公開ログに出さない。

## Company Research・Stock Assessment・Independent Review

同じworkspace/ticker/DB（保有はholding子workspace）で進める。

1. `stock-assessment-scaffold`へasofを指定し、[根拠とニュース](../../../docs/reference/stock-assessment.md#recent-news-research)を確認して執筆する。まず[統合した経済経路](../../../docs/reference/stock-assessment.md#analysis-domain-integration)を作り、Web提案の七観点にはそこへ効く支持・相反と不足を分解して記す。事業・成長・競争・懸念の前提を確かめるときは[外部見解との比較](../../../docs/reference/model-observations.md#public-research-reports)へ。主力成長と全社利益が食い違う時は[利益の橋渡し](../../../docs/reference/stock-assessment.md#segment-profit-bridge)を使う。PDF抽出失敗は原ページへ戻す。
2. `stock-assessment-evaluate <DRAFT>`で確認する。算術補助は`calculate`を使う。一時損益で割安判断が変わるときは[税前利益の感度](../../../docs/reference/stock-assessment.md#earnings-sensitivity)を照合する。
3. `independent-review-scaffold`から別作業者が[独立検証](../../../docs/reference/stock-assessment.md#independent-second-pass)する。
4. `stock-assessment-evaluate <DRAFT> --review <REVIEW>`でpairを確認し、`stock-assessment-promote`で保存する。

探索で選んだ対象は、選択時の同世代の技術・市場・財務/成長の観測と留保が、事業価値・価格経路・待機のどこへ効いたか、変化なしも含めて記す。価格回復と新しい事業根拠を分け、需要到来の遅延は資金耐久・追加資本・普通株主帰属と併せて検討する。価格経路の不成立だけで事業仮説をbrokenにせず、小口や価格ストップで未成立の価値根拠を補わない。

公開買付け・株式併合・監理指定があれば、継続保有時の価値をそのまま使わず、会社・取引所の原典で買い手に残る権利と入金時期を確認する。提案執筆の保存原本・現在上限の読み分けは[監理・整理と買値の根拠](../../../docs/reference/trade-proposal.md#listing-and-price-basis)を参照。

同じ会社の同日評価が既にあるときは、先に元の評価と独立Reviewを確認する。今回の問い・権利・価格をなお支え、新しい重要材料がなければ、草案を作り直さず同じpairを下記の`record-assessment`でこのOperationへ明示的に結ぶ。同じ価格・権利なら、保有の有無で一株の割安判断は変わらない。事業・価格条件・取得権が変わった時や、同じ一次資料でも株主取り分の計算・仮定を訂正した時は、同日でも再評価する。別の日の古い判断を当日評価に読み替えない。

scaffoldの`--from-research-id`は元日付/ID/hash付き素材コピー、`--from-assessment-id`はAssessmentの差分refresh。併用せず、コピーを評価済みとしない。

### 途中成果の保存と再訪

`company-research scaffold --ticker <TICKER> --asof <ASOF> --db <APP_DB> --out <DRAFT>` はlatestまたは明示ID/hashからdraftを作る。調査範囲と追加/訂正/削除を編集し、`company-research save <DRAFT> --db <APP_DB>` の参照を `company-research get --research-id <ID> --sha256 <SHA256> --db <APP_DB>` で読み戻す。検索不発も範囲/残る問いとして保存できる。Researchの保存は査読・正式提案・注文ではない。

as_ofは情報境界で全内容の再検証日でない。元source/fact時刻を保ちコピーを再確認/削除の安全認定にしない。stale priorはlatestと統合して再保存し、同ID同内容は元保存時刻を返す。文字列参照の自動検証は保証しない。中断は理由とResearch ID/digestを以下の未完記録へ残し、部分保存をreviewed/完了としない。

予定開示後は[解消した問いと残る不明](../../../docs/reference/stock-assessment.md#event-resolution)を原典で更新し、旧「発表待ち」や未確認項目をそのまま今回の結論にしない。

## Trade Proposal

日米とも、L3は採否を変える事実を先に定め、価格・決算・比較の根拠を調べる。最新値が未着なら、使える確定値に日付を添える。必要な資料が取れなければ、同じ発行体・対象期・定義の事実を発行体IRなど別の一次資料で確かめる。確認できれば元の経路の復旧を待たずに比較する。代替でも確認できなければ取得を再試行し、経済判断は出さない。取得失敗は未公表の証拠ではない。未公表と確認でき、開示内容で判断が変わるなら、見直す条件を示して保留できる。

日米とも、まず「市場のほかの機会と比べ、普通株一株が今の価格でどれだけ割安か」を根拠と反証とともに結論にする。新たな資金を投じられる前提で探す。保有済み、現金不足、一単元未満で具体的な注文案を出せなくても、個別の割安評価はそのまま伝える。本人の資金残高・投入額・ポートフォリオ管理はこの判定の外にある。

L2で選んだ個社に、L3で世界経済・市場動向（GI）を重ねる。七観点は買いの票ではない。例えば市場の下落で価格だけが下がったのか、需要・資金調達を通じて普通株主の取り分まで減るのかを見極める。その根拠で損益幅やシナリオの重みを変え、同じ材料を二度引かない。

通常の出力は、評価期間、割安度、現在価格からの一株の利益幅・損失幅（取得できる分配を含む）、地合いが個社に効く理由、見方が変わる条件。判断ラベルだけで終えず、確率に根拠があれば各シナリオの損益を加重して期待損益を示す。実績で校正できなくても、比較事例や具体的な裏付けがあれば「主観推定」と明記して確率と期待損益を幅で示してよい。裏付けがなければ確率は作らず、条件別の損益幅を示す。利益・損失の二通りで考える場合に限り、損益分岐勝率は「損失幅÷（利益幅＋損失幅）」。これは予想勝率ではなく、6〜8割も採用条件ではない。ここまでが銘柄評価であり、売買の指示は要らない。

本人から購入条件や配分についても明示的に相談された場合だけ、割安評価とは別の参考として扱う。最終的な投入額と個人として取るリスクは本人が決める。日米の候補、指値で待つ案、現金を残す案を同じ元手・期間・通貨で比べる。これは投資先の比較であり、口座残高の合算ではない。小口の初回購入や、発注前に額・条件を段階的に検討することはできる。現行の新規買付手続は未保有銘柄に限るが、それは約定後の同じ銘柄への追加買付を提案しないという執行上の制約で、割安でなくなったことを意味しない。日本株の[保存指値・数量](../../../docs/reference/trade-proposal.md#price-grid)と米国株の[一株のUSD評価上限](../../../docs/reference/us-research-mvp.md#隔離appに米国株の判断を保存する)を区別する。後者は発注指値や購入株数ではない。本人が指定した留保資金、税・費用・為替・最低売買単位はこの実行案にだけ反映し、注文・資金移動・約定を前提にしない。

購入方法の比較を求められ、今買う案と待つ案が競るときは、同じ元手・終期・通貨で、買う／見直し期限まで待つ／現金を横に並べる。買う案は確認できる価格・費用・権利を反映し、基本・下振れ・上振れは根拠がある範囲で示す。指値待ちは[既存の待機比較](../../../docs/reference/trade-proposal.md#wait-paths)で未成立・一部成立・全量成立を比べ、残る現金を含める。決算などの公表待ちは指値待ちとは別。公表後に仮説・価格・取得権を確認して買う場合と、終期まで現金を続ける場合を分け、今の価格で後から買えるとは置かない。どちらも上昇を逃す幅と下落を避ける幅を今買う案と比較し、見直し期限と評価終期を混同しない。確率や約定を確認できないときは条件別とし、日足の安値だけで約定と扱わない。

割安に転じる価格と、本人が求めた条件で実際に買う価格は区別する。分析に要求収益率を使うなら、利益や終価に織り込んだ同じリスクをその率に重ねず、銘柄・期間・代替案に照らしてその率を選ぶ理由を記す。8%などを共通の足切りにせず、再評価の価格・前提・期限は注文や確約にしない。

`investment-judgment status --workspace <WORKSPACE> --db <APP_DB>`とOperationを読む。評価の保存直前に同じApp transactionで、Operationが進行中か、固定選定と対象が一致するか、保有対象なら現在も保有しているかを照合する。評価保存とOperation束縛は別transactionで、保存後の束縛失敗は`published_binding_unconfirmed`と保存した評価ID・Review ID・core hashを返す。現在のOperationと保存済み原本を確認し、進行中でそのpairを採る場合に限り、再発行せず`operation --db <APP_DB> --format json record-assessment <OPERATION_ID> --assessment-id <ID>`で結ぶ。別の作業場で再開して草案がなくても、`status`はこのOperationに結ばれた査読済み原本、または記録した未完理由を示す。原本が読めなければ参照を確認し、最新の同銘柄に差し替えない。執筆ファイルがあればその審査状態とOperationに実際に結んだ結果を区別する。ローカルのpairが別途発行済みでも、参照を明示して結ぶまではこの案件の結果にならない。完了案件の原本は書き換えない。

判断に必要な資料の取得・検証が失敗し、代替経路でも回復できない対象は、Operationに取得失敗を明記する。実在する無取引・完全受領後の未返却、開示前の事業不確実性、判断を変えない補助資料の不足は取得失敗ではない。選定を勝手に補充しない。

```bash
uv run baibai-engine operation --db "${APP_DB:?}" --format json record-unfinished \
  "${OPERATION_ID:?}" --ticker "${TICKER:?}" --acquisition-failed --reason "${REASON:?}" --ref "${REF:?}"
```

取得失敗を「保留」や「見送り」に置き換えない。他の銘柄の調査・査読は続ける。必要な資料を取り直すか、独立に確認した代替資料で判断できたら、その査読済み評価を同じOperationに `record-assessment` で結び、元の比較を続ける。

- **同じ資金を配分する比較**：未回復の銘柄を黙って外さない。残る候補の評価を先に進めても、比較全体の採否・配分は確定しない。対象を絞る必要があるなら依頼範囲を確認し、外した候補は未評価と明記する。その候補に使い得た資金を他へ回したり、待機の機会費用をゼロにしたりしない。
- **それぞれ独立した依頼**：未発行の案件を続けられないときは `operation complete --acquisition-unresolved` の `--result` と `--next` に未回復の理由と再着手条件を残す。保存済みの調査は消さず、確認済みの銘柄は現在の入力を使う別の明示案件として進められる。未回復だった銘柄は、原本を確認でき次第、現在の根拠で新しい明示案件として調べる。別案件の発行を元の比較全体の完了に数えない。発行済みの案件は通常どおり正式IDを指定して完了する。

通常の提案はcontextから作る。context / check / publish / preview には現在のApp・Marketを使い、価格・立会・商品区分はそれぞれの根拠で確認する。最新の取扱銘柄一覧は照会対象を決めるためのもので、対象立会や過去の一覧の版・ID・時刻との一致で提案を止めない。現行CLIの任意引数 `--current-listing-master` を渡さず商品区分が未確認なら、確認できない実行条件だけを区別する。価格や判断を未確認へ戻したり、旧一覧を探して差し替えたりしない。同一ID・同一内容での発行再試行は保存済み提案を返す。

```bash
uv run baibai-engine investment-judgment trade-proposal-context \
  --operation-id "${OPERATION_ID:?}" --proposal-id "${NEW_PROPOSAL_ID:?}" --out "${DRAFT:?}" \
  --db "${APP_DB:?}" --sqlite-path "${MARKET_DB:?}"
```

標準出力のcontextと任意の新規作業ファイルは同じ時点・IDの投影である。新規発行では、このcontextから原稿を起こし、固定元の流動性の期間を残す。旧原稿を転記せず、今も有効と確認した根拠と判断だけを書いて独立査読を受ける。既発行の本文・hashは変えない。前回の提案や本人報告は自動で調べ直さない。現在の監理指定と関連届出は、確認できた出典で読む。作者は固定全対象の行動・理由・再調査条件を[Trade Proposal](../../../docs/reference/trade-proposal.md)に沿って書く。相対強弱を理由にするなら[反対の読み](../../../docs/reference/trade-proposal.md#fixed-price-comparison)で価値・採否・次の確認のどれが変わるかを残す。

`trade-proposal-check <DRAFT>`の`unreviewed`は本文の事前確認で、正式保存ではない。評価のReviewとは別に、提案の内容Reviewerが本文とdigestを検証して[内容Review](../../../engine/src/baibai_engine/investment_judgment/trade_proposal/contracts.py)を記入する。`trade-proposal-publish <REVIEWED_DRAFT>`は発行時点の事実を改めて確認する。

本人から保有資産の配分を相談され、利確・配当・業種集中が競合するときは[資本回収案の比較](../../../docs/reference/trade-proposal.md#holding-allocation)で、維持と、同じ現金を別の組合せから回収する案を固定終値・同じ権利窓で突き合わせる。現金目標がなければ作らず、差が採否を変えるものだけを正式本文に残す。

新規購入の待機は、現quote未満の指値で買う意思が完成した`buy / wait_limit`、追加情報を見て採否を決める未完の`defer`、経済比較を終えて現金維持を選ぶ`no_action`を分ける。指値だけが魅力的に見えるときは、[未成立・部分成立・全成立と現金の同一元手比較](../../../docs/reference/trade-proposal.md#wait-paths)で確かめる。MA回復待ちを買い指値やstop注文へ変換しない。確認後は残期間・今後分配・新根拠・現在価格を見直し、共通要因の重複、流動性、残cashと他案を既存の比較へ結ぶ。値上がりだけで許容価格を上げず、投稿上の損切り率や保有比率を共通規則にしない。

再調査条件は、原典で確かめた単位・指標・比較期間で書く。事業・権利の仮定を見直す必要があるときは、採否を左右する一つについて、次のどの公表資料で何を確かめるかを示す（元評価への参照でよい）。公表の有無や時期が未定ならそう書き、注文期限や別件の発表日で埋めない。たとえば「複数案件が不採算」なら、すでに黒字の部門を「黒字化待ち」としない。案件の採算が非開示なら未確認とし、同じ部門の前年同期との利益率比較とは分ける。

全対象が理由/参照付きunfinishedで、公開済みProposalも束縛参照もない場合だけProposalを省ける。resultに確認範囲/評価未完、nextに未解決の問い/再調査条件を記す。reviewedや未束縛の公開済みProposalがあれば通常経路を使い、経済的見送り/保有判断をunfinishedにしない。0対象は選定理由を残し空Proposalなしで完了する。

## 判断の振り返り

明示依頼がある場合に限り、Appに保存済みの正式提案と記録を比較する。通常の新規・保有提案に過去版の照会は要求しない。記録のない過去の判断や世代は復元しない。

見送り件数に数えるのは、比較の結果として正式に発行した `no_action` だけ。保留（`defer`）、調査中、再取得待ちは含めない。日本株では `original_research_status` で評価済みと未完を分ける。米国株の `defer` には取得失敗と経済上の保留を区別する項目がないため、自由記述からその内訳を推計しない。

```bash
uv run baibai-engine investment-judgment judgment-retrospective changes \
  --after "${PREVIOUS_CHECK_WITH_TIMEZONE:?}" --known-at "${THIS_CHECK_WITH_TIMEZONE:?}" --db "${APP_DB:?}"
```

Appの読取時点で見える保存記録を、指定した保存時刻の窓で返す。開示日や新事実ではない。`next_after`は窓の終端で、確定順のカーソルではない。保存・発行が並行すると、前の窓に属する記録が読取後に確定して、次の窓から漏れることがある。

`changes`は正式発行時に本文と一緒に保存した項目索引を使う。空の結果は索引の整合性を保証しない。項目索引に触れるApp移行・修復では対象の提案IDを下記の`coverage`で照合する。本文と索引が一致しない場合は、整合を回復して同じ窓を読み直すまで`next_after`を採用しない。

保存・発行が並行した可能性がある場合や読めない記録がある場合は、前回の`--after`と`--known-at`を残し、保存の確定または不明点の解消後に同じ窓を再確認する。続けて読むときはその窓の`--after`まで戻して重ねてもよい。重複する受領は`kind`と`reference`全体（ID・ハッシュ、査読済み評価はReview IDも）で見分ける。どの窓が影響したか分からなければ、確認できている時点まで戻る。一定の重ね幅だけでは漏れを防げない。古い事実の再記述、違う仮説・権利、訂正された元提案を条件達成としない。

受領の有無にかかわらず、元項目が特定の決算で確かめるとした問いは[該当の開示](../../../docs/reference/stock-assessment.md#event-resolution)を原典で確認する。受領資料が同じ開示の同じ事実を扱っていれば一度の照合にまとめる。決算の公表だけで、同社の価格条件や市場・事業の別の前提まで開き直さない。該当項目の`coverage`を読み、当初の問いを変える根拠があれば下の`scaffold/save`で記録する。新しい材料がなければ同じメモは重ねない。

正式提案の振り返りは、先にその全項目を開く。発行時の理由・再調査条件（保留なら当初の障害と再開条件も）に並べて、後から何を比較し、次回に何を変えようと記録したかを読む。買いの価格は保存した指値と対象立会を組にして照合し、具体条件のない案に作者上限や後日の立会を補わない。

```bash
uv run baibai-engine investment-judgment judgment-retrospective coverage \
  --proposal-id "${PROPOSAL_ID:?}" --known-at "${CUTOFF_WITH_TIMEZONE:?}" --db "${APP_DB:?}"
```

記録なし、教訓だけ、比較しても未解決、作者が結論を書いた状態を分ける。どれも勝率・約定・新事実取得の証明ではない。たとえば元の資料を読み直して学んだことは有用でも、後日の企業実績を確かめたことにはならない。訂正された元提案を別の有効判断に数えず、同社でも別提案・評価だけの比較を付け替えない。確かめるべき項目は下のscaffoldへ、書かれた比較は返されたID/hashでgetし根拠を読む。次回変える点（または変えない理由）を定め、新しい根拠と価格で通常の調査・評価に戻る。未選定企業・未発行の調査や対照損益をここからは測れない。

同じ提案で採った案と見送った案を比べるときは、対象を入れ替えず、結果を見る前に始点と節目を揃える。各案の騰落と、元の投入額・単元・残る現金・その間に取得できる配当権を揃えた仮の配分は別々に示す。1単元に届かない案はその元手では現金のまま。各節目までに公表された資料だけで元の主張を再点検する。たとえば「売上と費用が一定なら粗利率何％で採否が変わる」という線を割っても、実際の売上・費用も変わっていれば、それだけで利益仮説が崩れたとは言えない。

当日限りの買い指値が届く価格だったかは、元の対象立会の正式発行後だけを見る。場中発行でも全日安値が指値より高ければ届いていない。安値が指値以下なら、取引所の時刻付き価格や、前場発行に対する後場の安値などで確認し、前後を分けられなければ不明とする。未到来の立会で代わりの日を使わない。指値以下の取引があっても本人の約定ではない。同社・同じ立会に複数の案がある比較は、各案を残し、発行件数と銘柄×立会の組数を併記する。

元条件の出発点が原典と違っていたら、後日の改善や悪化に数えず、元項目の比較メモでその解釈だけを訂正する。正しい次の問いを残し、一部事業の不確かさを会社全体へ広げず、他の事業のキャッシュで価格を説明できるかは別に検討する。

上期の上振れと、それを反映した通期上方修正を、先行き改善の別々の根拠にしない。上期実績は提案時に既知の直近の上期予想と比べ、下期に必要な利益の変化は、各公表時点で更新・据置が確認できる通期計画と同じ範囲の上期を組にして比べる。上期だけ先に修正して通期は精査中なら、「旧通期－新上期」は旧目標に必要な残額で、会社が示した新しい下期予想ではない。

元の判断と後日の事実を照合するときは、新しいファイルに下書きを作る。企業知識の更新はResearch、現評価の更新はrefreshで扱う。振返りのために新しいOperationやSelectionを起こす必要はない。

```bash
uv run baibai-engine investment-judgment judgment-retrospective scaffold \
  --proposal-id "${PROPOSAL_ID:?}" --ticker "${TICKER:?}" --asof "${ASOF:?}" \
  --db "${APP_DB:?}" --out "${DRAFT:?新規の下書き先を指定}"
```

評価だけを振り返る場合は `--proposal-id` と `--ticker` の代わりに `--assessment-id` を指定する。下書きが作れなかったら既存ファイルを保存しない。作成できた下書きの元判断・査読・固定台帳を読み、今回取り上げる理由、比較、次回に生かす点を書く。行動・hash・eventは手転記せず、評価だけの記録に採否・注文を補わない。執筆した原稿を確認してから保存する。

```bash
uv run baibai-engine investment-judgment judgment-retrospective save "${DRAFT:?}" --db "${APP_DB:?}"
```

Proposal由来の市場補助は、元Selectionのhashに一致する当時の投影だけを読む。旧記録の未保存と参照不可を分け、現在headや未記録時計で補わない。当時の反証・未知・伝達条件を見送り/待機理由と照合する補助であり、現在の鮮度や原判断の妥当性を再認定しない。

本人の非購入報告/提案訂正は元提案と別の受領記録として読む。提案全体への報告であり、個別銘柄の実行結果へ分配しない。補助contextは振返りの記録時刻までを返すだけで、当時既知やas_of内の事実を認定しない。報告/対象/受領時計を分け、対象時点未記録を推測せず、非購入をno_action・未発注・取消・未約定に変換しない。後から受領した報告は旧get/retryへ補完せず、新scaffoldで読み直す。

元主張の対象/条件/期と後日観測をexact文書内のsource/factで結び、比較理由を残す。支持/反証はその主張に限り、提案全体の勝敗ではない。同名source/旧supportedを今回確認にせず、不足は理由付きunresolvedとする。注文/約定/Reviewはcontext/lessonへ記し、架空Research sourceを作らない。台帳未記録はunknown、遅延報告は新scaffold/新IDで照合する。

後日値上がり/公表は当時の価格条件/未公表を反証しない。利益があってもbasis誤りは改善対象、受容済み不利経路の損失なら手順不変も正常。損益と判断過程を分け、次回変える/変えない確認と理由を残す。

as_ofは元発行日以降のJST情報境界で保存時計ではない。後日URL取得は当時既知/bytes不変を保証しない。同ID同内容は元記録、続きは新ID、訂正はcorrects_refとlessonの理由を持つ新draft。`judgment-retrospective list/get`で有限に再訪し、単一latestで結論にせずlessonを現在fact/買付条件へ転記しない。

## 完了と再開

```bash
uv run baibai-engine operation --db "${APP_DB:?}" --format json complete "${OPERATION_ID:?}" --proposal-id "${PROPOSAL_ID:?}" --result "${RESULT:?}" --next "${NEXT:?}"
```

完了時は現在の全対象・成果に一致する正式提案IDを明示する。既に訂正されたIDは使わず、最新への自動置換もしない。空選定または未発行で全対象未完の場合だけIDを省き、理由と次手を記す。同じID・結果・次手での再試行は元の完了を返す。具体的なbuyには注文条件が必要。価格上限を伴う[条件付きの経済判断](../../../docs/reference/trade-proposal.md#price-grid)は、注文・数量を確定せずに調査を完了できる。sellの条件不足のままの終了も注文条件を確定しない。completedは有限作業終了で、評価/提案完成・採否・注文・約定とは限らない。正本は`operation --db <APP_DB> --format json show <ID>`で読み、workspaceのincompleteと区別する。

進行中のV5だけをOperationに保存された[Research Selection](../../../docs/architecture.md#store-authority)から再開し、selection-contextで選び直さない。旧形式（V2–V4）の未発行作業は復元・変換しない。進行中の枠が空いていれば、最新Runsから `investment-judgment prepare` で新規に始める。保存済みの正式提案は書き換えない。

再開するときだけ、進行中のOperationの親workspaceを指定する。完了コマンドの続きとしては実行しない。

```bash
uv run baibai-engine investment-judgment prepare \
  --operation-id "${OPERATION_ID:?}" --db "${APP_DB:?}" --workspace "${WORKSPACE:?}"
```

保有銘柄の `holdings/<ticker>` は状態確認・執筆・発行に使い、再開先にはしない。生成済みの表示を修復する場合だけ `--force` を付ける。執筆中の原稿は保持される。DB commit後のfile失敗も返されたIDで再開する。別active workspaceを上書きせず、already_completedは戻さず、再依頼には新workspace/Operationを使う。取引/資金の報告は[Ledger](../ledger-record/SKILL.md)へ。

`company-research save`と`judgment-retrospective save`の`--out`は正本とは別の補助copy。保存後のexport失敗は終了codeを失敗のまま保ち、stdoutの`saved_output_failed`で保存済み参照と元記録時刻だけを返す。確認情報をprivateに保持し、同じcommand群の`get`へID/hashを渡して、新しい出力先に読み直す。新IDで保存し直したり、残った部分出力を完全な記録として使ったりしない。保存前の失敗では保存済みと報告しない。

## 提案訂正・人間の非購入報告

[提案の訂正と本人報告](../../../docs/reference/trade-proposal.md#提案の訂正と人間の報告)は別々の操作。誤った提案を訂正するときだけ、対象を確認して次を実行する。

```bash
uv run baibai-engine investment-judgment proposal-records --db "${APP_DB:?}" correct "${CORRECTION_DRAFT:?}" \
  --expected-latest-id "${EXPECTED_LATEST_ID:?}" --expected-latest-sha256 "${SHA256:?}"
```

本人から非購入の報告があったときは、提案を訂正せず、その報告だけを記録する。

```bash
uv run baibai-engine investment-judgment proposal-records --db "${APP_DB:?}" report "${HUMAN_REPORT_DRAFT:?}"
```

保存できた記録は元の提案IDで読み戻す。

```bash
uv run baibai-engine investment-judgment proposal-records --db "${APP_DB:?}" show "${PROPOSAL_ID:?}"
```

訂正が競合したら自動で再送せず、現在の提案を読み直す。同じID・同じ内容の再送は元の記録を返す。保存時刻はエンジンが付ける。
