"""Independent review chronology shared by both markets and both judgment stages."""

from datetime import UTC, datetime


def review_is_in_order(
    prepared_at: datetime, reviewed_at: datetime, *, by: datetime | None = None
) -> bool:
    """A review follows its own draft and, when recording it, has actually happened by then."""
    if prepared_at.utcoffset() is None or reviewed_at.utcoffset() is None:
        return False
    review = reviewed_at.astimezone(UTC)
    return prepared_at.astimezone(UTC) <= review and (
        by is None or (by.utcoffset() is not None and review <= by.astimezone(UTC))
    )
