"""Load workspace.yaml: block secrets, then validate against the schema with readable errors."""

from __future__ import annotations

import re
from pathlib import Path

import yaml
from pydantic import ValidationError

from adsaudit.config.schema import Workspace
from adsaudit.errors import UserError

_B = r"(?<![A-Za-z0-9_-])"
SECRET_PATTERN = re.compile(
    "|".join(
        _B + alt
        for alt in (
            r"sk-[A-Za-z0-9_\-]{16,}",
            r"sk_live_[A-Za-z0-9]{16,}",
            r"rk_live_[A-Za-z0-9]{16,}",
            r"apify_api_[A-Za-z0-9]{10,}",
            r"fc-[A-Za-z0-9]{16,}",
            r"AKIA[0-9A-Z]{16}",
            r"AIza[0-9A-Za-z_\-]{35}",
            r"gh[pousr]_[A-Za-z0-9]{30,}",
            r"github_pat_[A-Za-z0-9_]{30,}",
            r"xox[abprs]-[A-Za-z0-9-]{10,}",
            r"Bearer\s+[A-Za-z0-9._\-]{20,}",
            r"[0-9a-fA-F]{64}(?![0-9a-fA-F])",
        )
    )
)


class WorkspaceConfigError(UserError):
    pass


def load_workspace(root: Path) -> Workspace:
    path = Path(root) / "workspace.yaml"
    if not path.is_file():
        raise WorkspaceConfigError(f"No workspace.yaml in {root}")
    try:
        text = path.read_text(encoding="utf-8")
    except UnicodeDecodeError:
        raise WorkspaceConfigError(f"{path} must be UTF-8 encoded") from None

    # Scan raw text first: catches secrets in comments and keeps them out of YAML error snippets.
    match = SECRET_PATTERN.search(text)
    if match:
        line = text.count("\n", 0, match.start()) + 1
        raise WorkspaceConfigError(
            f"{path}: line {line}: a value looks like an API key. Secrets belong in .env, never in workspace.yaml."
        )

    try:
        raw = yaml.safe_load(text) or {}
    except yaml.YAMLError as exc:
        mark = getattr(exc, "problem_mark", None)
        where = f" at line {mark.line + 1}, column {mark.column + 1}" if mark else ""
        problem = getattr(exc, "problem", None) or ""
        if re.search(r"\S{20,}", problem):
            problem = "<redacted>"
        detail = f": {problem}" if problem else ""
        raise WorkspaceConfigError(f"{path}: invalid YAML{where}{detail}") from None

    try:
        return Workspace.model_validate(raw)
    except ValidationError as exc:
        def _seg(p: object) -> str:
            text = str(p)
            return "<long key>" if len(text) > 24 else text

        lines = [
            f"  {'.'.join(_seg(p) for p in err['loc']) or '(root)'}: {err['msg']}"
            for err in exc.errors()
        ]
        raise WorkspaceConfigError(f"{path} is invalid:\n" + "\n".join(lines)) from None
