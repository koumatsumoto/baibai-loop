"""固定した信用・空売り原本の月次参照形式。日別の値の解釈は各データセットが担う。"""

from baibai_engine.machine_analysis.generation.full_day_inputs import FullDayInputContract

MARGIN_ALERTS_INPUT = FullDayInputContract(
    prefix="fixed-inputs/jquants-margin-alerts/v1/",
    input_format="jquants-margin-alerts-input-v1",
    selection_format="jquants-margin-alerts-selection-v1",
    month_format="jquants-margin-alerts-month-v1",
)

MARGIN_INTEREST_INPUT = FullDayInputContract(
    prefix="fixed-inputs/jquants-margin-interest/v1/",
    input_format="jquants-margin-interest-input-v1",
    selection_format="jquants-margin-interest-selection-v1",
    month_format="jquants-margin-interest-month-v1",
)

SHORT_SALE_REPORTS_INPUT = FullDayInputContract(
    prefix="fixed-inputs/jquants-short-sale-reports/v1/",
    input_format="jquants-short-sale-reports-input-v1",
    selection_format="jquants-short-sale-reports-selection-v1",
    month_format="jquants-short-sale-reports-month-v1",
)
