"""日米の調査CLIは一次情報・銘柄評価を扱い、旧売買提案を書き込まない。"""

import pytest
from tools.experiments.us_research_report import build_parser as us_research_parser

from baibai_engine.cli.investment_judgment import build_parser as jp_research_parser


@pytest.mark.parametrize(
    ("parser", "retained", "removed"),
    [
        (
            jp_research_parser,
            ("selection-context", "calculate"),
            (
                "trade-proposal-context",
                "trade-proposal-compare-holdings",
                "trade-proposal-check",
                "trade-proposal-publish",
                "trade-proposal-preview",
                "proposal-records",
                "judgment-retrospective",
                "prepare",
                "status",
                "stock-assessment-scaffold",
                "independent-review-scaffold",
                "stock-assessment-promote",
                "stock-assessment-evaluate",
            ),
        ),
        (
            us_research_parser,
            (
                "retained-close",
                "captured-close",
                "sec-filing",
                "sec-filing-facts",
                "calendar-proof",
            ),
            (
                "draft-digest",
                "save",
                "render",
                "check-render",
                "proposal-digest",
                "proposal-save",
                "proposal-show",
            ),
        ),
    ],
)
def test_research_cli_exposes_evaluation_not_retired_trade_commands(parser, retained, removed):
    commands = parser()
    choices = next(action.choices for action in commands._actions if action.dest == "command")
    for name in retained:
        assert name in choices
    for name in removed:
        assert name not in choices
        with pytest.raises(SystemExit) as rejected:
            commands.parse_args([name])
        assert rejected.value.code == 2
