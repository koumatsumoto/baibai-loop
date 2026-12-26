"""Current application-store schema; opening an older store never migrates it."""

APPLICATION_SCHEMA_VERSION = 32

COMPANY_RESEARCH_SCHEMA_SQL = """
CREATE TABLE company_research (
    research_id TEXT PRIMARY KEY,
    ticker TEXT NOT NULL,
    as_of TEXT NOT NULL,
    recorded_at TEXT NOT NULL,
    prior_research_id TEXT REFERENCES company_research(research_id),
    payload TEXT NOT NULL CHECK (json_valid(payload)),
    payload_sha256 TEXT NOT NULL,
    CHECK (prior_research_id IS NULL OR prior_research_id <> research_id)
) STRICT;
CREATE INDEX company_research_latest_idx
ON company_research(ticker, as_of, recorded_at, research_id);
CREATE TRIGGER company_research_immutable
BEFORE UPDATE ON company_research
BEGIN
    SELECT RAISE(ABORT, 'saved Company Research is immutable');
END;
"""

SCHEMA_SQL = (
    """
CREATE TABLE market_context_assessment (
    context_id TEXT PRIMARY KEY,
    schema_version INTEGER NOT NULL,
    as_of TEXT NOT NULL,
    published_at TEXT NOT NULL,
    supersedes_id TEXT REFERENCES market_context_assessment(context_id),
    payload TEXT NOT NULL CHECK (json_valid(payload))
) STRICT;
CREATE TABLE market_context_assessment_head (
    singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
    context_id TEXT NOT NULL REFERENCES market_context_assessment(context_id)
) STRICT;
CREATE INDEX market_context_assessment_asof_idx
    ON market_context_assessment(as_of, published_at, context_id);

CREATE TABLE position_decision_reference (
    reference TEXT PRIMARY KEY,
    ticker TEXT NOT NULL,
    side TEXT NOT NULL CHECK (side = 'buy'),
    origin TEXT NOT NULL CHECK (origin IN ('proposal', 'retained_reference', 'manual_fact')),
    -- Historic original identity, resolved against the verified v31 archive. New facts lack it.
    proposal_id TEXT,
    source_id TEXT NOT NULL,
    source_digest TEXT,
    CHECK ((origin = 'proposal' AND proposal_id IS NOT NULL)
           OR (origin IN ('retained_reference', 'manual_fact') AND proposal_id IS NULL))
) STRICT;
CREATE TABLE ledger_event (
    append_seq INTEGER PRIMARY KEY,
    event_id TEXT NOT NULL UNIQUE,
    occurred_at TEXT NOT NULL,
    same_instant_order INTEGER NOT NULL CHECK (same_instant_order >= 0),
    event_type TEXT NOT NULL CHECK (
        event_type IN (
            'opening_balance', 'contribution', 'withdrawal', 'reservation',
            'release', 'execution', 'income', 'cost', 'tax_confirmed', 'share_conversion'
        )
    ),
    ticker TEXT,
    decision_reference TEXT,
    payload TEXT NOT NULL CHECK (json_valid(payload)),
    UNIQUE (occurred_at, same_instant_order)
) STRICT;
CREATE INDEX ledger_event_replay_idx
ON ledger_event(occurred_at, same_instant_order, append_seq);
CREATE INDEX ledger_event_decision_idx
ON ledger_event(decision_reference) WHERE decision_reference IS NOT NULL;

CREATE TABLE ledger_meta (
    singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
    schema_version INTEGER NOT NULL,
    portfolio_scope TEXT NOT NULL CHECK (portfolio_scope = 'repository_only'),
    as_of TEXT NOT NULL,
    estimated_exit_tax_rate_bps INTEGER,
    estimated_exit_tax_basis TEXT,
    payload TEXT NOT NULL CHECK (json_valid(payload)),
    CHECK (
        estimated_exit_tax_rate_bps IS NULL
        OR estimated_exit_tax_rate_bps BETWEEN 0 AND 10000
    )
) STRICT;
"""
    + COMPANY_RESEARCH_SCHEMA_SQL
)

__all__ = [
    "APPLICATION_SCHEMA_VERSION",
    "COMPANY_RESEARCH_SCHEMA_SQL",
    "SCHEMA_SQL",
]
