# #3653 旧選抜の復元と契約の差分台帳

[候補台帳](retire-inventory.md)に重ねる。旧選抜IDから旧順位を読み戻す経路は削除。現在の日米索引と固定Generationを維持し、現役機能をテストするfixtureだけ移した。別作業ブランチで索引・CLI等2,267件、契約230件が通過。追加変更を含む統合版では別途CIが必要。main・本番は未変更。

| ファイル | 区分 | 根拠 |
|---|---|---|
| `engine/src/baibai_engine/investment_judgment/workflow/selection_query.py` | modified | 旧復元経路を削除。現在の索引と個社情報は維持 |
| `pyproject.toml` | modified | 現行の依存・ドキュメント契約へ参照を更新 |
| `tests/contracts/test_drift_gates.py` | modified | 旧fixtureを現行の入力・契約へ移し、現役期待を保つ |
| `tests/contracts/test_owner_read_boundaries.py` | modified | 旧fixtureを現行の入力・契約へ移し、現役期待を保つ |
| `tests/contracts/test_public_cli_contract.py` | modified | 旧fixtureを現行の入力・契約へ移し、現役期待を保つ |
| `tests/engine/cli/test_research_export_sources.py` | modified | 旧fixtureを現行の入力・契約へ移し、現役期待を保つ |
| `tests/engine/investment_judgment/company_research/test_brief_hypotheses.py` | modified | 旧fixtureを現行の入力・契約へ移し、現役期待を保つ |
| `tests/engine/investment_judgment/company_research/test_brief_questions.py` | modified | 旧fixtureを現行の入力・契約へ移し、現役期待を保つ |
| `tests/engine/investment_judgment/company_research/test_brief_realization.py` | modified | 旧fixtureを現行の入力・契約へ移し、現役期待を保つ |
| `tests/engine/investment_judgment/company_research/test_brief_value_capture.py` | modified | 旧fixtureを現行の入力・契約へ移し、現役期待を保つ |
| `tests/engine/investment_judgment/company_research/test_persistence.py` | modified | 旧fixtureを現行の入力・契約へ移し、現役期待を保つ |
| `tests/engine/investment_judgment/company_research/test_revisit_countercase.py` | modified | 旧fixtureを現行の入力・契約へ移し、現役期待を保つ |
| `tests/engine/investment_judgment/workflow/test_capital_action_review_context.py` | modified | 旧fixtureを現行の入力・契約へ移し、現役期待を保つ |
| `tests/engine/investment_judgment/workflow/test_economic_screening_context.py` | modified | 旧fixtureを現行の入力・契約へ移し、現役期待を保つ |
| `tests/engine/investment_judgment/workflow/test_financial_input_review_context.py` | modified | 旧fixtureを現行の入力・契約へ移し、現役期待を保つ |
| `tests/engine/investment_judgment/workflow/test_finite_selection_read.py` | modified | 旧fixtureを現行の入力・契約へ移し、現役期待を保つ |
| `tests/engine/investment_judgment/workflow/test_generated_research_inputs.py` | modified | 旧fixtureを現行の入力・契約へ移し、現役期待を保つ |
| `tests/engine/investment_judgment/workflow/test_generation_model_reads.py` | modified | 旧fixtureを現行の入力・契約へ移し、現役期待を保つ |
| `tests/engine/investment_judgment/workflow/test_market_assessment_cutoff_handoff.py` | modified | 旧fixtureを現行の入力・契約へ移し、現役期待を保つ |
| `tests/engine/investment_judgment/workflow/test_related_subject_context_workflow.py` | modified | 旧fixtureを現行の入力・契約へ移し、現役期待を保つ |
| `tests/engine/investment_judgment/workflow/test_research_selected_workspace.py` | modified | 旧fixtureを現行の入力・契約へ移し、現役期待を保つ |
| `tests/engine/investment_judgment/workflow/test_research_selection_query.py` | modified | 旧復元経路を削除。現在の索引と個社情報は維持 |
| `tests/engine/investment_judgment/workflow/test_saved_financial_evidence.py` | modified | 旧fixtureを現行の入力・契約へ移し、現役期待を保つ |
| `tests/engine/investment_judgment/workflow/test_selection_context_clock.py` | modified | 旧fixtureを現行の入力・契約へ移し、現役期待を保つ |
| `tests/engine/investment_judgment/workflow/test_technical_financial_context.py` | modified | 旧fixtureを現行の入力・契約へ移し、現役期待を保つ |
| `tests/engine/investment_judgment/workflow/test_technical_observations_workflow.py` | modified | 旧fixtureを現行の入力・契約へ移し、現役期待を保つ |
| `tests/engine/investment_judgment/workflow/test_valuation_price_context.py` | modified | 旧fixtureを現行の入力・契約へ移し、現役期待を保つ |
| `tests/helpers/generated_selection.py` | modified | 旧fixtureを現行の入力・契約へ移し、現役期待を保つ |
| `tests/helpers/model_generation.py` | modified | 旧fixtureを現行の入力・契約へ移し、現役期待を保つ |
| `tools/quality/drift/check_documented_commands.py` | modified | 現行の依存・ドキュメント契約へ参照を更新 |
