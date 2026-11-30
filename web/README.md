# 保有・運用のWeb

Webは[エンジンが保存した状態](../docs/architecture.md#store-authority)の読取専用ビュー。判断の発行・発注・記帳は行わない。

<a id="表示の意味"></a>

| 画面 | 読むもの |
| --- | --- |
| 資産状況 `/` | [人間の報告から再生した台帳](../.agents/skills/ledger-record/SKILL.md)と保存済みの成績。時価は市場の未調整終値と株式単位が揃うものだけ。台帳更新日と株価日は別。台帳上の残注文が表示生成時に期限を過ぎていても、結果確認まで予約は解除しない。 |
| 売買提案 → 日本株 `/proposal` | 発行時刻順の履歴をJSTの日付・午前/午後で表示。銘柄詳細は提案ID＋銘柄で固定した評価・独立検証・条件を読む。 |
| 売買提案 → 米国株 `/us-proposal` | [保存済みのUSD判断](../docs/reference/us-research-mvp.md)の直近20枠。提案IDで条件付き購入・保有継続・売却検討・見送り・判断保留と、査読済みの理由・根拠・見直し条件を読む。評価上限は保存した終値と比べるための値であり、発注指値ではない。 |

上部の「売買提案」は一つ。中で市場を切り替える。日米の通貨・判断・保存契約は混ぜない。

## 提案レポートの読み方

同じ銘柄でも提案ごとに別の記録。作者が記した判断と条件を読み、根拠・反対論・未解決、提案全体の比較、訂正・本人報告は区別する。[執筆指針](../docs/reference/trade-proposal.md#report-summary)に従い、短い表示で留保を消さない。

日本株の七観点は作者の判断と固定資料の観測を分ける。作者が未記入の観点だけ、当時の固定入力から示せる観測を別欄で表示する。「情報不足」「対象外」は上書きせず、提供元予想も独立した支持票にしない。価値と外部評価のずれは、提案が参照した当時の評価にある説明を省略せず示し、最新の予想で書き換えない。元評価の価格での見返り、提案指値での比較、保有時の終値は別。根拠不明をゼロや後の評価で補わない。[表示回帰](../tests/web/test_saved_proposal_readmodel.py)

## 実装と配信

- [表示生成](backend/src/baibai_web/materialize.py)はApp・市場観測から派生viewを作る。日米の保存提案は[同じApp読取トランザクション](backend/src/baibai_web/sources/proposal.py)に固定し、過去のLake・Marketや現在価格から作り直さない。「表示データ生成」は投影時刻であり、発行時刻や情報締切ではない。
- 日本株履歴と正式な最新一件は別。最新は訂正対象を除き基準日を優先する。米国株は[同じview](backend/src/baibai_web/sources/us_proposal.py)内に最新と履歴があり、読取不能な枠も数え、古い判断へ差し替えない。日本株でも参照評価が壊れた保存提案は読取不能として数え、他の評価で補わない。未配信・読取不能・保存0件は区別する。[日本株の履歴](../tests/web/test_proposal_history.py)・[米国株の固定読取](../tests/web/test_us_proposal_materialize.py)
- [経路表](contracts/routes.json)のAPIはすべて[Worker](edge/src/index.ts)で認証後のGETのみ。healthはR2を読まない。画面用schema・型は[生成ツール](backend/src/baibai_web/contracts_export.py)から生成し、手編集しない。TradingView用TXTはブラウザで作り、R2の独立viewは持たない。
- データ生成、配信、認証済み応答・画面の読戻しは別。mainのWeb変更はCDで配備し、データ反映を待たせない。形式切替中の一時不表示は許容し、旧形式から履歴を復元しない。操作と復旧は[運用手順](../jobs/OPERATIONS.md#web-serving)、ローカル検証は[開発手順](../docs/development.md#webの確認)へ。
