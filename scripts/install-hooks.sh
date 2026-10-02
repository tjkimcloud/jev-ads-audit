#!/bin/sh
# Run once after cloning: makes git use the hooks in scripts/hooks.
set -e
git config core.hooksPath scripts/hooks
chmod +x scripts/hooks/pre-commit scripts/hooks/commit-msg scripts/hooks/pre-push \
  scripts/private_guard.py scripts/install-hooks.sh
echo "Hooks installed (core.hooksPath = scripts/hooks): pre-commit, commit-msg, pre-push."
