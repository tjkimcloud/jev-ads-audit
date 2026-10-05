-- Code facts about an element (word count, stats, named competitors, ...) live beside the payload,
-- not inside it: the payload is exactly what Jev sees, and payload_sha256 covers only the payload,
-- so a change in facts alone never invalidates judgments. JSON (canonical form); NULL when the
-- element is skipped or has no facts.
ALTER TABLE elements ADD COLUMN facts TEXT;
