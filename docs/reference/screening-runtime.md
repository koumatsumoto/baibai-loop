# 探索索引から調査対象を選ぶ

現行のScreeningSelectionは「何が価格に対して安い可能性を作るか」を調べるための索引。[日次統合](../../jobs/src/baibai_jobs/integration/models.py)が一つのModelGenerationから[普通株の観測](../../engine/src/baibai_engine/machine_analysis/screening/policies/discovery.py)を取り出して発行する。行があるのはその世代で対象だったという意味で、割安や買付可能を示さない。

当世代の計画にある普通株は、モデルが未生成でも母集団に残す。初回発行で別の集合に差し替えず、過去の発行物の範囲は後から書き換えない。

## 発行物を固定して読む

Runsで世代・選抜を読むときは市場を先に固定する。省略時はJPで、別市場のIDを明示しても混ぜない。USのテクニカル選抜は、取引所・Alpaca銘柄ID・シンボルを保持し、該当／非該当／判定不能と当日足の欠測を区別する。日本株の円建て評価や買付適格性ではない。日次統合はUSジョブの完了を待たず、固定時点までに届いたAlpacaの分割調整済み入力を一度確認する。USで新しく受理した世代は、候補が0件でも、同じRunsへ当該米国営業日で発行する。新しい有効入力がなければ直前のUSだけを同じ公表時刻・内容で引き継ぎ、JPに合わせて日付を進めない。米国の日次原本（未調整）とテクニカル用の短期窓（最長21立会日）は別の価格基準で、足りない長期指標を補わない。

US日次の原本保存と選抜の成立は別。対象立会の取引終了前に固定した米国銘柄一覧が必要で、現行マスターが更新された後に同じ日次を再実行しても、元の固定版がなければ作り直せない（`preclose_master_unavailable`）。その場合は次の適格な立会を待ち、取得済みの原本は残す。反対に、今日のマスター更新だけが失敗しても、必要な固定版と原本があれば前日分の選抜入力は作れる。追加取得の15分枠（日次開始から最大80分）は新たな取得・保存を開始する上限で、開始済みの通信を強制終了する時刻ではない。

[企業判断の開始手順](../../.agents/skills/investment-judgment/SKILL.md#開始と固定対象)で依頼の範囲・公表ID・情報締切を固定する。新規発見では、同じ問いに該当する会社を銘柄コード順に読める。複数の問いに該当する会社もある。ページ順や該当数は買い順位ではなく、比較のために開いた会社が調査・提案対象に自動で加わることもない。

日次から取得するRunsには現行の公表物だけがある。旧IDを指定しても現行の値では補わない。過去の提案はAppの[保存された判断](#case-evidence)で照合する。未保存の過去の機械結果を調べるなら、手元に保持済みの隔離Runsを `--runs-path` に指定して、その公表ID・対象の[保存行](../../engine/src/baibai_engine/investment_judgment/workflow/selection_query.py)を読む。

IDを省略した開始では、新規発見・銘柄指定・保有点検のいずれも、締切内の最新公表物に索引がなければ `unindexed_legacy_publication`、現行方式より古ければ `current_discovery_index_required` を返す。候補0社ではなく、別世代・当時の本文・台帳へ自動では進まない。新規発見で索引がない公表物を読むときは比較銘柄が必要。銘柄指定・保有点検でモデルだけを読むならGeneration IDを明示する。

保有点検では別に台帳が必要で、台帳未確認は保有ゼロではない。現在の台帳を事実時刻で再生するため、過去の約定を後から記録すると同じ締切の対象が変わり得る。

<a id="candidate-discovery"></a>
## 観測から仮説へ進む

利益が増えた会社なら、その利益が追加投資や買収の資金を差し引いても買い手に残るかを見る。簿価に対して価格が低い会社なら、どの資産が換金でき、誰に帰属するかを確かめる。会社の規模や業種、会計期間、株式の権利が異なる数字だけを比べて結論を出さない。

| 調べたいこと | 使う材料と限界 |
| --- | --- |
| 成長・営業回復、持続的な稼ぎ | 原期・前年・会社予想を分け、利益の符号と実額を確認する。増収から有機成長・投資収益を決めつけない。[開示と会計比較](model-observations.md#financial-periods) |
| 資産・資本異動・買い手の取り分 | 報告簿価は回収額ではなく、大量保有報告は発行会社の自己株確認ではない。原典で効力日・会社・株式basisを揃える。[資本・価格・配当](model-observations.md#capital-basis) |
| 価格差、活動、地合い | 銘柄・指数・実在の同業を分け、同一端点の価格と比較可能な窓を使う。未分類の「その他」は同業ではない。相対超過・調整価格は割安判定や発注価格ではない。[市場・業種の比較](model-observations.md#market-context-reads) |

同じ問いでも測定基準の異なる数値は混ぜない。例えば、対抗候補と同じ経路・variant・価格座標を選んだ `--price-coordinate-min` は閲覧条件であり、要求利回りや棄却基準ではない。値なしの相手を割高とせず、必要なら全母集団や個社へ戻る。[価格・事業座標の算出](../../engine/src/baibai_engine/machine_analysis/screening/policies/economic_path_inputs.py)を参照する。

価格座標の基準日はGenerationのas_of。株価は観測した終値日、財務は使った当期・比較期の資料の開示日を確認する。回顧用の成長モデルに後発訂正が含まれても、その訂正で基準日の座標を埋めない。後発訂正で当時の四半期値が確認できない場合や、同時訂正が矛盾する場合に、古い通期を好結果として復活させない。観測された赤字・0、真の項目未観測、金融業への利益率非該当は別。対象会社や価格を伴わない成長の調査は残し、後日の改訂を含む回顧として読む。全原本の当時版・分単位の市場時点を再現するものではない。新規索引だけ方式を更新し、既に保存した索引・案件は当時の内容で読む。

## 入力不足と品質

未取得、モデル未生成、企業への非該当、価格・分母の不足、既知の条件不成立を区別する。

- `input_gap` は、入力や価格の基準が未確定の会社を調べる問い。たとえば金融業で営業利益率が非該当なら、減収で増益成長の条件も満たさない会社を「営業利益率の取得漏れ」とは扱わない。一方、増収でも営業利益が未取得なら成長の判断は保留する。成長条件に合わなくても、比較できる同じ期間で営業利益と利益率の改善を確認でき、株数基準または価格日の確認だけで財務座標が成立しない場合は、不足理由を残す。財務座標・経路合致は作らず、過去の発行物も補い直さない。
- `outside_display` は、発行時の索引で `screening_lane` が `no_current_hypothesis` の会社を調べる問い。過去の画面に載ったかどうかは見ない。

同じ会社が両方に該当することがある。いずれも棄却や割安の判定ではない。[原典・時点・不足の規則](model-observations.md#source-owners)

<a id="case-evidence"></a>
## 保存された判断を確認する

索引を使って調査を始めると、[調査案件（Operation）に保存する選定原本](../../engine/src/baibai_engine/investment_judgment/workflow/case_screening.py)には、対象・明示した比較相手について発行時にあった行が残る。元の[GenerationとScreeningSelection](../architecture.md#store-authority)は別IDで、読取時に選び直さない。案件の情報締切や同世代のモデルを、再開時の最新値に差し替えない。

私有application DBのコピーでOperationをID指定して開き、保存選定・進捗・正式提案をたどる。対象0件、未完、査読後の見送りは異なる結果で、後日の取引・振返りは当時の判断の根拠ではない。

```bash
uv run baibai-engine operation --db <PRIVATE_APPLICATION_COPY> --format json show
uv run baibai-engine operation --db <PRIVATE_APPLICATION_COPY> --format json show <OPERATION_ID>
uv run baibai-engine operation --db <PRIVATE_APPLICATION_COPY> --format json selection-evidence <OPERATION_ID> --selection-sha256 <PUBLISHED_SELECTION_SHA256> --proposal-id <PROPOSAL_ID>
```

最後の例は[正式提案のIDと選定原本のSHAを照合する読取](../../engine/src/baibai_engine/investment_judgment/workflow/selection_evidence.py)。公開時と現在の運用用のSHAが違う場合、移行時に保存した原文と両方のSHAを照合できたときだけ、当時の本文が返る。提案がなければこの照合は不要で、`show` の保存内容を読む。私有本文や出力を公開しない。
