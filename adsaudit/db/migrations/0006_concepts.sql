-- Concepts: the same creative often appears as several library records (one executive's post
-- promoted five times, one image ad with identical copy under four IDs). The concepts stage
-- (adsaudit.stages.concepts) groups the current variants of one brand + platform whose copy is the
-- same or nearly the same, so reports can count each idea once.
--
-- Derived data, rebuilt in full by every concepts run: only current variants have a row in
-- variant_concepts. concept_id is the first 16 hex characters of the sha256 of the sorted member
-- variant ids, so the same grouping always gets the same id. method: 'single' (one member),
-- 'exact' (normalised copy identical) or 'near' (at least one near-duplicate link).

CREATE TABLE concepts (
    concept_id                TEXT PRIMARY KEY,
    brand                     TEXT NOT NULL,
    platform                  TEXT NOT NULL,
    method                    TEXT NOT NULL CHECK (method IN ('single', 'exact', 'near')),
    size                      INTEGER NOT NULL CHECK (size >= 1),
    representative_variant_id TEXT NOT NULL REFERENCES variants(variant_id)
);

CREATE TABLE variant_concepts (
    variant_id TEXT PRIMARY KEY REFERENCES variants(variant_id),
    concept_id TEXT NOT NULL REFERENCES concepts(concept_id)
);

CREATE INDEX idx_variant_concepts_concept ON variant_concepts(concept_id);
CREATE INDEX idx_concepts_brand ON concepts(brand, platform);
