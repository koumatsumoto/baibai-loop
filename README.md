# Baibai Loop

日米の上場普通株から割安候補を探し、企業の一次資料と市場環境を照らし合わせ、現在価格から利益を得る確からしさ、リスクリワード、期待する見返りを評価する。

| やりたいこと | 入口 |
| --- | --- |
| 設計を理解し、変更先を決める | [投資方針](docs/doctrine.md) → [アーキテクチャ：データの流れ、各層の責務と変更先](docs/architecture.md) |
| Linux / WSLでセットアップ・検証 | [開発手順](docs/development.md) |
| 日次・データ取得・公開・失敗からの再開 | [運用手順](jobs/OPERATIONS.md)／[日米の候補と終値の日付を確かめる](jobs/OPERATIONS.md#fixed-release-read) |
| 日米の査読済み銘柄評価を見る・保存する | [銘柄評価画面](web/README.md#表示の意味)／[銘柄評価の保存と配信](jobs/OPERATIONS.md#reviewed-opportunities) |
| 日米の候補や指定銘柄の割安度を調べる | [判断の基準](docs/doctrine.md) → [原典・市場環境・反証の調べ方](.agents/skills/investment-judgment/SKILL.md) |
| 米国株の一次資料・USD建ての調査方法を確かめる | [終値・企業開示・独立査読](docs/reference/us-research-mvp.md) |
| 市場環境を調べる | [保存済みの経済指標を読む](jobs/OPERATIONS.md#指標観測とregistryの修正)／[市場判断を発行する（明示依頼時のみ）](.agents/skills/market-context-assessment/SKILL.md) |
| 自分の取引を記録し、保有や成績を見る | [本人報告に基づく台帳](.agents/skills/ledger-record/SKILL.md)／[資産状況](web/README.md#表示の意味) |

リポジトリの変更時は[AGENTS.md](AGENTS.md)に従う。
