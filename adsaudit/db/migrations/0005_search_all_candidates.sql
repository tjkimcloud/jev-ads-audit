-- search_results keeps every candidate Jev checked, not only the matches, so an empty result can
-- be trusted and inspected: `matched` marks the matches (relevance >= min relevance and role
-- other than none), and role may now be 'none'. Rank covers all rows: matches first, in match
-- order, then the rest by relevance.
--
-- A table rebuild, because 0004's CHECK on role can't be altered in place. Nothing references
-- search_results, so dropping and renaming it is safe with foreign keys on.

CREATE TABLE search_results_new (
    search_id TEXT NOT NULL REFERENCES searches(search_id),
    unit_id   TEXT NOT NULL,
    relevance REAL,
    role      TEXT CHECK (role IN ('central', 'secondary', 'passing', 'none')),
    rank      INTEGER NOT NULL,
    matched   INTEGER NOT NULL DEFAULT 1 CHECK (matched IN (0, 1)),
    PRIMARY KEY (search_id, unit_id)
);

INSERT INTO search_results_new (search_id, unit_id, relevance, role, rank, matched)
    SELECT search_id, unit_id, relevance, role, rank, 1 FROM search_results;

DROP TABLE search_results;

ALTER TABLE search_results_new RENAME TO search_results;
