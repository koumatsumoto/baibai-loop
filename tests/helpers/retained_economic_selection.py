"""旧v4の合成保存fixture。候補を選ばず、順位やpercentileを再計算しない。"""

from pathlib import Path

from pydantic import TypeAdapter

from baibai_engine.machine_analysis.screening.policies.economic_paths import EconomicPathSelection

_FIXTURE = Path(__file__).parents[1] / "fixtures" / "economic_path_v4.json"


def retained_economic_result():
    # 08b04b0b以前の合成fixtureを固定。旧31dfe3c2のcanonical hashもtestで保つ。
    return TypeAdapter(EconomicPathSelection).validate_json(_FIXTURE.read_bytes())
