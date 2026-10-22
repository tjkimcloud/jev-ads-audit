# Apify ad library actors

adsaudit collects public ad library pages through [Apify](https://apify.com) actors. This page records which actor is used for each library, what it takes and returns, how it is billed, and what is still unverified. It was written from each actor's public documentation (Apify Store page, input schema, README and example output) on 2026-10-22, before any live run. Everything marked **verify** must be checked on the first live run.

You need one key: `APIFY_TOKEN` in `.env` (Apify Console > Settings > API & Integrations). adsaudit sends it only in the `Authorization: Bearer` header, never in a URL, and redacts it from every error message.

## REST API used

adsaudit talks to the Apify API directly with `requests` (no Apify SDK):

| Call | Endpoint | Notes |
| --- | --- | --- |
| Start a run | `POST /v2/actors/{user~actor}/runs` | Body is the actor input. Query: `waitForFinish` (max 60 s), `maxItems`, `maxTotalChargeUsd`, optional `timeout` and `memory`. The older `/v2/acts/` prefix still works; `/v2/actors/` is canonical. |
| Poll a run | `GET /v2/actor-runs/{runId}?waitForFinish=60` | Status: `READY`, `RUNNING`, `SUCCEEDED`, `FAILED`, `TIMING-OUT`, `TIMED-OUT`, `ABORTING`, `ABORTED`. `defaultDatasetId` holds the results; `usageTotalUsd` the cost (only with a token). |
| Abort | `POST /v2/actor-runs/{runId}/abort` | Used when a run passes the client's wait limit (30 min). |
| Read results | `GET /v2/datasets/{datasetId}/items?offset=&limit=&clean=true&format=json` | A plain JSON array; `X-Apify-Pagination-Total` gives the total. |

- `maxItems` only caps pay-per-result actors. All three actors below are pay-per-event, so `maxTotalChargeUsd` is the cap that matters; adsaudit sets it to the batch's reservation × 1.25 (at least $0.01).
- Apify's docs say a just-finished run can show preliminary costs, so adsaudit waits 10 s and reads the run once more before recording `usageTotalUsd`.
- 429 and 5xx responses are retried with Apify's documented backoff (random wait between DELAY and 2 × DELAY, DELAY starting at 0.5 s and doubling). Starting a run is never retried after a read timeout, so a run can't be started (and billed) twice.
- `run-sync-get-dataset-items` is not used: it gives up after 300 s and loses the run if the connection drops.

## Costs

Each batch (one brand × channel × region) reserves `sample × unit price` in the `apify` budget bucket before the run, then records the run's `usageTotalUsd` (or `ads × unit price` when Apify doesn't report it). `budgets.per_run_usd.apify` stops the run before a batch that would pass the cap.

Unit prices in `adsaudit/ops/prices.py` are the FREE-plan list prices below, the highest tier, so estimates stay an upper bound. Paid Apify plans pay less.

## LinkedIn: `memo23/linkedin-ads-scraper`

Chosen because it is the only frequently used LinkedIn Ad Library actor with typed inputs and a documented field list (ad library URL, status, first/last shown dates, image, video and document URLs) and needs no login. Runner-up: `silva95gustavo/linkedin-ad-library-scraper` (more users, but only `startUrls` input and no documented output fields).

- **Price:** pay per event, $0.0015 per ad on the FREE plan (down to $0.0006), plus $0.00005 per run start.
- **Input adsaudit sends:** `startUrls: ["https://www.linkedin.com/ad-library/search?companyIds=<id>"]`, `maxItems` and `maxItemsPerSearch` = the sample, `scrapeAdDetails: true`, `includeEmployerBranding: false`, and `startDate`/`endDate` for the lookback.
- **IDs:** the numeric company ID (the number in the company's ad library search URL). Slugs are skipped with a note.
- **Output fields used:** `adId`, `adLibraryUrl`, `advertiserName`, `advertiserUrl` (`/company/<id>` is checked against the requested ID), `advertiserLogo`, `adStatus`, `format` (`SINGLE_IMAGE`, `VIDEO`, `CAROUSEL`, `DOCUMENT`, `TEXT`, `EVENT`), `headline`, `body`, `ctas[]`, `clickUrl`, `imageUrl`, `imageUrls[]`, `videoUrl`, `videoPosterUrl`, `paidBy`, `firstShownAt`, `lastShownAt`. Other fields (impressions, targeting, `documentUrl`, the actor's own intent score) are kept in the record's provenance.
- **Verify:**
  - the search URL parameters (`companyIds`, `countries`) and whether `startDate`/`endDate` apply to `startUrls`;
  - thought leader ads: not documented; adsaudit flags an ad whose `advertiserUrl` is a member (`/in/`) page;
  - carousel cards: only a flat `imageUrls[]` is documented, so cards have no headline or link unless the actor returns a `cards` list;
  - message ads: format names and the sender field (`sender`/`senderName` are read if present);
  - lead gen form ads: no documented flag;
  - `videoUrl`, `videoPosterUrl`, `imageUrls`, `documentUrl` appear in the field list but in no example.

Example item shape (from the actor's README; values here are fictional):

```json
{
  "adId": "7100000001",
  "adLibraryUrl": "https://example.invalid/ad-library/detail/7100000001",
  "advertiserName": "Globex Leads",
  "advertiserUrl": "https://example.invalid/company/100200300",
  "adStatus": "ACTIVE",
  "format": "VIDEO",
  "headline": "Stop dialing dead numbers.",
  "body": "Globex Leads re-checks every direct dial weekly.",
  "ctas": ["Learn more"],
  "clickUrl": "https://example.invalid/globex/dialer",
  "imageUrl": "https://example.invalid/globex/video-cover.jpg",
  "paidBy": "Globex Leads, Inc.",
  "firstShownAt": "2026-07-01",
  "lastShownAt": "2026-07-25",
  "totalImpressionsRaw": "5k-10k",
  "impressionsByCountry": [{"country": "Germany", "percentage": 100}],
  "scrapedAt": "2026-07-25T19:48:25.821Z"
}
```

## Meta: `apify/facebook-ads-scraper`

Apify's own actor, by far the most used, with a full dataset schema. Outside the EU the Meta Ad Library shows only active commercial ads, so history builds from repeated snapshots. EU-delivered ads are meant for Meta's own Ad Library API (`providers.meta_eu: meta_api`; collector not built yet).

- **Price:** pay per event, $0.0058 per ad on the FREE plan (down to $0.001 on the top plan).
- **Input adsaudit sends:** `startUrls: [{"url": "https://www.facebook.com/ads/library/?active_status=active&ad_type=all&country=<CC>&media_type=all&search_type=page&view_all_page_id=<page id>"}]`, `resultsLimit` = the sample, `activeStatus: "active"`. One run per page and country. Results appear only when the run ends.
- **IDs:** the numeric Facebook page ID (`kind: page`). Instagram-account IDs are skipped with a note.
- **Output fields used:** `adArchiveID`, `pageID`, `pageName`, `startDate(Formatted)`, `endDate(Formatted)`, `isActive`, `publisherPlatform[]` (kept as placements), `collationCount`, and from `snapshot`: `displayFormat` (`IMAGE`, `VIDEO`, `CAROUSEL`, `DCO`, `TEXT`), `body.text`, `title`, `linkDescription`, `ctaText`, `caption` (display URL), `linkUrl`, `images[]`, `videos[]` (`videoHdUrl`, `videoSdUrl`, `videoPreviewImageUrl`), `cards[]` (same copy and media keys per card), `byline`/`disclaimerLabel` (paid by), `brandedContent` (partnership). The ad library link is built as `https://www.facebook.com/ads/library/?id=<adArchiveID>`.
- **Multiple versions:** a `DCO` ad becomes one variant per card. Template placeholders such as `{{product.brand}}` in the ad-level copy are treated as empty.
- **Verify:** the keys inside `snapshot.images[]` (empty in every documented example; `originalImageUrl`/`resizedImageUrl` assumed, like the cards), how instant-form (lead) ads look, other `displayFormat` values (they are skipped and logged), and whether UK ads need the Apify route.

Example item shape (from the actor's README, trimmed; values here are fictional):

```json
{
  "adArchiveID": "8100000001",
  "pageID": "100000000000002",
  "pageName": "Globex Leads",
  "collationCount": 2,
  "startDateFormatted": "2026-09-01T07:00:00.000Z",
  "endDateFormatted": "2026-10-20T07:00:00.000Z",
  "isActive": true,
  "publisherPlatform": ["FACEBOOK", "INSTAGRAM"],
  "snapshot": {
    "displayFormat": "DCO",
    "body": {"text": "{{product.brand}}"},
    "title": "{{product.name}}",
    "caption": "globex.example.invalid",
    "cards": [
      {"body": "Version 1: verified emails, no credit limits.", "title": "Headline 1", "linkDescription": "Start free",
       "ctaText": "Sign up", "linkUrl": "https://example.invalid/globex/v1",
       "originalImageUrl": "https://example.invalid/globex/meta-v1.jpg"}
    ],
    "images": [],
    "videos": []
  }
}
```

## Google: `silva95gustavo/google-ads-scraper`

The Google Ads Transparency Center actor with the longest track record and most reviews. Its output has per-region and per-surface stats (Search, YouTube, ...) and the ad's variations. Alternative: `scrapesage/google-ads-transparency-scraper` (typed inputs including name and domain search, but no text-ad copy until a paid add-on lands).

- **Price:** pay per event, $0.0019 per ad on the FREE plan (down to $0.0009), plus $0.00005 per run start. Video re-hosting is billed extra and off.
- **Input adsaudit sends:** `startUrls: [{"url": "https://adstransparency.google.com/advertiser/<AR id>?region=<CC>"}]`, `resultsLimit` = the sample, `skipDetails: false`, `ocr: false`, no asset or preview downloads. `resultsLimit` can be overshot; adsaudit reads at most the sample.
- **IDs:** the advertiser ID (`AR...`, `kind: legal_entity`).
- **Output fields used:** `creativeId`, `advertiserId` (checked against the requested ID), `advertiserName`, `adLibraryUrl`, `format` (`TEXT` = search, `IMAGE` = display, `VIDEO` = YouTube), `firstShown`, `lastShown`, `previewUrl`, `regionStats[].regionCode`, `regionStats[].surfaceServingStats[].surfaceCode` (stored as the ad's surfaces), `variations[]` (`description`, `cta`, `clickUrl`, `imageUrl`, one variant each).
- **Verify:** the headline key (not documented; `headline` or a `headlines` list is read if present, and a list stays a list), the video URL key (`videoUrl` assumed), display URL, active status (none; derived dates only), and the meaning of the `targeting` flags.

Example item shape (from the actor's README; values here are fictional):

```json
{
  "adLibraryUrl": "https://example.invalid/advertiser/AR00000000000000000002/creative/CR00000000000000000001",
  "advertiserId": "AR00000000000000000002",
  "advertiserName": "Globex Leads LLC",
  "creativeId": "CR00000000000000000001",
  "format": "IMAGE",
  "firstShown": "2026-07-04",
  "lastShown": "2026-10-17",
  "previewUrl": "https://example.invalid/globex/g-preview-1",
  "regionStats": [{"regionCode": "US", "surfaceServingStats": [{"surfaceCode": "YOUTUBE"}, {"surfaceCode": "SEARCH"}]}],
  "variations": [
    {"clickUrl": "https://example.invalid/globex/trial", "cta": "SIGN UP",
     "description": "Verified contact data, no credit limits.", "imageUrl": "https://example.invalid/globex/g-1.png"}
  ]
}
```

## First live run checklist

1. `adsaudit resolve`, then `adsaudit collect --dry-run` to see the plan and estimate.
2. Collect one brand per channel with a small sample (`--brands`, `--channels`, `sampling.pilot_per_brand: 3`).
3. Compare a few raw records in `<workspace>/raw/<run_id>/` with the library pages by eye, especially the **verify** items above, and check `failures` for skipped items.
4. Compare the recorded cost with the Apify Console's run cost, and set the unit prices in `adsaudit/ops/prices.py` to your plan's.
5. Fix any mapping, bump the mapper's `ADAPTER_VERSION`, and update this page.

## Terms

Ad libraries and Apify actors have their own terms of service. adsaudit only reads public ad library pages through the provider you configure; you are responsible for using each source within its terms.
