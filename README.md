# adsaudit

adsaudit collects public ads from LinkedIn, Meta, Google and ChatGPT, describes each creative, checks the landing page it points to, and uses Jev (TypeSafe's decision model) for fast, typed judgments on every element. The goal is competitor ad intelligence you can sort, filter and export, with the judgment calls made consistently.

**Status:** Foundations (B0): workspace config, database, cost estimates, CSV export, the Jev client and privacy guards are in place. Collection and analysis arrive in later builds.

## Quickstart (no keys needed)

Requires uv and gitleaks (`brew install gitleaks`, or see the gitleaks docs for Linux/Windows); the commit hooks refuse to run without gitleaks.

```bash
git clone <this repo> && cd <repo>
uv sync
sh scripts/install-hooks.sh          # secret scan + private-data guard on every commit and push
uv run adsaudit init acme            # creates workspaces/acme from the Acme template
uv run adsaudit -w workspaces/acme status
uv run adsaudit -w workspaces/acme estimate
uv run adsaudit -w workspaces/acme export --csv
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
| `init <name>` | Create a new workspace under `workspaces/`. |
| `status` | Show what the workspace holds and its current state. |
| `estimate [--pilot]` | Estimate cost before a run. Estimates are padded 25% and list their assumptions. `--pilot` sizes a small trial run. |
| `export --csv` | Export the workspace's data to CSV for spreadsheets. |

Run commands against a workspace with `-w workspaces/<name>`.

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
