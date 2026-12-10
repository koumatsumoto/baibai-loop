# #3653 旧提案CLI（最初の統合差分）

[候補台帳](retire-inventory.md)に重ねる差分。旧JP/USの発行・保存・表示CLIを外す。原本・現在の観測・一株評価・資産・台帳を保つ。内部の残余モジュールと旧選抜の除去は別途この同じ統合PRで確認する。main・本番では未実施。

| ファイル | 判定 |
|---|---|
| `engine/src/baibai_engine/cli/investment_judgment.py` | 旧CLI前提を除き現役の責務を維持 |
| `engine/src/baibai_engine/cli/proposal_records.py` | 旧専用を削除 |
| `tests/engine/cli/test_proposal_record_cli.py` | 旧専用を削除 |
| `tests/engine/cli/test_research_command_boundary.py` | 現行入口の保全試験を追加 |
| `tests/engine/investment_judgment/test_authoring_exports.py` | 旧CLI前提を除き現役の責務を維持 |
| `tests/engine/investment_judgment/test_dependent_app_writes.py` | 旧CLI前提を除き現役の責務を維持 |
| `tests/engine/investment_judgment/trade_proposal/test_current_listing_proposal_commands.py` | 旧CLI前提を除き現役の責務を維持 |
| `tests/engine/investment_judgment/trade_proposal/test_holding_allocation.py` | 旧CLI前提を除き現役の責務を維持 |
| `tests/engine/investment_judgment/trade_proposal/test_liquidity_provenance.py` | 旧CLI前提を除き現役の責務を維持 |
| `tests/engine/investment_judgment/trade_proposal/test_price_conditional_advisory.py` | 旧専用を削除 |
| `tests/engine/investment_judgment/trade_proposal/test_price_conditional_readers.py` | 旧CLI前提を除き現役の責務を維持 |
| `tests/engine/investment_judgment/trade_proposal/test_proposal_acquisition_scope.py` | 旧CLI前提を除き現役の責務を維持 |
| `tests/engine/investment_judgment/trade_proposal/test_proposal_records.py` | 旧CLI前提を除き現役の責務を維持 |
| `tests/engine/investment_judgment/trade_proposal/test_proposal_service.py` | 旧CLI前提を除き現役の責務を維持 |
| `tests/helpers/us_research_admission.py` | 旧CLI前提を除き現役の責務を維持 |
| `tests/tools/test_us_proposal_current_admission.py` | 旧専用を削除 |
| `tests/tools/test_us_research_admission.py` | 旧CLI前提を除き現役の責務を維持 |
| `tests/tools/test_us_research_missing_new_venue_price.py` | 旧CLI前提を除き現役の責務を維持 |
| `tests/tools/test_us_research_report.py` | 旧CLI前提を除き現役の責務を維持 |
| `tests/tools/test_us_research_report_daily_close.py` | 旧CLI前提を除き現役の責務を維持 |
| `tests/tools/test_us_research_report_sip.py` | 旧CLI前提を除き現役の責務を維持 |
| `tests/tools/test_us_screened_financial_defer.py` | 旧CLI前提を除き現役の責務を維持 |
| `tests/tools/test_us_screened_report.py` | 旧CLI前提を除き現役の責務を維持 |
| `tools/experiments/us_research_report.py` | 旧CLI前提を除き現役の責務を維持 |
