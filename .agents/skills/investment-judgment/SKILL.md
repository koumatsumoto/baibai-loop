---
name: investment-judgment
description: 日本株・米国株の割安候補を一次資料と地合いから調べ、一株当たりの見返りと反証を独立査読して公表する。
---

# 銘柄を調べる

成果物は現在価格での**一株当たりの割安評価**。投じる資金、保有比率、注文条件は扱わない。評価と実際の売買をつなぐ自動処理はなく、本人から報告された事実だけを[台帳](../ledger-record/SKILL.md)に記録する。

## 問いを選び、企業の原典に当たる

L2で個社と同じ世代の市場・業界の観測を読み、L3で一次資料から一株の見返りを評価する。執筆・査読は[日米共通のレポートの書き方](../../../docs/reference/stock-assessment.md#opportunity-report)に従う。

1. 新規発見では[日米共通の手順](../../../jobs/OPERATIONS.md#reviewed-opportunities)で同じRunsの候補と観測を読む。銘柄指定なら選抜を待たない。企業の開示・株式クラス・現地通貨の基準価格を先に確認する。例えば、利益の回復で普通株主の取り分はどこまで増え、その回復を今の株価はどこまで織り込んでいるか。原典で確かめられる問いを一つ選ぶ。
2. [企業調査の観点](../../../docs/reference/stock-assessment.md)で資料の対象期間と株主への帰属を確かめる。会社計画と自分の仮定、無調整の価格と分割調整済みの観測を混ぜない。[米国株の原典と価格](../../../docs/reference/us-research-mvp.md)も同じ考え方で扱う。
3. 同じ株式・通貨・期間で上振れ、下振れ、買い手が受け取れる分配を比べる。市場環境の変化が利益・資金調達・倍率にどう効くかを示す。重みの根拠がないときは確率を作らず、条件別の損益幅と判断が変わる条件を示す。
4. 別の担当が価格・権利・単位、主要な原典・仮定を照合し、[結論を覆す仮説](../../../docs/reference/stock-assessment.md#uncertainty-and-decision)を独立に試す。[保存・公開・同じ版の読戻し](../../../jobs/OPERATIONS.md#reviewed-opportunities)までが通常の経路。未確認の事実は残すが、保有や余力を理由に割安判定を変えない。

### 会社に未関連の共有材料を調べる

`MARKET` に対象市場（JPまたはUS）を指定し、`uv run --offline --no-sync baibai-engine investment-judgment shared-context --market "$MARKET" --generation-id "$GENERATION_ID" --runs-path "$PINNED_RUNS"` で同じ世代の一覧を読む（既定20件）。続きがあれば `next_after_subject` を `--after-subject` に渡す。本文を読むときは `--after-subject` を外し、一覧の `subjects[].subject` を `--subject` に渡す。

初回の一覧が空でも、`scope_status` の `recorded`（共有対象なし）と `not_recorded`（対象範囲が不明）は区別する。本文の `not_generated` は対象だが未生成のモデルを示す。市場・業界の動きが個社の損益にどう響くかは、同業というだけで判断せず、対象製品と地域を一次資料で確かめる。[共有観測の読み方](../../../docs/reference/model-observations.md#judgment-use)を参照する。

### 記事の原文へ戻る

[直近ニュース・カタリスト](../../../docs/reference/stock-assessment.md#recent-news-research)に沿い、見出しから原公表元を特定して本文の該当箇所を確認する。取得時刻と公表時点は別で、転載は独立した出典ではない。私有原本や認証用URLを公開せず、確認できない材料は事実として使わない。
