-- Keyword search: a full-text index over the copy of current variants, and a record of every
-- search with its ranked results.
--
-- ad_text_fts is derived data: adsaudit.search.index.refresh_text_index rebuilds it from the
-- current_variants / current_assets views (text = headline, body, description, CTA, card
-- headlines and OCR text, de-duplicated). text_index_state holds the signature of the data it was
-- built from, so a search can tell cheaply whether it is stale.

CREATE VIRTUAL TABLE ad_text_fts USING fts5(
    unit_id UNINDEXED,
    brand UNINDEXED,
    platform UNINDEXED,
    text,
    tokenize = 'unicode61 remove_diacritics 2',
    prefix = '2 3'
);

CREATE TABLE text_index_state (
    id           INTEGER PRIMARY KEY CHECK (id = 1),
    signature    TEXT NOT NULL,
    refreshed_at TEXT NOT NULL
);

-- One row per search. The search runs under a 'maintenance' run, whose cost rows (stage
-- 'search') are the ledger; cost_usd repeats their total for convenience.
CREATE TABLE searches (
    search_id  TEXT PRIMARY KEY,
    run_id     TEXT NOT NULL REFERENCES runs(run_id),
    query      TEXT NOT NULL,
    filters    TEXT NOT NULL,  -- JSON: brand, platform, competitors_only, min_relevance, limit, no_jev
    created_at TEXT NOT NULL,
    candidates INTEGER NOT NULL,
    matches    INTEGER NOT NULL,
    cost_usd   REAL NOT NULL DEFAULT 0
);

-- Every match of a search, in rank order. relevance is Jev's P(about the topic) and role its
-- topic_role answer; both are NULL for a keyword-only (--no-jev) search.
CREATE TABLE search_results (
    search_id TEXT NOT NULL REFERENCES searches(search_id),
    unit_id   TEXT NOT NULL,
    relevance REAL,
    role      TEXT CHECK (role IN ('central', 'secondary', 'passing')),
    rank      INTEGER NOT NULL,
    PRIMARY KEY (search_id, unit_id)
);

CREATE INDEX idx_searches_run ON searches(run_id);
