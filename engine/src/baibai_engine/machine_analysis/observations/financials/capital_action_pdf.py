"""Read completed share changes and separate signed listed-successor plans from JPX PDFs."""

from __future__ import annotations

import gzip
import hashlib
import io
import json
import re
import sqlite3
import unicodedata
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, datetime
from typing import TYPE_CHECKING

from pypdf import PdfReader
from pypdf.errors import PdfReadError

from baibai_engine.machine_analysis.observations.disclosures.listed_successor import (
    ListedSuccessorPlanEvidence,
    extract_listed_successor_plan,
)
from baibai_engine.machine_analysis.observations.financials.pdf_statements import (
    disclosure_identity,
)
from baibai_engine.primitives.time import JST

CAPITAL_ACTION_REVISION = "capital-actions-v3-repeated-completion"
_DATE = r"(20\d{2})年(\d{1,2})月(\d{1,2})日"

if TYPE_CHECKING:
    import duckdb


@dataclass(frozen=True, slots=True)
class CapitalAction:
    ticker: str
    issued_shares: int
    effective_date: date
    received_at: datetime
    source_url: str
    source_sha256: str
    disclosure_number: str
    description: str
    # Older/manual observations do not establish a separate publication date.
    published_on: date | None = None

    def after_as_of(self, as_of: date) -> bool:
        return self.effective_date > as_of or (
            self.published_on is not None and self.published_on > as_of
        )


def _subsequent_conversion(texts: Sequence[str], *, issuer: str | None) -> tuple[int, date] | None:
    if issuer is None:
        return None
    candidates: list[tuple[int, date]] = []
    for text in texts:
        if "重要な後発事象" not in text:
            continue
        completed = re.findall(
            r"当社は、[^。]*?当社が発行する([A-Z]種優先株式)について、[^。]*?"
            + _DATE
            + r"付で\1[\d,]+株を取得し、同日、取得した\1"
            r"(?:全て|すべて)を消却(?:いたしました|しました)",
            text,
        )
        if not completed:
            continue
        if len(completed) != 1:
            return None
        kind, year, month, day = completed[0]
        try:
            effective = date(int(year), int(month), int(day))
        except ValueError:
            return None
        # The completed class and exercise date must belong to the conversion
        # table on this page, not an earlier resolution or a separate cash call.
        sections = re.findall(r"転換の内容(.*?)\d+\.取得の内容", text)
        if len(sections) != 1 or set(re.findall(r"[A-Z]種優先株式", sections[0])) != {kind}:
            return None
        section = sections[0]
        if any(term in section for term in ("予定", "見込", "未定")):
            return None
        owners = re.findall(r"取得株式の種類(.*?)\d+取得請求権行使日", section)
        if owners != [issuer + kind]:
            return None
        dates = re.findall(r"取得請求権行使日" + _DATE, section)
        totals = re.findall(r"増加後の発行済み普通株式総数([\d,]+)株", section)
        increases = re.findall(r"転換により増加する普通株式数([\d,]+)株", section)
        if dates != [(year, month, day)] or len(totals) != 1 or len(increases) != 1:
            return None
        total, increase = (int(values[0].replace(",", "")) for values in (totals, increases))
        if not 0 < increase < total:
            return None
        candidates.append((total, effective))
    return candidates[0] if len(candidates) == 1 else None


def extract_completed_conversion(
    content: bytes, *, source_url: str, received_at: datetime, as_of: date
) -> CapitalAction | None:
    """Read explicit completed totals, never plans or inferred treasury balances."""
    ticker, disclosure_number = disclosure_identity(source_url)
    if received_at.utcoffset() is None:
        raise ValueError("capital action receipt requires a timezone")
    try:
        pages = PdfReader(io.BytesIO(content)).pages
        if not pages:
            return None
        texts = [
            re.sub(r"\s+", "", unicodedata.normalize("NFKC", page.extract_text() or ""))
            for page in pages
        ]
    except (PdfReadError, ValueError):
        return None
    header = texts[0]
    match = re.search(_DATE, header)
    if match is None or not re.search(
        r"コード(?:番号|:)" + re.escape(ticker) + r"(?:URL|[^0-9A-Z]|$)", header
    ):
        return None
    try:
        published = date(*(int(part) for part in match.groups()))
    except ValueError:
        return None
    # A later disclosure cannot enter an earlier price date merely because it
    # describes an earlier effective date. Receipt vintage is checked separately.
    if published > min(as_of, received_at.astimezone(JST).date()):
        return None
    text = "".join(texts)
    issuers = re.findall(r"上場会社名(.+?)上場取引所", header)
    subsequent = _subsequent_conversion(texts, issuer=issuers[0] if len(issuers) == 1 else None)
    same_day = re.findall(
        r"本日、本株式交付の効力が発生(?:し[、,]|しました[。.]|いたしました[。.])", text
    )
    if same_day:
        values = re.findall(
            r"本転換の結果、当(?:行|社)普通株式の発行済株式数は([\d,]+)株となり", text
        )
        # The overview and results can repeat completion of the same share
        # delivery. Count final totals, not mentions of that completion.
        if len(values) != 1 or "重要な後発事象" in text:
            return None
        issued, effective = int(values[0].replace(",", "")), published
        description = "completed_common_share_conversion_total"
    elif subsequent is not None:
        issued, effective = subsequent
        description = "completed_post_period_common_share_conversion_total"
    else:
        return None
    if issued <= 0 or effective > published:
        return None
    return CapitalAction(
        ticker=ticker,
        issued_shares=issued,
        effective_date=effective,
        received_at=received_at,
        source_url=source_url,
        source_sha256=hashlib.sha256(content).hexdigest(),
        disclosure_number=disclosure_number,
        description=description,
        published_on=published,
    )


def extract_capital_action_observation(
    content: bytes, *, source_url: str, received_at: datetime, as_of: date, known_at: datetime
) -> CapitalAction | ListedSuccessorPlanEvidence | None:
    """Classify one retained original without mapping a plan to an actual share change."""
    if known_at.utcoffset() is None or received_at.utcoffset() is None:
        raise ValueError("capital action clocks require timezones")
    if received_at > known_at:
        return None
    action = extract_completed_conversion(
        content, source_url=source_url, received_at=received_at, as_of=as_of
    )
    if action is not None:
        return action
    return extract_listed_successor_plan(
        content,
        source_url=source_url,
        received_at=received_at,
        as_of=as_of,
        known_at=known_at,
    )


@dataclass(frozen=True, slots=True)
class CapitalActionObservations:
    completed: dict[str, tuple[CapitalAction, ...]]
    listed_successor_plans: dict[str, ListedSuccessorPlanEvidence]


def _plan_terms(plan: ListedSuccessorPlanEvidence) -> tuple[object, ...]:
    return (
        tuple(sorted(plan.participants, key=lambda participant: participant.ticker)),
        plan.initial_agreement_on,
        plan.successor_legal_name,
        plan.planned_effective_date,
        plan.planned_last_trading_date,
        plan.planned_delisting_date,
        plan.planned_listing_date,
        plan.listing_market,
        tuple(sorted(plan.conditions)),
    )


def _latest_observed_plans(
    candidates: dict[str, list[ListedSuccessorPlanEvidence]],
) -> dict[str, ListedSuccessorPlanEvidence]:
    result = {}
    for ticker, observations in candidates.items():
        identities = {
            (
                tuple(sorted(participant.ticker for participant in plan.participants)),
                plan.initial_agreement_on,
            )
            for plan in observations
        }
        if len(identities) != 1:
            # A different signed agreement is not an established supersession.
            # The singular observation cannot resolve independent plans.
            continue
        latest = max(plan.published_on for plan in observations)
        latest_terms = tuple(plan for plan in observations if plan.published_on == latest)
        if len({_plan_terms(plan) for plan in latest_terms}) != 1:
            # Capture order is not disclosure order. Conflicting signed terms on
            # the same publication date cannot identify one observed plan.
            continue
        # Both parties may publish the same plan. Choose their own exact original
        # where available, never duplicate the economic event or infer execution.
        result[ticker] = min(
            latest_terms,
            key=lambda plan: (
                plan.source_ticker != ticker,
                plan.received_at,
                plan.disclosure_number,
                plan.source_sha256,
            ),
        )
    return result


def read_capital_action_observations(
    connection: sqlite3.Connection | duckdb.DuckDBPyConnection,
    *,
    as_of: date,
    tickers: Sequence[str],
    known_at: datetime,
) -> CapitalActionObservations:
    """Read retained originals once, preserving completed and planned meanings separately."""
    if known_at.utcoffset() is None:
        raise ValueError("capital action cutoff requires timezone")
    selected = set(tickers)
    if not selected:
        return CapitalActionObservations({}, {})
    completed: dict[str, list[CapitalAction]] = {}
    plans: dict[str, list[ListedSuccessorPlanEvidence]] = {}
    rows = connection.execute(
        "SELECT b.expected_resources_json, b.completed_at_utc, r.resource_name, r.requested_url, "
        "r.received_at_utc, r.content_type, r.body_gzip FROM jpx_source_bundles b "
        "JOIN jpx_source_responses r ON r.bundle_id=b.bundle_id "
        "WHERE b.collection_name='capital_actions' AND b.completed_at_utc IS NOT NULL "
        "ORDER BY r.received_at_utc, b.bundle_id, r.resource_name"
    )
    while batch := rows.fetchmany(8):
        for manifest, completed_at, resource, url, received, media_type, compressed in batch:
            ticker, disclosure = disclosure_identity(str(url))
            try:
                timestamp = datetime.fromisoformat(str(received))
                bundle_complete = datetime.fromisoformat(str(completed_at))
                if timestamp.utcoffset() is None or bundle_complete.utcoffset() is None:
                    raise ValueError("capital action receipt has no timezone")
                # A finite packet exists at its last captured original, not
                # when the first document of its expected membership arrived.
                if timestamp > known_at or bundle_complete > known_at:
                    continue
                if (
                    dict(json.loads(str(manifest))).get(resource) != url
                    or resource != "pdf:" + disclosure
                ):
                    raise ValueError("capital action original differs from source manifest")
                if str(media_type).split(";", 1)[0].strip().lower() != "application/pdf":
                    raise ValueError("capital action PDF has an incompatible media type")
            except ValueError:
                # A valid jointly disclosed plan can also be observed from the
                # other participant's original. Unrelated malformed receipts are
                # not evidence for a selected issuer.
                if ticker in selected:
                    raise
                continue
            observation = extract_capital_action_observation(
                gzip.decompress(bytes(compressed)),
                source_url=str(url),
                received_at=timestamp,
                as_of=as_of,
                known_at=known_at,
            )
            if isinstance(observation, CapitalAction):
                if ticker in selected and not observation.after_as_of(as_of):
                    completed.setdefault(ticker, []).append(observation)
            elif observation is not None:
                for participant in observation.participants:
                    if participant.ticker in selected:
                        plans.setdefault(participant.ticker, []).append(observation)
    return CapitalActionObservations(
        completed={ticker: tuple(actions) for ticker, actions in completed.items()},
        listed_successor_plans=_latest_observed_plans(plans),
    )
