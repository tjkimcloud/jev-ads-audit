"""Where a workspace's files live. A workspace is a folder containing workspace.yaml."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from adsaudit.errors import UserError


@dataclass(frozen=True)
class WorkspacePaths:
    root: Path

    @property
    def config(self) -> Path:
        return self.root / "workspace.yaml"

    @property
    def db(self) -> Path:
        return self.root / "audit.db"

    @property
    def cache(self) -> Path:
        return self.root / "cache"

    @property
    def raw(self) -> Path:
        """Immutable copies of the raw records each run normalized, under raw/<run_id>/."""
        return self.root / "raw"


def resolve_workspace(arg: str | None) -> WorkspacePaths:
    value = arg or os.environ.get("ADSAUDIT_WORKSPACE")
    if not value:
        raise UserError("No workspace given. Pass --workspace PATH or set ADSAUDIT_WORKSPACE.")
    root = Path(value).expanduser().resolve()
    if not (root / "workspace.yaml").is_file():
        raise UserError(f"{root} has no workspace.yaml")
    return WorkspacePaths(root)
