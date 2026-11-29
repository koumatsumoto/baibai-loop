"""Bound the daily SEC fetches independently of Alpaca and machine publication."""

from collections.abc import Mapping, Sequence, Set
from dataclasses import dataclass
from datetime import date

# Provider-validated 10-digit CIK and accession; an annual amendment remains a metadata candidate.
type SecPeriodicAccession = tuple[str, str]


@dataclass(frozen=True, slots=True)
class USSecIntakePlan:
    scanned_through: date | None
    requested: tuple[SecPeriodicAccession, ...]
    deferred: tuple[SecPeriodicAccession, ...]

    @property
    def by_issuer(self) -> dict[str, tuple[str, ...]]:
        """Request Submissions and CompanyFacts once per issuer, not per accession."""
        grouped: dict[str, list[str]] = {}
        for cik, accession in self.requested:
            grouped.setdefault(cik, []).append(accession)
        return {cik: tuple(accessions) for cik, accessions in grouped.items()}

    def pending_after(
        self, completed: Set[SecPeriodicAccession]
    ) -> tuple[SecPeriodicAccession, ...]:
        """Persist this queue with the scanned date; attempts alone are not completion."""
        # Unattempted work gets a turn even when the first accession repeatedly fails.
        return tuple(key for key in (*self.deferred, *self.requested) if key not in completed)


def plan_us_sec_intake(
    *,
    scanned_through: date | None,
    filings_by_index_day: Mapping[date, Sequence[SecPeriodicAccession] | None],
    usable_ciks: Set[str] | None,
    completed: Set[SecPeriodicAccession],
    previous_pending: Sequence[SecPeriodicAccession],
    max_filings: int,
) -> USSecIntakePlan:
    """Plan from validated, as-of SEC index days, not the JP/US exchange calendar.

    Supply every expected SEC index day in the window. None is unavailable or
    unpublished; an empty sequence means the index arrived with no periodic rows.
    A missing usable roster is None, not a verified empty roster.
    """
    if type(max_filings) is not int or max_filings < 0:
        raise ValueError("SEC intake requires a nonnegative filing limit")
    queue = dict.fromkeys(
        key
        for key in previous_pending
        if key not in completed and (usable_ciks is None or key[0] in usable_ciks)
    )
    if usable_ciks is None:
        return USSecIntakePlan(scanned_through, (), tuple(queue))

    for day, filings in sorted(filings_by_index_day.items()):
        if scanned_through is not None and day <= scanned_through:
            continue
        if filings is None:
            break
        for key in sorted(filings):
            if key[0] in usable_ciks and key not in completed:
                queue.setdefault(key)
        scanned_through = day

    needed = tuple(queue)
    return USSecIntakePlan(scanned_through, needed[:max_filings], needed[max_filings:])
