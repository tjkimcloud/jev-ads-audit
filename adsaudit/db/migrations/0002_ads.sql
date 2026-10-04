-- B1 tables: advertisers, ads and their variants/assets, landing pages, the elements Jev sees,
-- Jev's judgments and human reviews. Media and page columns stay NULL until media/page stages
-- exist. Rows are never deleted by the pipeline; stages upsert.
--
-- "Current" rows: variants and assets are never deleted, so a variant or asset that a later
-- observation no longer shows stays in the table. The current ones are those whose
-- last_observed_run AND last_collected_at both equal their ad's (the ad's newest observation).
-- Use the current_variants / current_assets views below rather than repeating that rule.
-- Two observations of one ad with the same collected_at count as one snapshot: the variants of
-- both stay current.

CREATE TABLE advertisers (
    brand       TEXT NOT NULL,
    platform    TEXT NOT NULL CHECK (platform IN ('linkedin', 'meta', 'google', 'chatgpt')),
    platform_id TEXT NOT NULL,
    kind        TEXT,
    verified    INTEGER NOT NULL DEFAULT 0 CHECK (verified IN (0, 1)),
    verified_by TEXT,
    verified_at TEXT,
    PRIMARY KEY (platform, platform_id)
);

CREATE TABLE ads (
    record_id              TEXT PRIMARY KEY,  -- "<platform>:<library_id>"
    platform               TEXT NOT NULL CHECK (platform IN ('linkedin', 'meta', 'google', 'chatgpt')),
    sub_platform           TEXT,
    brand                  TEXT NOT NULL,
    advertiser_platform_id TEXT NOT NULL,
    library_url            TEXT,
    format                 TEXT NOT NULL CHECK (format IN (
        'image', 'video', 'carousel', 'document', 'message', 'text', 'spotlight', 'event',
        'search', 'display', 'youtube', 'card')),
    regions                TEXT NOT NULL DEFAULT '[]',  -- JSON list
    first_seen             TEXT,  -- ISO date
    last_seen              TEXT,  -- ISO date
    still_active           INTEGER CHECK (still_active IN (0, 1)),
    paid_by                TEXT,
    is_thought_leader      INTEGER NOT NULL DEFAULT 0 CHECK (is_thought_leader IN (0, 1)),
    is_partnership         INTEGER NOT NULL DEFAULT 0 CHECK (is_partnership IN (0, 1)),
    is_lead_form           INTEGER NOT NULL DEFAULT 0 CHECK (is_lead_form IN (0, 1)),
    language               TEXT,
    is_subject_brand       INTEGER NOT NULL CHECK (is_subject_brand IN (0, 1)),
    first_observed_run     TEXT REFERENCES runs(run_id),
    last_observed_run      TEXT REFERENCES runs(run_id),
    raw_path               TEXT,
    raw_sha256             TEXT,
    last_collected_at      TEXT,  -- provenance.collected_at (UTC ISO) of the observation the fields come from
    FOREIGN KEY (platform, advertiser_platform_id) REFERENCES advertisers(platform, platform_id)
);

CREATE TABLE variants (
    variant_id            TEXT PRIMARY KEY,  -- "<record_id>#v<index>"
    record_id             TEXT NOT NULL REFERENCES ads(record_id),
    version_index         INTEGER NOT NULL,
    body                  TEXT,
    headline              TEXT,
    description           TEXT,
    cta_text              TEXT,
    display_url           TEXT,
    destination_url_raw   TEXT,
    destination_url_clean TEXT,
    primary_text_cutoff   INTEGER,  -- char index of the "see more" point, or NULL
    last_observed_run     TEXT REFERENCES runs(run_id),
    last_collected_at     TEXT,  -- collected_at of the newest observation that showed this variant
    UNIQUE (record_id, version_index)
);

CREATE TABLE assets (
    asset_id       TEXT PRIMARY KEY,  -- "<variant_id>/a<index>"
    record_id      TEXT NOT NULL REFERENCES ads(record_id),
    variant_id     TEXT NOT NULL REFERENCES variants(variant_id),
    kind           TEXT NOT NULL CHECK (kind IN ('image', 'video', 'carousel_card', 'document_page', 'logo')),
    position       INTEGER NOT NULL,
    source_url     TEXT,
    card_headline        TEXT,  -- carousel card headline
    card_destination_url TEXT,  -- carousel card link, when it differs per card
    path           TEXT,
    thumb_path     TEXT,
    sha256         TEXT,
    phash          TEXT,
    width          INTEGER,
    height         INTEGER,
    aspect_ratio   REAL,
    duration_s     REAL,
    transcript     TEXT,
    ocr_text       TEXT,
    vision_desc    TEXT,  -- JSON (spec 3.1 format)
    vision_model   TEXT,
    vision_version TEXT,
    code_features  TEXT,  -- JSON
    last_observed_run TEXT REFERENCES runs(run_id),
    last_collected_at TEXT  -- collected_at of the newest observation that showed this asset
);

CREATE TABLE pages (
    page_id            TEXT PRIMARY KEY,
    run_id             TEXT REFERENCES runs(run_id),
    clean_url          TEXT NOT NULL,
    final_url          TEXT,
    status             TEXT,
    fetched_at         TEXT,
    title              TEXT,
    h1                 TEXT,
    hero_text          TEXT,
    first_screen_desc  TEXT,  -- JSON
    ctas               TEXT,  -- JSON list
    forms              TEXT,  -- JSON list
    proof_blocks       TEXT,  -- JSON list
    pricing_present    INTEGER CHECK (pricing_present IN (0, 1)),
    content_hash       TEXT,
    screenshot_path    TEXT,
    tags_found         TEXT   -- JSON list
);

CREATE TABLE ad_pages (
    ad_page_id INTEGER PRIMARY KEY,
    record_id  TEXT NOT NULL REFERENCES ads(record_id),
    variant_id TEXT NOT NULL REFERENCES variants(variant_id),
    asset_id   TEXT REFERENCES assets(asset_id),  -- a carousel card's own link; NULL for the variant's link
    page_id    TEXT REFERENCES pages(page_id),    -- NULL when link_kind = 'none'
    link_kind  TEXT NOT NULL CHECK (link_kind IN ('destination', 'lead_form', 'none'))
);

CREATE TABLE elements (
    unit_id           TEXT NOT NULL,  -- creative unit; in B1 one unit per variant (= variant_id)
    element           TEXT NOT NULL,
    record_id         TEXT NOT NULL REFERENCES ads(record_id),
    variant_id        TEXT NOT NULL REFERENCES variants(variant_id),
    payload           TEXT,  -- JSON: exactly what Jev will see
    extraction_method TEXT,
    candidates        TEXT,  -- JSON or NULL
    skipped_reason    TEXT,
    payload_sha256    TEXT,
    PRIMARY KEY (unit_id, element)
);

-- A judgment is tied to the exact content Jev saw: state_sha256 is the element's payload_sha256
-- at judging time. The current judgment for an element is the one whose state_sha256 equals the
-- element's payload_sha256; judgments with other hashes are history from earlier content.
CREATE TABLE judgments (
    judgment_id   INTEGER PRIMARY KEY,
    unit_id       TEXT NOT NULL,
    element       TEXT NOT NULL,
    question_id   TEXT NOT NULL,
    pack          TEXT NOT NULL,
    pack_version  TEXT NOT NULL,
    model         TEXT NOT NULL,
    answer        TEXT,  -- JSON
    probabilities TEXT,  -- JSON
    confidence    REAL,
    state_sha256  TEXT NOT NULL,
    input_tokens  INTEGER,
    cost_usd      REAL,
    latency_ms    INTEGER,
    cache_hit     INTEGER CHECK (cache_hit IN (0, 1)),
    routed_to     TEXT NOT NULL DEFAULT 'none' CHECK (routed_to IN ('none', 'claude', 'human')),
    run_id        TEXT REFERENCES runs(run_id),
    at            TEXT NOT NULL,
    UNIQUE (unit_id, element, question_id, pack_version, model, state_sha256),
    FOREIGN KEY (unit_id, element) REFERENCES elements(unit_id, element)
);

CREATE TABLE reviews (
    review_id        INTEGER PRIMARY KEY,
    judgment_id      INTEGER NOT NULL REFERENCES judgments(judgment_id),
    reviewer         TEXT NOT NULL,
    decision         TEXT NOT NULL CHECK (decision IN ('confirm', 'correct', 'skip')),
    corrected_answer TEXT,  -- JSON
    note             TEXT,
    at               TEXT NOT NULL
);

CREATE INDEX idx_ads_advertiser ON ads(platform, advertiser_platform_id);
CREATE INDEX idx_ads_first_run ON ads(first_observed_run);
CREATE INDEX idx_ads_last_run ON ads(last_observed_run);
CREATE INDEX idx_variants_record ON variants(record_id);
CREATE INDEX idx_variants_last_run ON variants(last_observed_run);
CREATE INDEX idx_assets_record ON assets(record_id);
CREATE INDEX idx_assets_variant ON assets(variant_id);
CREATE INDEX idx_assets_last_run ON assets(last_observed_run);
CREATE INDEX idx_pages_run ON pages(run_id);
CREATE INDEX idx_pages_clean_url ON pages(clean_url);
CREATE UNIQUE INDEX idx_ad_pages_link ON ad_pages(variant_id, link_kind, COALESCE(asset_id, ''));
CREATE INDEX idx_ad_pages_record ON ad_pages(record_id);
CREATE INDEX idx_ad_pages_asset ON ad_pages(asset_id);
CREATE INDEX idx_ad_pages_page ON ad_pages(page_id);
CREATE INDEX idx_elements_record ON elements(record_id);
CREATE INDEX idx_elements_variant ON elements(variant_id);
CREATE INDEX idx_judgments_question ON judgments(question_id);
CREATE INDEX idx_judgments_confidence ON judgments(confidence);
CREATE INDEX idx_judgments_routed ON judgments(routed_to);
CREATE INDEX idx_judgments_run ON judgments(run_id);
CREATE INDEX idx_reviews_judgment ON reviews(judgment_id);

-- The variants and assets shown by each ad's newest observation.
CREATE VIEW current_variants AS
    SELECT v.* FROM variants v JOIN ads a ON a.record_id = v.record_id
    WHERE v.last_observed_run = a.last_observed_run AND v.last_collected_at = a.last_collected_at;

CREATE VIEW current_assets AS
    SELECT s.* FROM assets s JOIN ads a ON a.record_id = s.record_id
    WHERE s.last_observed_run = a.last_observed_run AND s.last_collected_at = a.last_collected_at;
