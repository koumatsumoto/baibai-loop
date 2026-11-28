# Baibai Loop

普通株の価格と価値を比較し、調査から売買提案まで支援する。採否と発注は人間が行う。日本株が通常運用の対象。米国株は観測・調査と保存済み判断の閲覧に対応し、日本株と同じ売買運用を提供するものではない。

| やりたいこと | 入口 |
| --- | --- |
| コードを読む・変更先を探す | [アーキテクチャ：処理の流れ・実装・保存の正本](docs/architecture.md) |
| Linux / WSLでセットアップ・検証 | [開発手順](docs/development.md) |
| 日次・データ取得・公開・失敗からの再開 | [運用手順](jobs/OPERATIONS.md) |
| 企業を調べて提案する | [判断の基準](docs/doctrine.md) → [企業判断の開始・再開](.agents/skills/investment-judgment/SKILL.md) |
| 米国株を調べる・保存済み判断を読む | [米国株の調査と判断](docs/reference/us-research-mvp.md) |
| 市場判断を書く・人間の取引報告を記録する | [市場判断](.agents/skills/market-context-assessment/SKILL.md)・[台帳記録](.agents/skills/ledger-record/SKILL.md) |
| 保有・成績・発行済みの提案を表示する | [Webの表示と実装](web/README.md) |

リポジトリの変更時は[AGENTS.md](AGENTS.md)に従う。
