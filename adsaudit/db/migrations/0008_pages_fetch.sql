-- Landing-page stage (adsaudit.stages.pages): what a fetch records beyond the 0002 columns.
-- One pages row per (clean_url, run): a URL is fetched at most once per run, and earlier runs'
-- rows stay as history for change detection.

ALTER TABLE pages ADD COLUMN fetcher TEXT;           -- provider that fetched it: 'http' (firecrawl later)
ALTER TABLE pages ADD COLUMN http_status INTEGER;    -- last hop's HTTP status, NULL when no response
ALTER TABLE pages ADD COLUMN redirect_chain TEXT;    -- JSON list: cleaned URLs of the hops after the first
ALTER TABLE pages ADD COLUMN error TEXT;             -- why status isn't ok (host only, never the URL)
ALTER TABLE pages ADD COLUMN lines TEXT;             -- JSON list: visible text lines (capped), for ad-page matching
ALTER TABLE pages ADD COLUMN content_changed INTEGER CHECK (content_changed IN (0, 1));  -- vs the URL's previous ok fetch; NULL when none

CREATE UNIQUE INDEX idx_pages_url_run ON pages(clean_url, run_id);
