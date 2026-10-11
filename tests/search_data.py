"""Shared fixtures for the keyword search tests: a fictional workspace, hand-built ads and a fake Jev."""

from __future__ import annotations

import hashlib
import json
import threading
from pathlib import Path
from unittest.mock import MagicMock

from adsaudit.judge.client import PROVIDERS
from adsaudit.stages.judge import estimate_tokens

RUN = "20261003T000000000000Z-aaaaaa"
COLLECTED = "2026-10-03T00:00:00+00:00"
MODEL = PROVIDERS["typesafe"]["model"]

WORKSPACE_YAML = """\
name: acme-demo
subject:
  name: Acme Data
  positioning: "Verified contact data without per-record credit limits."
brands:
  - {{name: Acme Data, role: subject}}
  - {{name: Globex Leads, role: competitor}}
  - {{name: Initech Intel, role: competitor}}
channels: [linkedin, meta, google]
packs: [core]
providers:
  judge: typesafe
budgets:
  per_run_usd: {{jev: {cap}}}
  confirm_above_usd: {confirm}
"""


def write_workspace(root: Path, *, cap: float = 1.0, confirm: float = 3.0) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    (root / "workspace.yaml").write_text(WORKSPACE_YAML.format(cap=cap, confirm=confirm), encoding="utf-8")
    return root


def add_run(conn, run_id: str = RUN) -> str:
    conn.execute(
        "INSERT OR IGNORE INTO runs VALUES (?, 'acme-demo', 'competitor', 'succeeded', ?, ?, '0.1.0', '{}')",
        (run_id, COLLECTED, COLLECTED),
    )
    return run_id


def add_ad(
    conn,
    record_id: str,
    *,
    brand: str = "Globex Leads",
    platform: str = "linkedin",
    headline: str | None = None,
    body: str | None = None,
    description: str | None = None,
    cta: str | None = None,
    cards: tuple[str, ...] = (),
    ocr: tuple[str, ...] = (),
    library_url: str | None = None,
    collected: str = COLLECTED,
    run_id: str = RUN,
) -> str:
    """One ad with one current variant (unit id "<record_id>#v0"). Returns the unit id."""
    add_run(conn, run_id)
    pid = brand.lower().replace(" ", "-")
    conn.execute(
        "INSERT OR IGNORE INTO advertisers (brand, platform, platform_id, kind, verified) VALUES (?, ?, ?, 'page', 1)",
        (brand, platform, pid),
    )
    conn.execute(
        "INSERT INTO ads (record_id, platform, brand, advertiser_platform_id, format, is_subject_brand, library_url, "
        "last_observed_run, last_collected_at) VALUES (?, ?, ?, ?, 'image', ?, ?, ?, ?)",
        (record_id, platform, brand, pid, int(brand == "Acme Data"), library_url, run_id, collected),
    )
    unit = f"{record_id}#v0"
    conn.execute(
        "INSERT INTO variants (variant_id, record_id, version_index, body, headline, description, cta_text, "
        "last_observed_run, last_collected_at) VALUES (?, ?, 0, ?, ?, ?, ?, ?, ?)",
        (unit, record_id, body, headline, description, cta, run_id, collected),
    )
    for i, card in enumerate(cards):
        conn.execute(
            "INSERT INTO assets (asset_id, record_id, variant_id, kind, position, card_headline, last_observed_run, "
            "last_collected_at) VALUES (?, ?, ?, 'carousel_card', ?, ?, ?, ?)",
            (f"{unit}/c{i}", record_id, unit, i, card, run_id, collected),
        )
    for i, text in enumerate(ocr):
        conn.execute(
            "INSERT INTO assets (asset_id, record_id, variant_id, kind, position, ocr_text, last_observed_run, "
            "last_collected_at) VALUES (?, ?, ?, 'image', ?, ?, ?, ?)",
            (f"{unit}/i{i}", record_id, unit, 100 + i, text, run_id, collected),
        )
    return unit


def add_element(conn, unit: str, element: str, payload: dict) -> str:
    text = json.dumps(payload, sort_keys=True)
    digest = hashlib.sha256(text.encode()).hexdigest()
    record_id = unit.split("#")[0]
    conn.execute(
        "INSERT INTO elements (unit_id, element, record_id, variant_id, payload, extraction_method, payload_sha256) "
        "VALUES (?, ?, ?, ?, ?, 'code', ?)",
        (unit, element, record_id, unit, text, digest),
    )
    return digest


def add_judgment(conn, unit: str, element: str, qid: str, answer: dict) -> None:
    digest = conn.execute(
        "SELECT payload_sha256 FROM elements WHERE unit_id = ? AND element = ?", (unit, element)
    ).fetchone()[0]
    conn.execute(
        "INSERT INTO judgments (unit_id, element, question_id, pack, pack_version, model, answer, state_sha256, at) "
        "VALUES (?, ?, ?, 'core', 'core@2#test', ?, ?, ?, ?)",
        (unit, element, qid, MODEL, json.dumps(answer), digest, COLLECTED),
    )


def choice(key: str) -> dict:
    return {"type": "choice", "choice": key, "confidence": 0.9}


def noul(p: float) -> dict:
    return {"type": "noul", "noul": p}


class FakeJev:
    """Answers search relevance requests with rule(state) -> (p, role); every other request gets
    deterministic pack answers (first choice key, noul 0.7, score 1)."""

    def __init__(self, rule=None):
        self.rule = rule or (lambda state: (0.9, "central"))
        self.bodies: list[dict] = []
        self.lock = threading.Lock()

    @property
    def search_bodies(self) -> list[dict]:
        return [b for b in self.bodies if "about_topic" in b["questions"]]

    @staticmethod
    def _pack_answer(q):
        if q["type"] == "choice":
            keys = list(q["criteria"])
            probs = {k: (0.8 if i == 0 else 0.2 / (len(keys) - 1)) for i, k in enumerate(keys)}
            return {"type": "choice", "choice": keys[0], "confidence": 0.8, "probabilities": probs}
        if q["type"] == "noul":
            return {"type": "noul", "noul": 0.7}
        n = len(q["criteria"])
        probs = {str(i): (0.7 if i == 1 else 0.3 / (n - 1)) for i in range(n)}
        return {"type": "score", "score": 1, "confidence": 0.7, "probabilities": probs}

    def __call__(self, endpoint, headers=None, data=None, timeout=None):
        body = json.loads(data)
        with self.lock:
            self.bodies.append(body)
        questions = body["questions"]
        if "about_topic" in questions:
            p, role = self.rule(body["state"])
            answers = {
                "about_topic": {"type": "noul", "noul": p},
                "topic_role": {"type": "choice", "choice": role, "confidence": 0.8, "probabilities": {role: 0.8}},
            }
        else:
            answers = {qid: self._pack_answer(q) for qid, q in questions.items()}
        r = MagicMock()
        r.status_code = 200
        r.headers = {}
        payload = {"model": MODEL, "answers": answers, "usage": {"input_tokens": estimate_tokens(body["state"], questions)}}
        r.json.return_value = payload
        r.text = json.dumps(payload)
        return r


def ad_text(state: dict) -> str:
    return " ".join(str(v) for v in state["ad"].values()).lower()
