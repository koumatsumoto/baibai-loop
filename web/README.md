# 銘柄評価と資産状況のWeb

ホームから日本株の割安評価を開き、市場タブで米国株に切り替える。評価の閲覧に口座残高や保有情報は不要。資産状況は独立した画面で確認する。どの画面からも発注・記帳は行わない。

<a id="表示の意味"></a>

| 画面 | 表示するもの |
| --- | --- |
| 割安評価 `/opportunities/jp`・`/opportunities/us` | 公開済みの一株評価。一覧で価格・日付・評価期間を比較し、詳細で根拠・反証・再評価条件を読む。未公開、公開済み0件、読取不能は区別する。確率に根拠がない場合、期待収益や勝率を補わない。 |
| 資産状況 `/portfolio` | [本人の報告を記録した台帳](../.agents/skills/ledger-record/SKILL.md)から、保有・現金・未約定注文・保存済みの運用成績を表示する。台帳の更新日と株価日は別。評価できない時価や未確認の約定を補わない。 |

## データの流れ

- **銘柄評価**：Jobs が市場別の査読済み正本から日米それぞれの配信物を作る。一覧と詳細は同じ版を読む。評価の生成・保存・再公開は[運用手順](../jobs/OPERATIONS.md#reviewed-opportunities)を参照。
- **資産状況**：[表示生成](backend/src/baibai_web/materialize.py)が台帳・市場観測から資産と運用成績の表示データを作る。銘柄評価の配信物には書き込まない。
- **配信**：[Worker](edge/src/index.ts) は[経路表](contracts/routes.json)のAPIを認証済みのGETで提供する。画面用schema・型は[生成ツール](backend/src/baibai_web/contracts_export.py)から生成し、手編集しない。Web変更の配備とデータ更新は別。配備と復旧は[運用手順](../jobs/OPERATIONS.md#web-serving)、ローカル検証は[開発手順](../docs/development.md#webの確認)を参照。
