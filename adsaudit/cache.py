"""Content-addressed JSON disk cache, so a rerun never pays twice for the same input.

The key hashes everything that affects the answer (for Jev: model, state, questions),
so changing any of them is a guaranteed miss.

Layout: <root>/<namespace>/<key[:2]>/<key>.json. Writes go to a unique temp file in the
same directory and are moved into place with os.replace, so concurrent writers of one key
never collide and a reader only ever sees a complete entry.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import tempfile
from pathlib import Path
from typing import Any


def cache_key(*parts: Any) -> str:
    """SHA-256 of the parts as canonical JSON (dict keys sorted).

    Parts must be plain JSON: anything else (NaN, infinity, nesting too deep) raises ValueError
    rather than being hashed by its str(), which can embed a memory address (never hits)
    or collide. Lists and tuples serialize the same, so they hash the same; that is intended.
    """
    try:
        canonical = json.dumps(parts, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)
    except (TypeError, ValueError, RecursionError) as exc:
        raise ValueError(f"cache key parts must be plain JSON: {exc}") from exc
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


class DiskCache:
    def __init__(self, root: Path, namespace: str):
        self.dir = Path(root) / namespace

    def _path(self, key: str) -> Path:
        return self.dir / key[:2] / f"{key}.json"

    def get(self, key: str) -> Any | None:
        path = self._path(key)
        if not path.exists():
            return None
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except (ValueError, RecursionError, OSError):
            # ValueError covers bad JSON, bad UTF-8 and ints over Python's digit limit.
            return None

    def put(self, key: str, value: Any) -> None:
        payload = json.dumps(value)
        path = self._path(key)
        path.parent.mkdir(parents=True, exist_ok=True)
        # Unique temp file per write, in the target's directory so os.replace stays atomic.
        fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=key[:16], suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(payload)
            os.replace(tmp, path)
        except BaseException:
            with contextlib.suppress(OSError):
                os.unlink(tmp)
            raise
