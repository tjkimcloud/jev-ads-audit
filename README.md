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
| `run --stages normalize,elements,judge [--raw DIR] [--mode pilot\|full] [--limit N] [--dry-run] [--yes]` | Run pipeline stages in order under one recorded run. Raw records come from `<workspace>/raw` unless `--raw` is given. Before judging it shows the Jev estimate and asks when it is above `budgets.confirm_above_usd` (`--yes` skips the question). `--dry-run` plans the judge stage without calling Jev. |
| `import-csv FILE --platform P [--out DIR]` | Turn a CSV of ads (one row per variant) into raw records for `run --stages normalize`. Writes to `<workspace>/raw` by default. |
| `review [--reviewer NAME] [--no-browser]` | Open a local review page (127.0.0.1 only) to confirm or correct judgments. Ctrl-C stops it. |
| `eval [--repeat N --yes]` | Write an agreement and calibration report from reviews to `<workspace>/reports/`. `--repeat N` re-asks Jev about N units (paid, needs `--yes`) to measure repeatability. |
| `search QUERY [--brand NAME] [--platform P] [--limit N] [--min-relevance X] [--competitors-only] [--no-jev] [--yes]` | Find the ads that use or are about a topic, paraphrases included, e.g. `adsaudit -w workspaces/acme-demo search "credit limits" --competitors-only`. Jev checks each candidate (every ad when the workspace has 400 or fewer, else the 300 best keyword matches); repeat searches come from the cache for free, and it asks before spending above `budgets.confirm_above_usd`. Prints the matches with their judged angles and an angle summary (what's crowded, which promises and pains no competitor uses) and writes `<workspace>/reports/search-<query>-<time>.md` and `.csv`. `--no-jev` is a free keyword-only search. When nothing matches it lists the closest ads with their scores. Exits with code 3 when more than 20% of the candidates could not be checked (an incomplete result; rerun to retry them). |
| `export --csv` | Export the workspace's data to CSV for spreadsheets. |

Run commands against a workspace with `-w workspaces/<name>`.

`ADSAUDIT_LIVE=1 uv run pytest tests/live -s` runs an opt-in check against the real Jev API (needs a key, costs well under a cent). The default test run and CI skip it.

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
