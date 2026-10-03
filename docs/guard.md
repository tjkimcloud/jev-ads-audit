# Private-data guard

Real client data lives in the gitignored `workspaces/` directory and never belongs in this repo. Two checks back that up: `gitleaks` for secrets, and `scripts/private_guard.py` for private paths, opaque files and private terms. Private terms are client and brand names, kept in a blocklist outside the repo (`~/.config/adsaudit/blocklist.txt` or `$ADSAUDIT_BLOCKLIST`). Run `sh scripts/install-hooks.sh` once after cloning to turn on the hooks:

| Hook | Runs |
| --- | --- |
| pre-commit | gitleaks on staged changes, then `private_guard.py --staged` |
| commit-msg | `private_guard.py --message` |
| pre-push | gitleaks on full history plus pushed commits, including merge diffs (any gitleaks or git error refuses the push), then `private_guard.py --pre-push` |

CI runs `--all` and `--history`; the blocklist is required on pushes to main, PRs from forks run with a warning. `--history` scans every branch, so a PR can fail on content elsewhere (fail-closed by design).

## Guard behaviour

These are deliberate. The guard fails closed, so expect the occasional block you have to clear by hand.

- **Submodules fail closed.** A submodule entry (gitlink) can't be read as a file, so it's reported as `unreadable entry` and blocks the commit or push. This repo doesn't use submodules; vendor code as plain files instead.
- **Any local ref named with a private term blocks every push**, not just pushes of that ref. That covers branches, tags and remote-tracking branches (`refs/remotes/...`), because pre-push checks every local ref name. Rename or delete the ref (`git branch -m`, `git tag -d`, `git branch -dr origin/<name>`). Deleting a remote branch with such a name is allowed (`git push origin --delete <name>`), and so is its tracking ref on that remote during that push.
- **Secrets in the stash block pushes too.** The guard's own scan skips `refs/stash`, but gitleaks scans all refs including the stash. Drop or clear the stash entry (`git stash drop`) if it holds a secret.
- **Images in `docs/` and `examples/` aren't content-checked.** PNG, JPEG, GIF, WebP and ICO files there are allowed through. Only their embedded metadata is checked, for exact term matches. The pixels can't be scanned, so **check every screenshot or demo image by eye** for client names, logos, ad creative or account IDs before committing it. Binary files anywhere else are blocked.
- **Matches are loose on purpose.** Case, Unicode width, spaces and punctuation are ignored, so "Acme-Co" matches the term `acmeco`. That can match across word boundaries. Terms must be at least 4 letters or digits.
- **Output never shows a term.** Violations name a term as `#N` (its position among the blocklist's terms). Paths and ref names that contain a term are shown as a hash keyed with the blocklist. To see them in plain text while debugging locally, set `ADSAUDIT_SHOW_PATHS=1`. It's ignored when `CI` is set.
- **Not scanned:** author, committer and tagger names and emails.
