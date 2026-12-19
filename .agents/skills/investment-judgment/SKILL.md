---
name: investment-judgment
description: 日本株・米国株の割安候補を一次資料と地合いから調べ、一株当たりの見返りと反証を独立査読して公表する。
---

# 銘柄を調べる

成果物は現在価格での**一株当たりの割安評価**。投じる資金、保有比率、注文条件は扱わない。評価と実際の売買をつなぐ自動処理はなく、本人から報告された事実だけを[台帳](../ledger-record/SKILL.md)に記録する。

## 問いを選び、企業の原典に当たる

[投資方針](../../../docs/doctrine.md)に沿い、候補を見つけた理由と、一株の価値を裏付ける根拠を分ける。

1. 新規発見では[同じ世代の候補と観測](../../../jobs/OPERATIONS.md#reviewed-opportunities)を読む。銘柄指定なら選抜を待たない。企業の開示・株式クラス・現地通貨の基準価格を確認し、原典で答えが分かれば判断が変わる問いから調べる。例えば、利益の回復は一時的か。続くなら今の株価はどこまで織り込んでいるか。
2. [企業調査の観点](../../../docs/reference/stock-assessment.md#観測と根拠)で資料の対象期間と株主への帰属を確かめる。会社計画と自分の仮定、無調整の価格と分割調整済みの観測を混ぜない。[米国株の原典と価格](../../../docs/reference/us-research-mvp.md)も同じ考え方で扱う。
3. 今の株価に見合う条件を逆算する。例えば、PERを仮定して必要な一株利益を求める。これとは独立に、開示から通常の利益と現金回収を見積もり、[事業に適した方法](../../../docs/reference/stock-assessment.md#valuation-model-choice)で中心ケースを置く。
4. 同じ株式・通貨・期末で、買い手が受け取れる分配を含めて一株の損益を比べる。地合いが利益や資金調達、倍率にどう効くかを確かめ、[結論を左右する前提を改善・悪化の両方向で試す](../../../docs/reference/stock-assessment.md#uncertainty-and-decision)。[連動する前提は同じシナリオで扱う](../../../docs/reference/stock-assessment.md#analysis-domain-integration)。何がどこまで変われば見立てが逆転するか、何がまだ分からないかを切り分ける。重みを裏付けられなければ確率は付けない。
5. **結論は最後に決め、[原稿](../../../docs/reference/stock-assessment.md#opportunity-report)は何の会社かから書く。** 企業概要 → 個社に効くマクロ・業界の変化（該当時）→ 財務と成長 → 評価の根拠。各欄は短い1〜2文を目安に、競合との違いは割安判断を変える場合だけ挙げる。最も強い反証と次に見直す条件は別の欄に示す。
6. 調査だけなら評価を返す。公開も依頼された場合は、別の担当が[反対仮説を独立に検証](../../../docs/reference/stock-assessment.md#independent-second-pass)し、査読を通った原稿を[保存・公開して同じ版を読み戻す](../../../jobs/OPERATIONS.md#reviewed-opportunities)。

### 個社にひも付かない材料も探す

L2の共有観測を使う場合は、[個社と同じ現行世代](../../../jobs/OPERATIONS.md#shared-observations)から読む。市場や業界の動きがこの会社の損益にどう響くかは、同業というだけで判断せず、対象製品と地域を一次資料で確かめる。[共有観測の読み方](../../../docs/reference/model-observations.md#judgment-use)

### 記事の原文へ戻る

[直近ニュース・カタリスト](../../../docs/reference/stock-assessment.md#recent-news-research)に沿い、見出しから原公表元を特定して本文の該当箇所を確認する。取得時刻と公表時点は別で、転載は独立した出典ではない。私有原本や認証用URLを公開せず、確認できない材料は事実として使わない。
