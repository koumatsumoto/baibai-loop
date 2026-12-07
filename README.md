# Baibai Loop

日米の普通株を対象に、企業調査、価格と価値の比較、売買提案の作成を支援する。米国株の提案はUSD建てで、円台帳での取引記録は日本株のみ。提案の採否と発注は人間が行う。

| やりたいこと | 入口 |
| --- | --- |
| コードを読む・変更先を探す | [アーキテクチャ：処理の流れ・実装・保存の正本](docs/architecture.md) |
| Linux / WSLでセットアップ・検証 | [開発手順](docs/development.md) |
| 日次・データ取得・公開・失敗からの再開 | [運用手順](jobs/OPERATIONS.md) |
| 日本株を調べて提案する | [判断の基準](docs/doctrine.md) → [企業判断の開始・再開](.agents/skills/investment-judgment/SKILL.md) |
| 米国株を調べ、USD建ての提案を作る | [独立査読・隔離Appへの保存](docs/reference/us-research-mvp.md) → [本番Appへの反映・配信確認](jobs/OPERATIONS.md#production-proposal-acceptance) |
| 市場判断を書く・人間の取引報告を記録する | [市場判断](.agents/skills/market-context-assessment/SKILL.md)・[台帳記録](.agents/skills/ledger-record/SKILL.md) |
| 保有・成績・発行済みの提案を表示する | [Webの表示と実装](web/README.md) |

リポジトリの変更時は[AGENTS.md](AGENTS.md)に従う。
