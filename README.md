# adsaudit

adsaudit collects public ads from LinkedIn, Meta, Google and ChatGPT, describes each creative, checks the landing page it points to, and uses Jev (TypeSafe's decision model) for fast, typed judgments on every element. The goal is competitor ad intelligence you can sort, filter and export, with the judgment calls made consistently.

**Status:** B1-A: data model, element finding, question packs, Jev judging, review page, eval and CSV import are in place, on top of the B0 foundations (workspace config, database, cost estimates, CSV export, privacy guards). Collection adapters arrive next; until then, ads come in as raw JSON records or through `import-csv`.

## Quickstart (no keys needed)

Requires uv and gitleaks (`brew install gitleaks`, or see the gitleaks docs for Linux/Windows); the commit hooks refuse to run without gitleaks.

```bash
git clone <this repo> && cd <repo>
uv sync
sh scripts/install-hooks.sh          # secret scan + private-data guard on every commit and push
uv run adsaudit init acme --demo     # workspaces/acme: the Acme template plus 60 synthetic raw ads
uv run adsaudit -w workspaces/acme status
uv run adsaudit -w workspaces/acme estimate
uv run adsaudit -w workspaces/acme run --stages normalize,elements,judge --dry-run   # no Jev calls
uv run adsaudit -w workspaces/acme dashboard          # one offline HTML file in workspaces/acme/reports/
uv run adsaudit -w workspaces/acme export --csv
```

With a Jev key in `.env`, drop `--dry-run` to judge the synthetic ads for real (a few cents at most), then review and measure:

```bash
uv run adsaudit -w workspaces/acme run --stages normalize,elements,judge
uv run adsaudit -w workspaces/acme review           # confirm or correct judgments in the browser
uv run adsaudit -w workspaces/acme eval             # agreement and calibration report
```

The demo workspace is "Acme Data", with competitors "Globex Leads" and "Initech Intel". All fictional.

## Your own workspace

```bash
uv run adsaudit init my-brand
cp .env.example .env                 # then add your keys
# Edit workspaces/my-brand/workspace.yaml (brands, IDs, budgets)
uv run adsaudit -w workspaces/my-brand estimate --pilot
```

Keys go in `.env` (or your keychain), never in `workspace.yaml`. Set one Jev key, `TYPESAFE_API_KEY` or `OPENROUTER_API_KEY`. If both are set, TypeSafe is used. The other keys in `.env.example` are used from build B1 onward.

## Commands

| Command | What it does |
| --- | --- |
| `init <name> [--demo]` | Create a new workspace under `workspaces/`. `--demo` also copies 60 synthetic Acme ads into its `raw/` folder. |
| `status` | Show what the workspace holds and its current state. |
| `estimate [--pilot]` | Estimate cost before a run. Estimates are padded 25% and list their assumptions. `--pilot` sizes a small trial run. |
| `run --stages normalize,media,elements,concepts,judge [--raw DIR] [--mode pilot\|full] [--limit N] [--dry-run] [--yes]` | Run pipeline stages in order under one recorded run. Raw records come from `<workspace>/raw` unless `--raw` is given. Before judging it shows the Jev estimate and asks when it is above `budgets.confirm_above_usd` (`--yes` skips the question). `--dry-run` plans the judge stage without calling Jev. |
| `media [--limit N]` | Download each current ad image (images, carousel cards, document pages, logos, video posters) and store a Jev-ready JPEG plus a thumbnail under `<workspace>/media/` (gitignored). Public addresses only, one request per second per host, 20 MB and 20 s per image. Already prepared images are skipped; failures are logged with the host only. Same as `run --stages media`. |
| `concepts` | Group repeated creatives into concepts: current variants of one brand and platform whose copy is identical, or nearly identical (word 3-shingle Jaccard of at least 0.85, with images within 8 bits of dHash when both are hashed), become one concept represented by its earliest-collected variant. Free, offline, rebuilt in full each time; prints variants and concepts per brand. Same as `run --stages concepts`. Rerun it after `normalize` so new ads are grouped. |
| `import-csv FILE --platform P [--out DIR]` | Turn a CSV of ads (one row per variant) into raw records for `run --stages normalize`. Writes to `<workspace>/raw` by default. |
| `review [--reviewer NAME] [--no-browser] [--mode ads\|cards] [--focus \| --questions IDS] [--ads N]` | Open a local review page (127.0.0.1 only) to confirm or correct judgments. Ctrl-C stops it. See [Reviewing judgments](#reviewing-judgments). |
| `eval [--repeat N --yes]` | Write an agreement and calibration report from reviews to `<workspace>/reports/`. `--repeat N` re-asks Jev about N units (paid, needs `--yes`) to measure repeatability. |
| `search QUERY [--brand NAME] [--platform P] [--limit N] [--min-relevance X] [--competitors-only] [--no-jev] [--yes] [--count concepts\|variants]` | Find the ads that use or are about a topic, paraphrases included, e.g. `adsaudit -w workspaces/acme-demo search "credit limits" --competitors-only`. Jev checks each candidate (every ad when the workspace has 400 or fewer, else the 300 best keyword matches); repeat searches come from the cache for free, and it asks before spending above `budgets.confirm_above_usd`. Prints the matches with their judged angles and an angle summary (what's crowded, which promises and pains no competitor uses) and writes `<workspace>/reports/search-<query>-<time>.md` and `.csv`. `--no-jev` is a free keyword-only search. When nothing matches it lists the closest ads with their scores. Exits with code 3 when more than 20% of the candidates could not be checked (an incomplete result; rerun to retry them). The angle summary counts each concept once (`--count variants` counts every matching ad). |
| `dashboard [--out PATH] [--max-images N] [--count concepts\|variants]` | Build one self-contained HTML file to open in a browser or share: competitor profiles (hook, pain, promise, offer, proof, persona, tone and visual distributions, with example ads), a brand × pain and brand × promise market map that flags open and crowded angles, a filterable ad gallery and your saved searches. Uses current ads and judgments; a reviewer's correction replaces Jev's answer and is marked. Thumbnails from `media` are embedded (at most N, default 400). Profiles, the market map and search counts count each concept once by default, through its representative's judgments (`--count variants` counts every ad variant); each brand also shows its Thought Leader share. The file makes no network requests. Writes `<workspace>/reports/dashboard-<time>.html` (or `--out`) and prints the path, e.g. `adsaudit -w workspaces/acme-demo dashboard`. |
| `brief-data [--brand NAME] [--count concepts\|variants] [--out FILE]` | Print (or write) one JSON document with exactly the numbers a written brief may use, each with a stable `fact_id` such as `globex-leads.offer_type.demo`. See [Written briefs](#written-briefs). |
| `check-brief FILE.md --data DATA.json` | Check a written brief against `brief-data`: every number, cited fact and cited ad must be in the data. Exits 0 when clean, 4 with violations. |
| `export --csv` | Export the workspace's data to CSV for spreadsheets. |

Run commands against a workspace with `-w workspaces/<name>`.

## CSV import

`import-csv` reads a UTF-8 CSV (Excel's "CSV UTF-8" is fine) with one row per ad variant. Rows that share a `library_id` become variants of one ad, in row order; ad-level fields come from the ad's first row.

Required columns: `library_id`, `advertiser_platform_id`, `advertiser_name`, `format`, `library_url`, `first_seen`, `last_seen`, `still_active`, `body`, `headline`, `description`, `cta_text`, `destination_url`, `image_url`, `regions` (semicolon-separated). Cells may be empty.

Optional columns:

| Column | Values | Effect |
| --- | --- | --- |
| `is_thought_leader` | `true`/`false`, `1`/`0`, `yes`/`no` (any case; empty = false) | Marks a LinkedIn Thought Leader ad: posted from an employee's profile and labelled "Promoted by" the company. The dashboard shows each brand's Thought Leader share and a badge on these ads. |
| `author` | the person who posted it | Accepted but not stored yet. |

Other extra columns are ignored. Every row is checked before anything is written; errors name the row and column, never the cell value.

## Reviewing judgments

`review` opens a page where you check what Jev answered. By default it shows **one ad per screen** (ad view): every answer Jev gave about that ad, grouped by the part of the ad it looked at. Each group says what Jev saw:

- **Hook**: what shows in the feed before "see more". Jev judges the opening on purpose, so the text stops where the feed cuts it. Open **Full ad** to read the rest.
- **Body**: the full post copy.
- **Offer**: the headline and the button.
- **Whole ad**: hook, body and offer together.

**Full ad** shows the ad's headline, body, button, format and brand, with a link to its ad library page.

For each answer, confirm it, pick the right answer instead, or skip it. **Confirm all remaining on this ad** confirms only the answers you haven't touched on this ad yet. Your corrections and skips stay as they are.

| Key | Ad view | Card mode |
| --- | --- | --- |
| `↑` `↓` | Move between answers | |
| `Enter` | Confirm the selected answer | Confirm, or save the picked correction |
| `1`–`9` | Correct to that option (picking Jev's own answer confirms it) | Pick an option |
| `S` | Skip | Skip |
| `J` / `K` | Next / previous ad | |
| `N` | | Write a note |

The header tracks progress, for example "Ad 3 of 15 · 41 of 120 answers reviewed".

Make a session shorter:

```bash
uv run adsaudit -w workspaces/acme review --focus            # 8 key questions: hook_type, primary_pain, main_promise,
                                                             # offer_type, proof_in_copy, primary_persona, awareness_stage, tone
uv run adsaudit -w workspaces/acme review --questions hook_type,tone --ads 15   # chosen questions, at most 15 ads
uv run adsaudit -w workspaces/acme review --mode cards       # the older one-answer-per-screen view
```

`--ads N` spreads the ads evenly across brands (for example Acme Data and Globex Leads). A session fits in `review_capacity_minutes` from `workspace.yaml`, at about 8 seconds per answer in ad view and 20 seconds per answer in card mode. It always holds whole ads, and whatever doesn't fit carries over to the next session. Answers you have already confirmed or corrected don't come back.

`ADSAUDIT_LIVE=1 uv run pytest tests/live -s` runs an opt-in check against the real Jev API (needs a key, costs well under a cent). The default test run and CI skip it.

## Written briefs

Written competitor briefs are drafted by Claude inside your own Claude Code session, so no Anthropic API key is needed. The repo ships a skill at `.claude/skills/adsaudit-brief/SKILL.md`; open Claude Code in the repo and ask, for example, "write competitor briefs for workspaces/acme-demo" or "what is Globex Leads doing?".

The skill:

1. Runs `adsaudit -w <ws> brief-data --out <ws>/reports/brief-data-<date>.json`. The JSON holds the dashboard's numbers as facts: per brand the ad and concept counts, every distribution (value, count, n, share), visual yes-rates, multi-label pain and promise shares, Thought Leader share and example ads; the market's open and crowded angles; the subject brand's positioning; review coverage and sample-size flags. Ad copy sits under `untrusted_text` and is treated as data, never instructions.
2. Writes `<ws>/reports/brief-<brand-slug>-<date>.md` per competitor: positioning, what they say, how it looks, offers and funnel, crowded vs open angles, 3 to 5 test ideas for your brand (each a labeled hypothesis tied to a fact or ad), and caveats. Every claim cites fact_ids or ad ids in brackets.
3. Runs `adsaudit check-brief <brief> --data <json>` and fixes every violation until it passes.

`check-brief` is the guard. A number passes only if it matches a fact cited in the same paragraph, bullet or table row: "N of M" its count and n, a percentage its share to the nearest whole percent, a ratio two cited facts, any other number a count or n. Every cited id must be a fact_id or an example ad in the data, quoted ad copy with digits must match an example hook, and a claim resting on a cell with n below 5 must say "directional". Spelled-out numbers are not checked, so the skill writes digits.

## Privacy

- No telemetry.
- Secrets live only in `.env` or your keychain.
- Everything under `workspaces/` and `private/` is gitignored, and the git hooks block those paths anyway.
- Private terms (client and brand names) go in `~/.config/adsaudit/blocklist.txt`. The guard checks commits, messages and pushes against them without ever printing a term. See [docs/guard.md](docs/guard.md).
- For public CI, add the blocklist as the `ADSAUDIT_BLOCKLIST` Actions secret. Pushes fail without it; pull requests from forks can't read secrets and run with a warning.

## Data

Each workspace keeps one SQLite file at `workspaces/<name>/audit.db`. Keep it on a local disk, not a synced or network folder. Use the CSV export to work in spreadsheets.

## Credits

Inspired by Matt Berman's Jev ad-analysis demo: https://x.com/TheMattBerman/status/2100654891756589230. Prior work: https://github.com/moritzkremb/jev-meta-ads-analyzer.

## License

MIT. See [LICENSE](LICENSE).
