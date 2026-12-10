"""JPとUSの表示だけで使う観点の語彙。判断の生成・検証は所有しない。"""

from typing import Literal

from baibai_web.readmodel.opportunities import PerspectiveModel as PerspectiveModel

PerspectiveAssessment = Literal[
    "supportive", "mixed", "adverse", "neutral", "insufficient", "not_applicable"
]
