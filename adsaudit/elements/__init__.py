"""Element extraction: what Jev sees for each creative unit (spec 4.1-4.3).

Modules: `extract` (per-format rules, pure), `facts` (code facts), `text` (truncation, sentences),
`language` (English check). The stage that loads units and stores rows is
`adsaudit.stages.elements`.

Element rows (`elements` table)
-------------------------------
One row per (unit_id, element) for the eight elements hook, body, offer, visual, whole, page,
match, subject. Exactly one of these holds:

- `payload` is a JSON object and `skipped_reason` is NULL: the judge asks about it.
- `payload` is NULL and `skipped_reason` names why: the judge skips it.

`payload` is exactly what Jev sees, nothing more. Code facts are stored beside it in the `facts`
column (migration 0003) and are never sent to Jev. `payload`, `candidates` and `facts` are
canonical JSON (sorted keys, compact separators, non-ASCII kept). `payload_sha256` = SHA-256 of
the stored `payload` text only; NULL when skipped. A judgment is current when its
`state_sha256` equals the element's `payload_sha256`, so a change in facts alone (for example a
brand added to the workspace) updates `facts` without making judgments stale.

Payload schema
--------------
Every field below is optional unless marked (req): a field is present only when the ad has that
material (no nulls, empty strings or empty lists). All text is untrusted ad copy stored as is.

| Element | Field | Type | Meaning |
|---|---|---|---|
| hook | `text` | str | Primary text up to the "see more" cutoff, cut at a word boundary (feed, feed video, carousel) |
| hook | `image_text` | str | First line of the first image's OCR text (feed); of card 1 (carousel); of the image (ChatGPT) |
| hook | `card_headline` | str | Carousel card 1 headline |
| hook | `on_screen_text` | str | Video/vertical on-screen text (OCR): full for Reels/Stories and YouTube, first line for feed video |
| hook | `transcript_opening` | str | Opening window of the transcript: whole sentences within 4 words/second of the window (3 s feed video and Reels/Stories, 5 s YouTube); the first sentence always, cut to the budget if longer |
| hook | `headline` | str | Google search headline 1; LinkedIn text/spotlight headline; ChatGPT card title |
| hook | `cover_text` | str | Document ad cover page OCR text |
| hook | `opening_line` | str | Message ad: first line of the message |
| hook | `largest_text` | str | Display ad: first line of the render's OCR text |
| body | `text` | str | Full primary text; description (search, text/spotlight, ChatGPT); message body; display render text after its first line |
| body | `transcript` | str | Full transcript (YouTube; Reels/Stories together with `text`) |
| offer | `headline` | str | Headline under the image / CTA headline (feed, video, carousel, document, YouTube) |
| offer | `cta` | str | CTA button or link text |
| offer | `card_headlines` | list[str] | Carousel: every card's headline, in card order |
| offer | `headlines` | list[str] | Google search headlines 2 and 3 |
| offer | `display_path` | str | Google search display URL path only, no scheme, host or query ("pricing") |
| offer | `render_cta_line` | str | Display ad: the render line containing the CTA text, else the render's last line |
| offer | `lead_form` | true | The ad opens a lead-gen form |
| whole | `hook`, `body`, `offer` | object | The hook/body/offer payloads above; each present only when that element isn't skipped |
| whole | `visual` | str | Image reference (`img-<sha256>`) of the ad's prepared image, when the media stage has one |
| visual | `image` (req) | str | Image reference (`img-<sha256>` of the prepared JPEG at media/<sha[:2]>/<sha>.jpg); the judge attaches the file |
| subject | `ad` (req) | object | The body payload (the hook's when the body is missing) |
| subject | `subject` (req) | object | `name` (req), `positioning` (req), `proof_points` (list[str], when a file is configured; at most 20 points and 2,000 characters) |
| page | `title` | str | Page <title>, when it differs from the h1 |
| page | `h1` | str | First <h1> |
| page | `hero` | str | Approximate hero: text after the h1 up to the next h2/h3, at most 40 words (no rendered first screen with the keyless fetcher, so there is no first-screen description) |
| page | `ctas` | list[str] | Page calls to action, at most 6 |
| page | `forms` | list[str] | "form with N fields" / "embedded <provider> form, fields unknown" |
| page | `proof` | list[str] | "<kind>: <text>" proof blocks (stat, logos, testimonial, rating), at most 5 |
| page | `pricing_shown` | true | The page shows prices |
| match | `ad_promise` | object | The hook payload |
| match | `ad_offer` | object | The offer payload |
| match | `ad_stats` | list[str] | Ad stats the page does NOT state verbatim (code checks exact matches first), at most 5 |
| match | `page_h1`, `page_hero`, `page_ctas` | str, str, list[str] | As in the page payload |
| match | `relevant_lines` | list[str] | Page lines sharing 2+ content words with the ad, or holding a number from an unmatched ad stat; at most 6 of 200 characters, h1/hero lines left out |

page and match need a landing page fetched by the pages stage (`adsaudit.stages.pages`) with
status ok; any other status makes both unassessable (skipped `page_status_<status>`).

Facts column
------------
match rows carry `ad_stats` (every stat in the ad's text) and `ad_stats_exact_on_page` (those
the page states verbatim, ignoring case and spaces): the exact check of `claimed_stat_on_page`,
done in code. `facts` (hook and body rows; visual rows carry only `is_video` bool; match rows as above; NULL for other elements and for skipped rows), computed in
code over the element's text fields, never asked of Jev: `word_count` int, `char_count` int,
`contains_number` bool (a number not glued to letters: B2B, Q3, COVID-19 and ISO 27001 don't
count), `stats` list of distinct {`kind`: range|money|percent|plus|multiple, `text`: as
written} (phone numbers excluded), `named_competitors` list[str] (workspace brand names other
than the advertiser's own, as configured), `is_question` bool (any field's opening sentence
ends with "?"), `reading_level` float|null (Flesch reading ease; null under 8 words); hook
only: `truncated` bool (the primary text was cut at "see more").

Candidates
----------
`candidates` (hook only, else NULL): when the visible primary text (`hook.text`) has two or more
sentences, a JSON object with keys "c0".."c3" (up to four, in order) mapping to sentence text.
A trailing fragment cut by the "see more" cutoff is not a candidate. The judge asks
`hook_candidate` (a choice over these keys) first.

`extraction_method` values
--------------------------
hook: feed_text_to_cutoff, feed_video_text_and_opening, vertical_on_screen_and_opening,
youtube_opening_5s, search_headline_1, carousel_card_1_and_text, document_cover,
message_first_line, headline, card_title_and_image_text, display_first_text_line.
body: primary_text, transcript_and_primary_text, transcript, search_description, description,
message_body, display_remaining_text.
offer: headline_and_cta, headline_cta_and_card_headlines, search_headlines_2_3_and_path,
headline_led_cta, card_cta, message_cta, display_cta_line.
whole: hook_body_offer. visual: prepared_image. subject: ad_body_and_subject. page: page_blocks.
match: ad_vs_page_blocks.

`skipped_reason` values
-----------------------
All elements: non_english (the whole unit). hook: no_primary_text_or_image_text,
no_primary_text_or_transcript, no_primary_text_or_card_1, no_on_screen_text_or_transcript,
no_transcript, no_headline, no_headline_or_image_text, no_cover_text, no_message_body,
no_render_text. body: no_body_text, no_description, no_transcript,
no_transcript_or_primary_text, no_message_body, no_remaining_render_text. offer:
no_cta_or_headline, no_cta, no_offer_text, no_render_text. visual: no_prepared_image,
no_visual_asset, no_visual_in_format. page, match: no_landing_page_fetched, no_destination_url,
page_status_blocked, page_status_gated, page_status_404, page_status_error, page_status_none
(lead-gen form ad); page: no_page_text; match: no_ad_text.
whole: no_ad_text. subject: own_brand_ad, no_subject_positioning, no_ad_text.
"""
