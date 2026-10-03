# Contributing

## Setup

Requires uv and gitleaks (`brew install gitleaks`, or see the gitleaks docs for Linux/Windows); the commit hooks refuse to run without gitleaks.

```bash
uv sync
sh scripts/install-hooks.sh   # secret scan + private-data guard on commit and push
```

Never bypass the hooks with `--no-verify`. If one blocks you, see [docs/guard.md](docs/guard.md).

## Tests

```bash
uv run pytest -q
```

## Data rules

- Never commit real client data. Use fictional names in code, docs, tests and examples (the demo uses "Acme Data", "Globex Leads" and "Initech Intel").
- Real workspaces belong in `workspaces/`, which is gitignored.
- **Images added under `docs/` or `examples/` can't be content-scanned by the guard. Check every new image by eye for client names, logos, ad creative and account IDs before committing.**

## Issues and commits

- Open an issue when a provider adapter breaks. Platforms change their ad libraries often.
- Write commit messages that describe the change.
