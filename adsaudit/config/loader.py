"""Load workspace.yaml: block secrets, then validate against the schema with readable errors."""

from __future__ import annotations

import re
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import yaml
from pydantic import ValidationError

from adsaudit.config.schema import Workspace
from adsaudit.errors import UserError

SECRET_PATTERN = re.compile(
    r"(sk-[A-Za-z0-9_\-]{16,}|apify_api_[A-Za-z0-9]{10,}|fc-[A-Za-z0-9]{16,}|AKIA[0-9A-Z]{16})"
)


class WorkspaceConfigError(UserError):
    pass


def _strings(node: Any) -> Iterator[str]:
    if isinstance(node, str):
        yield node
    elif isinstance(node, dict):
        for key, value in node.items():
            yield from _strings(key)
            yield from _strings(value)
    elif isinstance(node, list):
        for item in node:
            yield from _strings(item)


def load_workspace(root: Path) -> Workspace:
    path = Path(root) / "workspace.yaml"
    if not path.exists():
        raise WorkspaceConfigError(f"No workspace.yaml in {root}")
    try:
        raw = yaml.safe_load(path.read_text()) or {}
    except yaml.YAMLError as exc:
        raise WorkspaceConfigError(f"{path}: invalid YAML: {exc}") from None

    if any(SECRET_PATTERN.search(s) for s in _strings(raw)):
        raise WorkspaceConfigError(
            f"{path}: a value looks like an API key. Secrets belong in .env, never in workspace.yaml."
        )

    try:
        return Workspace.model_validate(raw)
    except ValidationError as exc:
        lines = [
            f"  {'.'.join(str(p) for p in err['loc']) or '(root)'}: {err['msg']}"
            for err in exc.errors()
        ]
        raise WorkspaceConfigError(f"{path} is invalid:\n" + "\n".join(lines)) from None
