# Baibai Loop

日米の上場普通株から割安候補を探し、企業の一次資料と市場環境を照らし合わせ、現在価格から利益を得る確からしさ、リスクリワード、期待する見返りを評価する。

| やりたいこと | 入口 |
| --- | --- |
| 設計を理解し、変更先を決める | [投資方針](docs/doctrine.md) → [アーキテクチャ：データの流れ、各層の責務と変更先](docs/architecture.md) |
| Linux / WSLでセットアップ・検証 | [開発手順](docs/development.md) |
| 日次・データ取得・公開・失敗からの再開 | [運用手順](jobs/OPERATIONS.md) |
| 日本株の割安度と見返りを調べる | [判断の基準](docs/doctrine.md) → [企業調査の開始・再開](.agents/skills/investment-judgment/SKILL.md) |
| 米国株の割安度とUSD建ての見返りを調べる | [分析・独立査読](docs/reference/us-research-mvp.md)。正式提案の発行を依頼された場合は[本番Appへの反映・配信確認](jobs/OPERATIONS.md#production-proposal-acceptance) |
| 日米の査読済み銘柄評価を見る・保存する | [銘柄評価画面](web/README.md#表示の意味)／[銘柄評価の保存と配信](jobs/OPERATIONS.md#reviewed-opportunities)。口座・保有・正式な売買提案は不要。 |
| 市場判断を書く・日本株の取引を円台帳に記録する | [市場判断](.agents/skills/market-context-assessment/SKILL.md)・[台帳記録](.agents/skills/ledger-record/SKILL.md) |
| 保有・成績・発行済みの提案を表示する | [Webの表示と実装](web/README.md) |

リポジトリの変更時は[AGENTS.md](AGENTS.md)に従う。
