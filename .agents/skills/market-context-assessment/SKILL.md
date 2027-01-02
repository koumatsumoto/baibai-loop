---
name: market-context-assessment
description: 人間の明示開始から市場入力を固定し、重要な環境変化と含意を独立検証後に発行する。
---

# 市場環境判断（Market Assessment）

明示依頼で固定時点の水準・変化・反証/不確実性を個社の耐性・仮定・価格へつなぐ。L2の[Reading](../../../docs/reference/model-observations.md#reading)とは別で、日次更新/staleで起動せず第二正本にしない。章数/確率格子/scenario件数を課さず不足や小変化も扱う。

## 個社の割安評価への接続

市場判断には、実体経済・資金調達・株価の動きを分けて、反対の見方と再確認する観測を残す。市場・観測期間・情報締切を明示し、短期の反発と企業の評価期間を混同しない。その時点の相場観は保存した市場判断、恒久ルールは[Doctrine](../../../docs/doctrine.md#fact-analysis-separation)を正本とする。

日本株・米国株とも、市場変化が個社の需要・費用・調達資金・倍率にどう伝わるかを確認する。損益やシナリオの確からしさを変える経路だけを、根拠と反証とともに銘柄評価へ渡す。伝達経路がなければ背景にとどめ、指数の騰落だけで割安判断を変えない。同じリスクを利益・倍率・要求年率に重複して織り込まない。指数から要求年率を一律に決めたり、業種の除外や資金配分、売買を決めたりしない。

## 入力・作成・発行

[applicationの作業DBと反映手順](../../../jobs/OPERATIONS.md#application-db-を反映する)を使う。確認と発行は同じ作業DBを指定し、L2の指標公開ではL3の判断を反映しない。新しい変化の主張に出典を挙げるなら、欠測・取得失敗だけでは裏付けにならない。確認できなかったことは不確実性として残す。

1. 対象日as_ofと入力確定時刻known_atを固定し、保存Reading・市場/業種/個社状態と一次資料を読む。[補助観測](../../../jobs/OPERATIONS.md#判断直前の多市場補助観測)も時点/用途を守り、同じsource-handoffをreviewerへ渡す。
   世界経済から取引戦略を見直す場合は、[世界経済の観測配信](../../../jobs/OPERATIONS.md#世界経済の観測配信)の固定読戻しと `market-context world-input` を使う。必要な行に限り、例えば `--macro US policy_rate 2026-12-21`、`--capital US portfolio 2026-04-01`、`--trade JP US import lpg 2026-11-01`、`--trade-index JP WORLD import 2026-11-01`、`--tic domestic_long_term 2026-10-01`、`--fx USD 2026-12-31`（実観測日・円/外貨1単位、ECB参照値で約定値ではない）、`--credit fred-drtscilm 2026-10-01`（確認済みの明示観測座標だけ）、`--macro IN real_exports_qoq 2026-07-01`（実質財・サービス輸出）、`--orders jp.machinery_orders 2026-10-01`（名目季調月次の明示観測だけ）、`--wage real 2026-10-01`（既存の実質賃金指数の明示観測だけ）、`--personal-amount dpi 2026-11-01`・`--personal-amount pce 2026-11-01`（米国の個人所得・消費、各原系列の観測だけ）、`--policy EVENT_ID "原文の事実ラベル"` で同版の実座標を選ぶ（反復指定可）。選択時の `input` を既存の `inputs` に、対応する `input_id` を主張の `source_ids` に記し、`selections` の原本・時点・定義を同じ査読へ渡す。同じ固定World内の日米市場観測は、`--market jp.10y 2026-12-30` のような実観測日、または `--market household_consumption 2026-10-01`・`--market housing_starts 2026-11-01`・`--market existing_housing_volume:national_total 2026-09-01` のような既成比較の終了月（四半期は原観測開始日）を指定できる。存在しない座標を補わず、固定World本文SHA・経済正本SHA・実受領時刻で結ぶ。基礎系列の現行登録URLは過去の採用原本証明ではない。
   市場全体に実質的な波及がある外部事象は[直近ニュース・カタリスト](../../../docs/reference/stock-assessment.md#recent-news-research)に沿って判断する。世界の事実からまず戦略上の仮説を立てる。例えば証券純流入の増加は個社の借換改善を示さず、借換残高・満期・金利の調査を優先する。月次TICの混合純流入は長期証券取得と保管・銀行負債の変化を含み、四半期BOPの証券投資・直接投資や米国株の外国投資家純買いと同義ではない。原表の方向・部門・月を明示する。貿易の数量・円建名目額や貿易価格指数は企業個別の売上・仕入価格ではない。輸入の制度税率は支払額ではなく、実原産地・調達条件・在庫・転嫁と普通株主現金を調べる条件になる（[NIKE事例](../../../docs/reference/world-economy.md#国策産業限定採録)）。`changes` に確認済みの変化と少なくとも1件の利用可能な入力ID（定性的な公式事象は `primary_source` と原典参照でよく、数値系列は必須でない）、`counter_evidence` と `uncertainties` に別の見方・未確認・欠測、`implications` に条件仮説と個社調査で反証する経路・次の事実を書く。観測事実を引用なしで新規発行しない。対象外の世界観測は添付しない。市場判断は調査の入口であり、戦略マップの恒久条件や固定ラボを自動変更しない。
2. 個社への含意を記し、別sessionのreviewerがsource・因果・反証を確認する。数値/単位/日付/限定を保ち、新根拠/判断は再Review。最大3巡で未解決なら発行せず人間へ上げる。
3. Review PASSまたは人間のdraft承認後、known_atを保ち、初回発行直前の実時刻を本文のpublished_atに記録する。原稿を確認し、現在のheadを読んでから発行する。

`publish --check` の `context_id` はこれから発行する判断（`NEW_CONTEXT_ID`）。`head` の `context_id` は置き換える前の判断（`PREVIOUS_CONTEXT_ID`）。原稿の確認だけでは発行も独立査読も済んでいない。

```bash
uv run baibai-engine investment-judgment market-context --db "${APP_DB:?}" publish "${DRAFT:?}" --check
```

確認だけならここで終了する。発行する場合だけ、同じ作業DBのheadを直前に読み、`PREVIOUS_CONTEXT_ID` に控える。

```bash
uv run baibai-engine investment-judgment market-context --db "${APP_DB:?}" head
```

```bash
uv run baibai-engine investment-judgment market-context --db "${APP_DB:?}" publish "${DRAFT:?}" --expected-head "${PREVIOUS_CONTEXT_ID:?}"
```

取得済みのAppで `head` が `{"context_id": null}` を返す初回だけ、`--expected-head` を省く。指定先にDBがなくても同じ結果になるため、作業コピーを確認できなければ発行しない。発行の成否が不明なら、`show` で新しいIDを読んで原稿と照合する。競合時にheadだけを差し替えない。再送する場合も同じID・本文・発行時刻を保つ。

```bash
uv run baibai-engine investment-judgment market-context --db "${APP_DB:?}" show --context-id "${NEW_CONTEXT_ID:?}"
```

## 個社調査の時点で使える判断を選ぶ

日米とも、`--model` なしの個社・共有観測を読む `opportunity evidence` に `--market-context-db "$APP_DB" --market-context-asof "$MARKET_ASOF_JST" --market-context-known-at "$KNOWN_AT"` をすべて付けると、同じ情報締切までにAppが受け付けた市場判断の要点を `saved_market_context_assessment` に一度だけ含められる。米国株でも市場判断の対象日は日本時間で指定し、NY立会日や価格日とは分ける。照合済みの固定Runsを使い、生成時刻から公開時刻を推定しない。該当判断がなければnull、実受付のない旧形式や不整合なら停止し、別版で補わない。指定しなければ従来の観測だけを読む。日本株の `selection-context` の個社詳細も既存の同じ要点を返す。本文だけを読むには、調査の市場判断対象日・情報締切を `latest` に指定する。

```bash
uv run baibai-engine investment-judgment market-context --db "${APP_DB:?}" latest --asof "${ASOF:?}" --known-at "${AWARE_DATETIME:?}"
```

`latest` は対象日が `--asof` 以前で、`--known-at` までに受け付けた最新の一件を選ぶ。例えば本文の `published_at` が17:59でも、受付が18:02なら、18:00の調査ではその前の判断を使う。該当する判断がない場合も、指定先にDBがない場合も `null` を返す。選んだ本文に不整合があっても古い判断で代用しない。

`show` は指定した一件、`history` は全件の保存本文を返す。履歴の先頭が調査時点で使えたとは限らず、本文からは受付時刻や差し替え関係を確認できない。受付時刻のない旧形式では申告時刻で選ぶため、当時の利用可否は断定しない。

金曜分を週末に受け付けた場合も、金曜末ではなく調査の締切と照らし合わせる。市場判断がどこまでの情報を含むかは本文の `known_at` で確認する。提供元の公表時刻を取得時刻に読み替えず、情報締切が不明なら発行までの新情報を確認済みとみなさない。
