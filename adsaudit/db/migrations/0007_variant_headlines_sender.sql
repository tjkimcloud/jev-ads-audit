-- B1-B source adapters: Google search headlines as a JSON list (so a "|" inside a headline never
-- splits it; NULL when the source gave a single headline) and the sender of a message ad.
-- Numbered 0007: 0006 is reserved for concept grouping on a parallel branch.

ALTER TABLE variants ADD COLUMN headlines TEXT;
ALTER TABLE variants ADD COLUMN sender TEXT;
