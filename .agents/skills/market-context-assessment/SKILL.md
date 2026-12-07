---
name: market-context-assessment
description: 人間の明示開始から市場入力を固定し、重要な環境変化と含意を独立検証後に発行する。
---

# 市場環境判断（Market Assessment）

明示依頼で固定時点の水準・変化・反証/不確実性を個社の耐性・仮定・価格へつなぐ。L2の[Reading](../../../docs/reference/model-observations.md#reading)とは別で、日次更新/staleで起動せず第二正本にしない。章数/確率格子/scenario件数を課さず不足や小変化も扱う。

独自risk点・指数連動要求率・自動配分・一律業種除外/売却は[比較の結果](https://github.com/koumatsumoto/baibai-loop/blob/88dcc68d768bbedf85df91fcfe7e7e30f76d0ed8/reports/studies/2026-10-20-macro-risk-strategy/report.md)未採用であり、集約指数一般の無効や現在の市場状態の認定ではない。

## 売買判断への接続

市場判断には、実体経済・資金調達・株価の動きを分けて、反対の見方と再確認する観測を残す。市場・観測期間・情報締切を明示し、短期の反発と企業の評価期間を混同しない。その時点の相場観は保存した市場判断、恒久ルールは[Doctrine](../../../docs/doctrine.md#fact-analysis-separation)を正本とする。

日本株・米国株とも、採否を変え得るときだけ、個社の需要・費用・必要資金、または同じリスクに偏った複数案への影響を、根拠と反証とともに既存の調査・評価・提案へ渡す。同じ元手と終期で、今買う・待つ・現金を比べ、待って取り逃す場合も比較する。個社または配分への経路がなければ背景にとどめ、補助観測の欠測は未確認として調査を続ける。同じリスクを利益・倍率・要求年率に重ねて織り込まず、指数・業種・市場判断だけで候補順位や売買を決めない。

## 入力・作成・発行

[applicationの作業DBと反映手順](../../../jobs/OPERATIONS.md#application-db-を反映する)を使う。確認と発行は同じ作業DBを指定し、L2の指標公開ではL3の判断を反映しない。新しい変化の主張に出典を挙げるなら、欠測・取得失敗だけでは裏付けにならない。確認できなかったことは不確実性として残す。

1. 対象日as_ofと入力確定時刻known_atを固定し、保存Reading・市場/業種/個社状態と一次資料を読む。[補助観測](../../../jobs/OPERATIONS.md#判断直前の多市場補助観測)も時点/用途を守り、同じsource-handoffをreviewerへ渡す。
2. 個社への含意を記し、別sessionのreviewerがsource・因果・反証を確認する。数値/単位/日付/限定を保ち、新根拠/判断は再Review。最大3巡で未解決なら発行せず人間へ上げる。
3. Review PASSまたは人間のdraft承認後、known_atを保ち、初回発行直前の実時刻を本文のpublished_atに記録する。原稿を確認し、現在のheadを読んでから発行する。

`publish --check` の `context_id` はこれから発行する判断（`NEW_CONTEXT_ID`）。`head` の `context_id` は置き換える前の判断（`PREVIOUS_CONTEXT_ID`）。原稿の確認だけでは発行も独立査読も済んでいない。

```bash
uv run baibai-engine investment-judgment market-context --db "${APP_DB:?}" publish "${DRAFT:?}" --check &&
  uv run baibai-engine investment-judgment market-context --db "${APP_DB:?}" head
```

確認だけならここで終了する。発行する場合だけ、確認した原稿と直前に読んだheadを指定する。

```bash
uv run baibai-engine investment-judgment market-context --db "${APP_DB:?}" publish "${DRAFT:?}" --expected-head "${PREVIOUS_CONTEXT_ID:?}"
```

初回（headが `null`）だけは `--expected-head` とその値を省く。発行の成否が不明なら、`show` で新しいIDを読んで原稿と照合する。競合時にheadだけを差し替えない。再送する場合も同じID・本文・発行時刻を保つ。

```bash
uv run baibai-engine investment-judgment market-context --db "${APP_DB:?}" show --context-id "${NEW_CONTEXT_ID:?}"
```

特定の情報締切で個社調査に渡る判断は、発行の読戻しではなく `latest --asof` と `--known-at` で別に確認する。

```bash
uv run baibai-engine investment-judgment market-context --db "${APP_DB:?}" latest --asof "${ASOF:?}" --known-at "${AWARE_DATETIME:?}"
```

## 選択と履歴

新しい保存形式では、対象日がas_of以前で、実際の発行受付が照会のknown_atまでに済んだ一件を選ぶ。本文のpublished_atを前に書いても、発行受付を早めた扱いにはならない。旧本文は申告された時刻で照会・選定に現れることがあるが、当時すでに利用できたことを実受領で証明するものではない。週末の受付を対象日末で切らず、提供元の公表時刻を取得時刻に読み替えない。

個社判断へ渡す保存判断の情報締切は、その発行時刻や今回Selectionの締切とは別に読む。未収録の旧本文では不明のままとし、発行までの新情報を確認済みへ補完しない。旧Selectionの再開は元の固定投影を保持する。

exact ID/historyは保存本文・入力・引用・supersedesを検証し、新writer/cutoff/projectionで書換えない。旧抽出を新判断の必須構造にせず、旧runner入力がなければ本文の範囲だけを示す。latestは選択一件の不整合を旧値で埋めず、全L3履歴検査を前提にしない。
