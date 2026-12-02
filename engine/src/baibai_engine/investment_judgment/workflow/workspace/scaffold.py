"""銘柄評価と独立検証の下書きを作る。判断内容は生成しない。"""

from __future__ import annotations

from contextlib import closing
from datetime import date, datetime, time
from pathlib import Path
from typing import get_args
from uuid import uuid4

import yaml
from pydantic import BaseModel

from baibai_engine.investment_judgment.company_research.document import ResearchRecord
from baibai_engine.investment_judgment.company_research.store import load_research
from baibai_engine.investment_judgment.contracts import PerspectiveModel
from baibai_engine.investment_judgment.draft_files import load_draft
from baibai_engine.investment_judgment.independent_review.contracts import (
    AssessmentReview,
)
from baibai_engine.investment_judgment.stock_assessment.document import (
    StockAssessmentDocument,
    assessment_core_hash,
)
from baibai_engine.investment_judgment.stock_assessment.price_value import blank_price_value_case
from baibai_engine.investment_judgment.stock_assessment.refresh import scaffold_assessment_refresh
from baibai_engine.investment_judgment.stock_assessment.store import (
    latest_assessment_id,
    load_reviewed_assessment,
)
from baibai_engine.investment_judgment.workflow.workspace.admission import (
    require_authoring_selection,
)
from baibai_engine.investment_judgment.workflow.workspace.files import (
    ResearchWorkspaceConflictError,
    ResearchWorkspaceDataError,
    _dump_yaml,
    _load_mapping,
)
from baibai_engine.investment_judgment.workflow.workspace.publication import (
    _read_publication_identity,
)
from baibai_engine.investment_judgment.workflow.workspace.validation import (
    _research_ticker_dir,
    _review_draft_path,
    _validate_editable_drafts,
)
from baibai_engine.portfolio.holdings.market_observations import read_unadjusted_close
from baibai_engine.primitives.time import JST
from baibai_engine.storage.filesystem import (
    paths_refer_to_same_file,
    write_text_atomic,
    write_text_new,
)
from baibai_engine.storage.sqlite.application.paths import database_path
from baibai_engine.storage.sqlite.application.read import connect_read_only

_PEER_VALUATION_REF = "docs/reference/stock-assessment.md#peer-valuation"

_ASSESSMENT_DRAFT_HEADER = (
    "# 銘柄評価 draft。重要な支持・相反・不足をfindings、investment_case、"
    "conclusion.strongest_countercaseへつなぐ。\n"
    "# 7観点は根拠・対象日を添えて判断、情報不足には不足する事実を記す。票・点数ではない。\n"
    "# 解析モデルの問い・basis・欠測: "
    "docs/reference/stock-assessment.md#analysis-domain-integration\n"
    "# price_value_case: 原観測と両立する条件を、普通株の受取を裏付ける非価格Factと照合する。\n"
    "# model・期間・要求率・Base/Downside: "
    "docs/reference/stock-assessment.md#scenario-arithmetic\n"
    "# 原典の期間・単位を確認し、旧保存入力へ追補しない。\n"
    "# 追加の公開企業レポート: docs/reference/model-observations.md#public-research-reports\n"
    f"# 同業より割安とする場合の比較条件と代替銘柄: {_PEER_VALUATION_REF}\n"
)

_REVIEW_DRAFT_HEADER = (
    "# 独立検算の値を入力する。作者の値をコピーしない。\n"
    "# 観測価格以外の事実で、今回の取得者の普通株への取り分と取得権の期限を確かめる。\n"
    "# 未知を非重要へ言い換えず、引き受ける理由と見返りを記す。\n"
    f"# 同業比較が効く場合は利益基準を替えても優位が残るか検算する: {_PEER_VALUATION_REF}\n"
    "# 原典・仮定・反証と利用限界: "
    "docs/reference/stock-assessment.md#independent-second-pass\n"
)

# --------------------------------------------------------------------------- #
# stock-assessment-scaffold
# --------------------------------------------------------------------------- #


def scaffold_assessment(
    *,
    workspace: Path,
    ticker: str,
    sqlite_path: Path,
    as_of: date,
    retrieved_at: datetime,
    db_path: Path | None = None,
    force: bool = False,
    from_assessment_id: str | None = None,
    from_research_id: str | None = None,
    out: Path | None = None,
) -> dict[str, object]:
    if out is not None and any(
        paths_refer_to_same_file(out, source) for source in (database_path(db_path), sqlite_path)
    ):
        raise ResearchWorkspaceConflictError("assessment export must not replace an input database")
    if from_assessment_id is not None and from_research_id is not None:
        raise ResearchWorkspaceConflictError("choose Research seed or Assessment refresh, not both")
    manifest = _load_mapping(workspace / "manifest.yaml", label="workspace manifest")
    gate = require_authoring_selection(
        manifest, ticker=ticker, action="scaffold research", db_path=db_path
    )
    _validate_editable_drafts(workspace, manifest, gate=gate)
    if out is not None and any(
        paths_refer_to_same_file(out, source)
        for source in (
            workspace / "manifest.yaml",
            workspace / str(manifest.get("domain_inputs_ref") or "domain-inputs.yaml"),
        )
    ):
        raise ResearchWorkspaceConflictError(
            "assessment export must not replace a fixed workspace input"
        )
    directory = _research_ticker_dir(workspace, ticker)
    path = directory / "assessment-draft.yaml"
    identity_path = directory / "assessment-publication.yaml"
    if out is not None and out.resolve() == identity_path.resolve():
        raise ResearchWorkspaceConflictError(
            "assessment export conflicts with publication identity"
        )
    if (path.exists() or path.is_symlink()) and not force:
        raise ResearchWorkspaceConflictError("assessment draft exists; use --force")
    if (
        out is not None
        and (out.exists() or out.is_symlink())
        and out.resolve() != path
        and not force
    ):
        raise ResearchWorkspaceConflictError("assessment export exists; use --force")
    if retrieved_at.utcoffset() is None or as_of > retrieved_at.astimezone(JST).date():
        raise ResearchWorkspaceDataError(
            "assessment date must not follow its aware assessment time"
        )
    if as_of < gate.research_as_of:
        raise ResearchWorkspaceDataError("assessment predates the fixed Research selection")
    # The refresh path preserves saved source/fact dates and does not read a new quote.
    quote = None
    research: ResearchRecord | None = None
    with closing(connect_read_only(database_path(db_path))) as connection:
        connection.execute("BEGIN")
        supersedes_id = latest_assessment_id(connection, ticker)
        if from_research_id is not None:
            research = load_research(connection, from_research_id)
            if research.document.ticker != ticker:
                raise ResearchWorkspaceConflictError("Research seed must belong to this ticker")
            if research.document.as_of > as_of or research.recorded_at > retrieved_at:
                raise ResearchWorkspaceDataError("Research seed is after the assessment time")
        if from_assessment_id is not None:
            pair = load_reviewed_assessment(connection, from_assessment_id)
            if pair.document.input_snapshot.ticker != ticker:
                raise ResearchWorkspaceConflictError("refresh material must belong to this ticker")
    if from_assessment_id is not None:
        payload = scaffold_assessment_refresh(pair, as_of=as_of, assessed_at=retrieved_at)
    else:
        price_cutoff = min(retrieved_at, datetime.combine(as_of, time.max, tzinfo=JST))
        quote = read_unadjusted_close(sqlite_path=sqlite_path, ticker=ticker, at=price_cutoff)
        sources: list[dict[str, object]] = []
        facts: list[dict[str, object]] = []
        if research is not None:
            # Namespaced copies preserve original dates and reference relationships;
            # the new quote can never replace a saved Research fact with the same ID.
            for source in research.document.sources:
                item = source.model_dump(mode="json")
                item["source_id"] = f"research_{source.source_id}"
                sources.append(item)
            for fact in research.document.facts:
                item = fact.model_dump(mode="json")
                item["fact_id"] = f"research_{fact.fact_id}"
                item["source_ids"] = [f"research_{ref}" for ref in fact.source_ids]
                facts.append(item)
        value_capture = None if research is None else research.document.value_capture_hypothesis
        if quote is not None:
            sources.append(
                {
                    "source_id": "market_close",
                    "ticker": ticker,
                    "source_tier": "local_data",
                    "provider": "jquants",
                    "dataset": "jquants_daily_bars",
                    "retrieved_at": retrieved_at.isoformat(),
                    "as_of": quote.price_as_of.isoformat(),
                    "used_for": "market_price",
                }
            )
            facts.append(
                {
                    "fact_id": "market_price_close",
                    "fact_kind": "market_price",
                    "value": quote.close_yen,
                    "unit": "JPY_per_share",
                    "as_of": quote.price_as_of.isoformat(),
                    "source_ids": ["market_close"],
                    "price_basis": "last_close_unadjusted",
                }
            )
        payload = {
            "kind": "stock_assessment",
            "schema_version": 1,
            "input_snapshot": {
                "snapshot_version": 1,
                "producer_model_version": "stock-assessment-v1",
                "ticker": ticker,
                "company_name": None,
                "sector": None,
                "common_factors": [],
                "as_of": as_of.isoformat(),
                "sources": sources,
                "facts": facts,
            },
            "derived": {"metrics": []},
            "price_value_case": blank_price_value_case(),
            "valuation": {
                "status": "unresolved",
                "market_price_fact_id": "market_price_close" if quote else None,
                "horizon_months": None,
                "required_annual_return_pct": None,
                "base": None,
                "downside": None,
                "unresolved_reason": "企業価値未評価" if quote else "quote未取得・企業価値未評価",
            },
            "investment_case": {
                # Keep the causal material without adopting it as a reviewed thesis.
                "explanation": (
                    None
                    if value_capture is None
                    else f"未採択のResearch価値仮説（今回の評価で検証）:\n{value_capture.text}"
                ),
                "invalidation_conditions": [],
                "status": "uncertain",
                "status_reason": None,
                "source_ids": (
                    []
                    if value_capture is None
                    else [f"research_{ref}" for ref in value_capture.source_ids]
                ),
            },
            "model_perspectives": [
                {"model": key, "assessment": None, "summary": None, "source_ids": []}
                for key in get_args(PerspectiveModel)
            ],
            "permanent_loss_risks": [],
            "findings": {
                "business_understanding": (
                    research.document.business_understanding.text
                    if research is not None and research.document.business_understanding is not None
                    else None
                ),
                "value_gap_explanation": None,
                "realization": {
                    "mechanism": None,
                    "timing": "uncertain",
                    "timing_reason": None,
                    "delay_risk": None,
                },
                "hypotheses": [
                    {
                        **hypothesis.model_dump(mode="json"),
                        "source_ids": [f"research_{ref}" for ref in hypothesis.source_ids],
                    }
                    for hypothesis in (() if research is None else research.document.hypotheses)
                ],
                "unresolved_questions": (
                    [] if research is None else list(research.document.unresolved_questions)
                ),
                "source_ids": (
                    []
                    if research is None
                    else [f"research_{source.source_id}" for source in research.document.sources]
                ),
            },
            "conclusion": {
                "stance": "uncertain",
                "assessed_at": retrieved_at.isoformat(),
                "strongest_countercase": None,
            },
            "refresh": None,
        }
    path.parent.mkdir(parents=True, exist_ok=True)
    previous_identity = (
        _read_publication_identity(identity_path) if identity_path.exists() else None
    )
    identity = previous_identity
    same_material = True
    if path.exists():
        previous = _load_mapping(path, label="assessment draft")
        previous_refresh = previous.get("refresh")
        previous_ref = (
            previous_refresh.get("prior_assessment_ref")
            if isinstance(previous_refresh, dict)
            else None
        )
        refresh = payload.get("refresh")
        current_ref = refresh.get("prior_assessment_ref") if isinstance(refresh, dict) else None
        same_material = previous_ref == current_ref
    if identity is None or identity["supersedes_id"] != supersedes_id or not same_material:
        identity = {
            "assessment_id": f"stock-assessment-{uuid4()}",
            "supersedes_id": supersedes_id,
        }
    seed_header = (
        ""
        if research is None
        else (
            f"# 転記元Research: {research.reference.research_id!r} "
            f"sha256={research.reference.payload_sha256}\n"
            "# 原資料の確認時刻を保持した転記。価値・結論・Reviewは別途作成する。\n"
            f"# 元Researchの調査範囲（{research.document.as_of} 時点・未採択の補助）:\n"
            + "".join(
                f"# {line}\n"
                for line in yaml.safe_dump(
                    {"investigated_scope": research.document.investigated_scope},
                    allow_unicode=True,
                    default_style='"',
                ).splitlines()
            )
            + "# 当時の調査範囲であり、今回の評価範囲・再確認済みを意味しない。\n"
        )
    )
    content = _ASSESSMENT_DRAFT_HEADER + seed_header + _dump_yaml(payload)
    # Keep the publication ID across a failed draft write, but never replace a
    # concurrently created identity without explicit force.
    if force:
        write_text_atomic(identity_path, _dump_yaml(identity))
    elif previous_identity is None:
        _write_draft(identity_path, _dump_yaml(identity), force=False)
    elif identity != previous_identity:
        raise ResearchWorkspaceConflictError("publication identity changed; use --force")
    _write_draft(path, content, force=force)
    if out is not None and out.resolve() != path:
        _write_draft(out, content, force=force)
    return {
        "assessment_draft": str(path),
        "price_as_of": None if quote is None else quote.price_as_of.isoformat(),
        "close_yen": None if quote is None else quote.close_yen,
        "from_assessment_id": from_assessment_id,
        "from_research_id": from_research_id,
        "assessment_id": identity["assessment_id"],
        "exported_draft": None if out is None else str(out),
    }


def scaffold_review(
    *, workspace: Path, ticker: str, db_path: Path | None = None, force: bool = False
) -> dict[str, object]:
    """Write the Assessment Review draft bound to the current assessment core hash.

    The review author is a distinct role from the assessment author; this scaffold only
    lays out the recalculation slots and never produces the review conclusions. The
    bound ``reviewed_assessment_sha256`` is what lets ``promote`` detect a stale review.
    The file uses the stable assessment-review.yaml name that promote reads.
    """
    manifest = _load_mapping(workspace / "manifest.yaml", label="workspace manifest")
    gate = require_authoring_selection(
        manifest, ticker=ticker, action="scaffold review", db_path=db_path
    )
    _validate_editable_drafts(workspace, manifest, gate=gate)
    ticker_dir = _research_ticker_dir(workspace, ticker)
    assessment_path = ticker_dir / "assessment-draft.yaml"
    if not assessment_path.exists():
        raise ResearchWorkspaceDataError(
            f"assessment draft not found for {ticker}: {assessment_path}"
        )

    assessment = load_draft(assessment_path, StockAssessmentDocument, label="assessment")
    core_hash = assessment_core_hash(assessment)
    review_path = _review_draft_path(workspace, ticker)
    if (review_path.exists() or review_path.is_symlink()) and not force:
        raise ResearchWorkspaceConflictError(
            f"review draft already exists (use --force to regenerate): {review_path}"
        )

    review_draft = {
        "review_id": f"assessment-review-{uuid4()}",
        "reviewer_role": "independent_second_pass",
        "reviewer_identity": None,
        "reviewed_at": None,
        "reviewed_assessment_sha256": core_hash,
        "primary_source_check": None,
        "checked_source_ids": [],
        "recalculated_projections": [
            {
                "name": name,
                "terminal_value_per_share_yen": None,
                "cash_distribution_per_share_yen": None,
            }
            for name in ("base", "downside")
        ]
        if assessment.valuation.status == "resolved"
        else [],
        "strongest_countercase": None,
        "uncertainty_acceptance_reason": None,
        "review_scope": None,
    }
    header = _REVIEW_DRAFT_HEADER + _enum_field_header(AssessmentReview)
    _write_draft(review_path, header + _dump_yaml(review_draft), force=force)
    return {"review_draft": str(review_path), "reviewed_assessment_sha256": core_hash}


def _write_draft(path: Path, content: str, *, force: bool) -> None:
    if force:
        write_text_atomic(path, content)
        return
    try:
        write_text_new(path, content)
    except FileExistsError as error:
        raise ResearchWorkspaceConflictError(f"draft exists; use --force: {path}") from error


def _enum_field_header(model: type[BaseModel]) -> str:
    """List the draft's closed-vocabulary fields and their allowed values.

    A scaffolded `null` carries no type, so a reviewer filling in `primary_source_check`
    cannot tell a three-way verdict from free prose
    until validation rejects the draft. The values are read off the model rather than
    written down, so a vocabulary change reaches the draft without a second edit.
    """

    lines = []
    for name, field in model.model_fields.items():
        choices = get_args(field.annotation)
        # A single-valued Literal is not a choice — the scaffold already writes it.
        if len(choices) < 2 or not all(isinstance(choice, str) for choice in choices):
            continue
        lines.append(f"# - {name}: {' | '.join(str(choice) for choice in choices)}\n")
    return "".join(lines)
