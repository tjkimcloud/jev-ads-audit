#!/bin/sh
# Run once after cloning: makes git use the hooks in scripts/hooks.
set -e
git config core.hooksPath scripts/hooks
chmod +x scripts/hooks/pre-commit scripts/private_guard.py
echo "Hooks installed (core.hooksPath = scripts/hooks)."
