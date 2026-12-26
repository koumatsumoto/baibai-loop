"""Private offline preparation from synthetic reviewed evidence only."""

import socket
import stat
from decimal import Decimal

from tests.engine.strategy_lab.test_artifact import review_for
from tests.engine.strategy_lab.test_discovery_method import example
from tests.engine.strategy_lab.test_discovery_method import fixed as method_fixed
from tests.engine.strategy_lab.test_source import sample

from baibai_engine.cli.strategy import main
from baibai_engine.primitives.json import encode_json
from baibai_engine.strategy_lab.artifact import StrategyReviews, decode_artifact
from baibai_engine.strategy_lab.comparison import StrategyPolicy, StrategyProposal, compare_strategy
from baibai_engine.strategy_lab.definition import initial_research_proposal
from baibai_engine.strategy_lab.discovery_method import compare_discovery_method
from baibai_engine.strategy_lab.source import StrategyBindingPlan, read_strategy_input


def test_private_bind_and_build_is_repeatable_and_never_reads_network(
    tmp_path, capsys, monkeypatch
):
    def forbidden(*_args, **_kwargs):
        raise AssertionError("offline strategy preparation accessed the network")

    monkeypatch.setattr(socket.socket, "connect", forbidden)
    monkeypatch.setattr(socket.socket, "connect_ex", forbidden)
    reviewed, serving, receipt, scope, bindings = sample()
    reviewed_path, serving_path, plan_path, seed_path, artifact_path = (
        tmp_path / name for name in ("reviewed", "serving", "bindings", "seed", "artifact")
    )
    reviewed_path.write_bytes(reviewed)
    serving_path.write_bytes(serving)
    plan = StrategyBindingPlan(receipt=receipt, scope=scope, role_bindings=bindings)
    plan_path.write_text(encode_json(plan.model_dump(mode="json")))
    args = [
        "bind",
        "--reviewed-source",
        str(reviewed_path),
        "--serving-source",
        str(serving_path),
        "--bindings",
        str(plan_path),
        "--out",
        str(seed_path),
    ]
    assert main(args) == 0
    assert capsys.readouterr().out == "prepared private strategy input\n"
    fixed = read_strategy_input(seed_path)
    assert fixed.receipt == receipt
    assert stat.S_IMODE(seed_path.stat().st_mode) == 0o600
    seed_before = seed_path.read_bytes()
    assert main(args) == 2
    assert seed_path.read_bytes() == seed_before
    assert capsys.readouterr().out == ""
    assert main(["build", "--input", str(seed_path), "--out", str(artifact_path)]) == 0
    assert capsys.readouterr().out == "prepared private strategy artifact\n"
    artifact = decode_artifact(artifact_path.read_bytes())
    assert artifact.source_input == fixed
    assert artifact.experiment == compare_strategy(
        fixed.subjects, initial_research_proposal(), fixed.scope
    )
    assert stat.S_IMODE(artifact_path.stat().st_mode) == 0o600
    assert "published_at" not in artifact.model_dump()
    assert artifact.discovery_comparison is None

    discovery = method_fixed(case=example())
    discovery_path, combined_path = tmp_path / "method-input", tmp_path / "combined"
    discovery_path.write_text(encode_json(discovery.model_dump(mode="json")))
    assert (
        main(
            [
                "build",
                "--input",
                str(seed_path),
                "--discovery-input",
                str(discovery_path),
                "--out",
                str(combined_path),
            ]
        )
        == 0
    )
    assert capsys.readouterr().out == "prepared private strategy artifact\n"
    combined = decode_artifact(combined_path.read_bytes())
    assert combined.source_input == artifact.source_input
    assert combined.experiment == artifact.experiment
    assert combined.discovery_input == discovery
    assert combined.discovery_comparison == compare_discovery_method(discovery)
    assert combined.generation != artifact.generation
    assert stat.S_IMODE(combined_path.stat().st_mode) == 0o600
    assert combined.reviews == StrategyReviews(policy=None, discovery=None, price_observation=None)
    reviews = StrategyReviews(
        policy=review_for(combined.experiment),
        discovery=review_for(combined.discovery_comparison),
        price_observation=None,
    )
    reviews_path, reviewed_path = tmp_path / "reviews", tmp_path / "reviewed-artifact"
    reviews_path.write_text(encode_json(reviews.model_dump(mode="json")))
    assert (
        main(
            [
                "build",
                "--input",
                str(seed_path),
                "--discovery-input",
                str(discovery_path),
                "--reviews",
                str(reviews_path),
                "--out",
                str(reviewed_path),
            ]
        )
        == 0
    )
    assert capsys.readouterr().out == "prepared private strategy artifact\n"
    reviewed = decode_artifact(reviewed_path.read_bytes())
    assert reviewed.reviews == reviews
    assert reviewed.experiment == combined.experiment
    assert reviewed.discovery_comparison == combined.discovery_comparison
    assert reviewed.generation != combined.generation

    from tests.engine.strategy_lab.test_historical_price import _input

    from baibai_engine.strategy_lab.historical_price import (
        HistoricalPriceInput,
        observe_historical_prices,
    )

    observation = HistoricalPriceInput.model_validate(_input())
    observation_result = observe_historical_prices(observation)
    observation_path, all_reviews_path, full_out = (
        tmp_path / name for name in ("price-input", "all-reviews", "full-artifact")
    )
    observation_path.write_text(encode_json(observation.model_dump(mode="json")))
    all_reviews = StrategyReviews(
        policy=reviews.policy,
        discovery=reviews.discovery,
        price_observation=review_for(observation_result),
    )
    all_reviews_path.write_text(encode_json(all_reviews.model_dump(mode="json")))
    assert (
        main(
            [
                "build",
                "--input",
                str(seed_path),
                "--discovery-input",
                str(discovery_path),
                "--price-observation-input",
                str(observation_path),
                "--reviews",
                str(all_reviews_path),
                "--out",
                str(full_out),
            ]
        )
        == 0
    )
    assert capsys.readouterr().out == "prepared private strategy artifact\n"
    all_results = decode_artifact(full_out.read_bytes())
    assert all_results.experiment == reviewed.experiment
    assert all_results.discovery_comparison == reviewed.discovery_comparison
    assert all_results.price_observation_input == observation
    assert all_results.price_observation == observation_result
    assert all_results.reviews == all_reviews
    assert stat.S_IMODE(full_out.stat().st_mode) == 0o600

    initial = initial_research_proposal()
    alternative = StrategyProposal(
        baseline=initial.baseline,
        proposal=StrategyPolicy(
            label="Synthetic stronger recession condition",
            usual_minimum_return=initial.baseline.usual_minimum_return,
            recession_minimum_return=Decimal("0.00"),
        ),
        cost=initial.cost,
        change_reason="Synthetic alternative proposal.",
    )
    proposal_path, other_out = tmp_path / "proposal", tmp_path / "other"
    proposal_path.write_text(encode_json(alternative.model_dump(mode="json")))
    assert (
        main(
            [
                "build",
                "--input",
                str(seed_path),
                "--proposal",
                str(proposal_path),
                "--out",
                str(other_out),
            ]
        )
        == 0
    )
    assert capsys.readouterr().out == "prepared private strategy artifact\n"
    other = decode_artifact(other_out.read_bytes())
    assert other.experiment == compare_strategy(fixed.subjects, alternative, fixed.scope)
    assert other.generation != artifact.generation

    stale_path, rejected_path = tmp_path / "stale-reviews", tmp_path / "rejected"
    stale_path.write_text(
        encode_json(
            StrategyReviews(
                policy=reviews.policy, discovery=None, price_observation=None
            ).model_dump(mode="json")
        )
    )
    assert (
        main(
            [
                "build",
                "--input",
                str(seed_path),
                "--proposal",
                str(proposal_path),
                "--reviews",
                str(stale_path),
                "--out",
                str(rejected_path),
            ]
        )
        == 2
    )
    assert not rejected_path.exists()
    assert capsys.readouterr().out == ""


def test_private_output_cannot_be_written_in_git_or_leak_invalid_input(tmp_path, capsys):
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    (checkout / ".git").mkdir()
    invalid = tmp_path / "private-invalid"
    invalid.write_text('{"private_marker": "never-log-this-value"}')
    for out in (checkout / "forbidden.json", tmp_path / "invalid-output.json"):
        assert main(["build", "--input", str(invalid), "--out", str(out)]) == 2
        result = capsys.readouterr()
        assert result.out == ""
        assert "never-log-this-value" not in result.err
        assert not out.exists()
