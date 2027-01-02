"""Private offline preparation from synthetic reviewed evidence only."""

import socket
import stat
from datetime import UTC, date, datetime
from decimal import Decimal

import pytest
from tests.engine.strategy_lab.test_artifact import review_for
from tests.engine.strategy_lab.test_discovery_method import example
from tests.engine.strategy_lab.test_discovery_method import fixed as method_fixed
from tests.engine.strategy_lab.test_historical_price import _input
from tests.engine.strategy_lab.test_source import sample

from baibai_engine.cli.strategy import main
from baibai_engine.primitives.json import encode_json
from baibai_engine.strategy_lab.artifact import (
    StrategyReviews,
    artifact_bytes,
    build_strategy_artifact,
    decode_artifact,
    publish_strategy_view,
)
from baibai_engine.strategy_lab.comparison import (
    StrategyCost,
    StrategyPolicy,
    StrategyProposal,
    compare_strategy,
)
from baibai_engine.strategy_lab.definition import (
    StrategyMap,
    current_strategy_map,
    initial_research_proposal,
)
from baibai_engine.strategy_lab.discovery_method import compare_discovery_method
from baibai_engine.strategy_lab.historical_price import (
    HistoricalPriceCashAssumptions,
    HistoricalPriceInput,
    observe_historical_prices,
)
from baibai_engine.strategy_lab.market_observation import (
    MarketObservation,
    MarketPoint,
    MarketSeries,
)
from baibai_engine.strategy_lab.source import (
    StrategyBindingPlan,
    bind_strategy_input,
    read_strategy_input,
)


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


def _market_observation(value, digest):
    return MarketObservation(
        as_of=date(2026, 1, 3),
        economic_sha256=digest * 64,
        series=(
            MarketSeries(
                series_id="jp.real_consumption",
                unit="index",
                points=(
                    MarketPoint(
                        observed_at=date(2026, 1, 1),
                        value=value,
                        received_at=datetime(2026, 1, 2, tzinfo=UTC),
                    ),
                ),
            ),
            MarketSeries(series_id="jp.policy_rate", unit="percent", points=()),
            MarketSeries(series_id="jp.10y", unit="percent", points=()),
            MarketSeries(series_id="jp.consumer_confidence", unit="pt", points=()),
            MarketSeries(series_id="jp.real_wage_index", unit="index", points=()),
            MarketSeries(series_id="jp.unemployment", unit="percent", points=()),
            MarketSeries(series_id="us.fed_funds.lower", unit="percent", points=()),
            MarketSeries(series_id="us.fed_funds.upper", unit="percent", points=()),
            MarketSeries(series_id="us.10y", unit="percent", points=()),
            MarketSeries(series_id="credit.us_hy_oas", unit="percent", points=()),
            MarketSeries(series_id="credit.us_ccc_oas", unit="percent", points=()),
            MarketSeries(series_id="usd_jpy", unit="jpy-per-usd", points=()),
        ),
        household_consumption=None,
        housing_starts=None,
        existing_housing_volume=None,
        residential_price=None,
        new_long_term_loan_rate=None,
        us_real_consumption=None,
    )


def test_base_artifact_updates_current_map_and_observation_preserving_comparisons(
    tmp_path, monkeypatch
):
    def forbidden(*_args, **_kwargs):
        raise AssertionError("offline strategy preparation accessed the network")

    monkeypatch.setattr(socket.socket, "connect", forbidden)
    monkeypatch.setattr(socket.socket, "connect_ex", forbidden)
    reviewed, serving, receipt, scope, bindings = sample()
    fixed = bind_strategy_input(
        reviewed, serving, receipt=receipt, scope=scope, role_bindings=bindings
    )
    proposal = initial_research_proposal().model_copy(
        update={"change_reason": "Synthetic alternative"}
    )
    result = compare_strategy(fixed.subjects, proposal, fixed.scope)
    discovery = method_fixed(case=example())
    historical = HistoricalPriceInput.model_validate(_input())
    reviews = StrategyReviews(
        policy=review_for(result),
        discovery=review_for(compare_discovery_method(discovery)),
        price_observation=review_for(observe_historical_prices(historical)),
    )
    old_market, new_market = _market_observation(100, "a"), _market_observation(101, "b")

    def write(name, value):
        path = tmp_path / name
        path.write_text(encode_json(value.model_dump(mode="json")))
        return str(path)

    old_market_path = write("old-market", old_market)
    new_market_path = write("new-market", new_market)
    explicit = [
        "build",
        "--input",
        write("fixed", fixed),
        "--proposal",
        write("proposal", proposal),
        "--discovery-input",
        write("discovery", discovery),
        "--price-observation-input",
        write("historical", historical),
        "--reviews",
        write("reviews", reviews),
    ]
    base_path, explicit_out, reentry_out, same_out = (
        tmp_path / name for name in ("base", "explicit-new", "reentry-new", "reentry-same")
    )
    assert main([*explicit, "--market-observation", old_market_path, "--out", str(base_path)]) == 0
    base_bytes = base_path.read_bytes()
    base = decode_artifact(base_bytes)
    assert (
        main([*explicit, "--market-observation", new_market_path, "--out", str(explicit_out)]) == 0
    )
    reentry = ["build", "--base-artifact", str(base_path), "--market-observation"]
    assert main([*reentry, new_market_path, "--out", str(reentry_out)]) == 0
    assert reentry_out.read_bytes() == explicit_out.read_bytes()
    updated = decode_artifact(reentry_out.read_bytes())
    unchanged = {"generation", "market_observation"}
    assert updated.model_dump(exclude=unchanged) == base.model_dump(exclude=unchanged)
    assert updated.market_observation == new_market
    assert updated.generation != base.generation
    assert stat.S_IMODE(reentry_out.stat().st_mode) == 0o600
    assert main([*reentry, old_market_path, "--out", str(same_out)]) == 0
    assert same_out.read_bytes() == base_bytes
    assert base_path.read_bytes() == base_bytes

    # An accepted current-schema archive can contain a previous strategy map.
    # Both a regular observation refresh and a map-only refresh use the code's
    # current map without changing the fixed comparisons or their reviews.
    retained_map = StrategyMap(
        revision="retained-synthetic-map",
        objective="Retained synthetic intent",
        stages=current_strategy_map().stages,
    )
    retained = build_strategy_artifact(
        retained_map,
        result,
        fixed,
        discovery_input=discovery,
        price_observation_input=historical,
        reviews=reviews,
        market_observation=old_market,
    )
    old_map_path = tmp_path / "old-map"
    old_map_path.write_bytes(artifact_bytes(retained))
    map_only_out = tmp_path / "current-map"
    map_and_market_out = tmp_path / "current-map-market"
    from_old_map = ["build", "--base-artifact", str(old_map_path)]
    assert main([*from_old_map, "--out", str(map_only_out)]) == 0
    assert map_only_out.read_bytes() == base_bytes
    assert (
        main(
            [
                *from_old_map,
                "--market-observation",
                new_market_path,
                "--out",
                str(map_and_market_out),
            ]
        )
        == 0
    )
    assert map_and_market_out.read_bytes() == explicit_out.read_bytes()
    assert old_map_path.read_bytes() == artifact_bytes(retained)

    # The previous current wire cannot be opened in the new schema. Rebuild
    # from its fixed reduced private inputs; never reselect present-day reports.
    previous = base.model_dump(mode="json")
    previous["schema_version"] = 7
    previous["map_revision"] = "baibai-strategy-map-v12"
    previous["market_observation"]["series"] = previous["market_observation"]["series"][:3]
    previous["market_observation"].pop("us_real_consumption")
    previous_path = tmp_path / "previous-v7"
    previous_path.write_text(encode_json(previous))
    migrated_path = tmp_path / "migrated-v8"
    assert (
        main(
            [
                "build",
                "--base-artifact",
                str(previous_path),
                "--market-observation",
                new_market_path,
                "--out",
                str(migrated_path),
            ]
        )
        == 2
    )

    def save(field, value):
        path = tmp_path / ("v7-" + field)
        path.write_text(encode_json(value))
        return str(path)

    fixed_trial = {
        field: previous["experiment"][field]
        for field in ("baseline", "proposal", "cost", "change_reason")
    }
    assert (
        main(
            [
                "build",
                "--input",
                save("source_input", previous["source_input"]),
                "--proposal",
                save("proposal", fixed_trial),
                "--discovery-input",
                save("discovery_input", previous["discovery_input"]),
                "--price-observation-input",
                save("price_observation_input", previous["price_observation_input"]),
                "--reviews",
                save("reviews", previous["reviews"]),
                "--market-observation",
                new_market_path,
                "--out",
                str(migrated_path),
            ]
        )
        == 0
    )
    migrated = decode_artifact(migrated_path.read_bytes())
    assert migrated.schema_version == 8
    assert migrated.map_revision == current_strategy_map().revision
    assert migrated.market_observation == new_market
    for field in (
        "input_seed_sha256",
        "experiment",
        "discovery_comparison",
        "price_observation",
        "reviews",
    ):
        assert migrated.model_dump(mode="json")[field] == previous[field]

    # Explicitly add just one independent US comparison to the three fixed
    # prior experiments. Routine refresh cannot substitute its input.
    from tests.engine.strategy_lab.test_yen_cash import fixed_us

    from baibai_engine.strategy_lab.yen_cash import compare_yen_cash

    fx = fixed_us()
    fx_reviews = reviews.model_copy(update={"yen_cash": review_for(compare_yen_cash(fx))})
    fx_path = write("yen-cash-input", fx)
    fx_out, fx_refresh, refused = (
        tmp_path / name for name in ("fx-artifact", "fx-refresh", "fx-refused")
    )
    assert (
        main(
            [
                *explicit[:-2],
                "--yen-cash-input",
                fx_path,
                "--reviews",
                write("fx-reviews", fx_reviews),
                "--market-observation",
                old_market_path,
                "--out",
                str(fx_out),
            ]
        )
        == 0
    )
    with_fx = decode_artifact(fx_out.read_bytes())
    previous = base.model_dump(mode="json", exclude={"generation"})
    combined = with_fx.model_dump(
        mode="json", exclude={"generation", "yen_cash_comparison", "yen_cash_input"}
    )
    combined["reviews"].pop("yen_cash")
    assert combined == previous
    assert (
        main(
            [
                "build",
                "--base-artifact",
                str(fx_out),
                "--market-observation",
                new_market_path,
                "--out",
                str(fx_refresh),
            ]
        )
        == 0
    )
    refreshed = decode_artifact(fx_refresh.read_bytes())
    assert refreshed.model_dump(exclude=unchanged) == with_fx.model_dump(exclude=unchanged)
    assert (
        main(
            [
                "build",
                "--base-artifact",
                str(fx_out),
                "--yen-cash-input",
                fx_path,
                "--out",
                str(refused),
            ]
        )
        == 2
    )
    assert not refused.exists()


@pytest.mark.parametrize("replace_observation", [False, True])
def test_base_map_refresh_uses_current_definition_with_or_without_new_observation(
    tmp_path, replace_observation
):
    current = current_strategy_map()
    retained_map = StrategyMap(
        revision="retained-synthetic-map",
        objective="Retained synthetic intent",
        stages=current.stages,
    )
    old_market = _market_observation(99, "b")
    base = build_strategy_artifact(retained_map, None, None, market_observation=old_market)
    market = _market_observation(100, "a")
    before, observation, output = (tmp_path / name for name in ("base", "market", "output"))
    before.write_bytes(artifact_bytes(base))
    observation.write_text(encode_json(market.model_dump(mode="json")))
    assert (
        main(
            [
                "build",
                "--base-artifact",
                str(before),
                *(["--market-observation", str(observation)] if replace_observation else []),
                "--out",
                str(output),
            ]
        )
        == 0
    )
    expected = build_strategy_artifact(
        current,
        None,
        None,
        market_observation=market if replace_observation else old_market,
    )
    assert output.read_bytes() == artifact_bytes(expected)


def test_explicit_cash_benchmark_adds_only_its_result_and_review(tmp_path, capsys):
    fixed = HistoricalPriceInput.model_validate(_input())
    raw = observe_historical_prices(fixed)
    old_review = review_for(raw)
    base = build_strategy_artifact(
        current_strategy_map(),
        None,
        None,
        price_observation_input=fixed,
        reviews=StrategyReviews(policy=None, discovery=None, price_observation=old_review),
    )
    base_path, assumptions_path, draft_path, review_path, final_path, refresh_path = (
        tmp_path / name for name in ("base", "assumptions", "draft", "review", "final", "refresh")
    )
    base_bytes = artifact_bytes(base)
    base_path.write_bytes(base_bytes)
    assumptions = HistoricalPriceCashAssumptions(
        cash_annual_return=Decimal(".006"),
        cost=StrategyCost(buy_fraction=Decimal(".003"), sell_fraction=Decimal(".003")),
    )
    assumptions_path.write_text(assumptions.model_dump_json())
    assert (
        main(
            [
                "build",
                "--base-artifact",
                str(base_path),
                "--price-cash-assumptions",
                str(assumptions_path),
                "--out",
                str(draft_path),
            ]
        )
        == 0
    )
    draft = decode_artifact(draft_path.read_bytes())
    assert draft.historical_price_cash_comparison is not None
    assert draft.reviews == base.reviews
    assert draft.model_dump(exclude={"generation", "historical_price_cash_comparison"}) == (
        base.model_dump(exclude={"generation", "historical_price_cash_comparison"})
    )
    with pytest.raises(ValueError, match="requires a review for each comparison"):
        publish_strategy_view(draft, now=fixed.lineage.outcome_fixed_at)
    review_path.write_text(old_review.model_dump_json())
    assert (
        main(
            [
                "build",
                "--base-artifact",
                str(draft_path),
                "--price-cash-review",
                str(review_path),
                "--out",
                str(final_path),
            ]
        )
        == 2
    )
    assert not final_path.exists()
    new_review = review_for(draft.historical_price_cash_comparison)
    review_path.write_text(new_review.model_dump_json())
    assert (
        main(
            [
                "build",
                "--base-artifact",
                str(draft_path),
                "--price-cash-review",
                str(review_path),
                "--out",
                str(final_path),
            ]
        )
        == 0
    )
    final = decode_artifact(final_path.read_bytes())
    assert final.price_observation == raw
    assert final.price_observation_input == fixed
    assert final.reviews.price_observation == old_review
    assert final.reviews.price_cash == new_review
    assert final.historical_price_cash_comparison == draft.historical_price_cash_comparison
    public = artifact_bytes(publish_strategy_view(final, now=fixed.lineage.outcome_fixed_at))
    assert b'"historical_price_cash_comparison"' in public
    assert b'"first_open"' not in public
    assert main(["build", "--base-artifact", str(final_path), "--out", str(refresh_path)]) == 0
    assert refresh_path.read_bytes() == final_path.read_bytes()
    assert base_path.read_bytes() == base_bytes
    assert (
        main(
            [
                "build",
                "--base-artifact",
                str(final_path),
                "--price-cash-assumptions",
                str(assumptions_path),
                "--out",
                str(tmp_path / "replace"),
            ]
        )
        == 2
    )
    assert not (tmp_path / "replace").exists()
    assert "strategy preparation failed" in capsys.readouterr().err


def test_base_artifact_rejects_mixed_inputs_old_schema_and_serving_view(tmp_path, capsys):
    base = build_strategy_artifact(current_strategy_map(), None, None)
    before, market, old, serving, rejected = (
        tmp_path / name for name in ("base", "market", "old-schema", "serving", "rejected")
    )
    before.write_bytes(artifact_bytes(base))
    market.write_text(encode_json(_market_observation(100, "a").model_dump(mode="json")))
    old.write_text(encode_json({**base.model_dump(mode="json"), "schema_version": 6}))
    serving.write_bytes(
        artifact_bytes(publish_strategy_view(base, now=datetime(2026, 1, 3, tzinfo=UTC)))
    )
    root = ["build", "--base-artifact", str(before), "--out", str(rejected)]
    with pytest.raises(SystemExit) as error:
        main([*root, "--input", "unread", "--market-observation", str(market)])
    assert error.value.code == 2
    for flag in ("--proposal", "--discovery-input", "--price-observation-input", "--reviews"):
        assert main([*root, "--market-observation", str(market), flag, "unread"]) == 2
    for wrong in (old, serving):
        assert (
            main(
                [
                    "build",
                    "--base-artifact",
                    str(wrong),
                    "--market-observation",
                    str(market),
                    "--out",
                    str(rejected),
                ]
            )
            == 2
        )
    # The existing private output policy also prevents replacing the base file.
    assert (
        main(
            [
                "build",
                "--base-artifact",
                str(before),
                "--market-observation",
                str(market),
                "--out",
                str(before),
            ]
        )
        == 2
    )
    assert not rejected.exists()
    assert before.read_bytes() == artifact_bytes(base)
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
