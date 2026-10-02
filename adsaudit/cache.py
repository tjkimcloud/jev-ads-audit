"""Content-addressed JSON disk cache, so a rerun never pays twice for the same input.

The key hashes everything that affects the answer (for Jev: model, state, questions),
so changing any of them is a guaranteed miss.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any


def cache_key(*parts: Any) -> str:
    """SHA-256 of the parts as canonical JSON (dict keys sorted).

    Parts must be plain JSON: anything else raises ValueError rather than being hashed by
    its str(), which can embed a memory address (never hits) or collide. Lists and tuples
    serialize the same, so they hash the same; that is intended.
    """
    try:
        canonical = json.dumps(parts, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    except TypeError as exc:
        raise ValueError(f"cache key parts must be plain JSON: {exc}") from exc
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


class DiskCache:
    def __init__(self, root: Path, namespace: str):
        self.dir = Path(root) / namespace

    def _path(self, key: str) -> Path:
        return self.dir / f"{key}.json"

    def get(self, key: str) -> Any | None:
        path = self._path(key)
        if not path.exists():
            return None
        try:
            return json.loads(path.read_text())
        except (json.JSONDecodeError, OSError):
            return None

    def put(self, key: str, value: Any) -> None:
        self.dir.mkdir(parents=True, exist_ok=True)
        path = self._path(key)
        tmp = path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(value))
        tmp.replace(path)
