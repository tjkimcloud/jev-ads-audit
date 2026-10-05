"""Shared fixtures for the review page and eval tests: fictional ads, elements and judgments."""

from __future__ import annotations

import hashlib
import json
import sqlite3

RUN = "20261003T000000000000Z-aaaaaa"
PACK_VERSION = "core@1#deadbeef"
MODEL = "jev-1.13.0"
COLLECTED = "2026-10-03T00:00:00+00:00"

WORKSPACE = {
    "name": "acme-demo",
    "subject": {"name": "Acme Data"},
    "brands": [
        {"name": "Acme Data", "role": "subject"},
        {"name": "Globex Leads", "role": "competitor"},
    ],
    "channels": ["linkedin", "meta"],
    "providers": {"judge": "typesafe"},
    "review_capacity_minutes": 45,
    "digest_owner": "Pat Example",
}


def sha(payload: dict) -> str:
    return hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()


def add_run(conn: sqlite3.Connection, run_id: str = RUN, kind: str = "competitor") -> str:
    conn.execute(
        "INSERT INTO runs VALUES (?, 'acme-demo', ?, 'running', '2026-10-03T00:00:00+00:00', NULL, '0.1.0', '{}')",
        (run_id, kind),
    )
    return run_id


def add_ad(
    conn: sqlite3.Connection,
    record_id: str,
    *,
    platform: str = "linkedin",
    brand: str = "Acme Data",
    fmt: str = "image",
) -> str:
    pid = brand.lower().replace(" ", "-")
    conn.execute(
        "INSERT OR IGNORE INTO advertisers (brand, platform, platform_id, kind, verified) VALUES (?, ?, ?, 'page', 1)",
        (brand, platform, pid),
    )
    conn.execute(
        "INSERT INTO ads (record_id, platform, brand, advertiser_platform_id, format, is_subject_brand, "
        "last_observed_run, last_collected_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (record_id, platform, brand, pid, fmt, int(brand == "Acme Data"), RUN, COLLECTED),
    )
    return add_variant(conn, record_id, 0)


def add_variant(conn: sqlite3.Connection, record_id: str, index: int, *, current: bool = True) -> str:
    """A variant of the ad; current = observed in the ad's latest observation."""
    variant = f"{record_id}#v{index}"
    conn.execute(
        "INSERT INTO variants (variant_id, record_id, version_index, last_observed_run, last_collected_at) "
        "VALUES (?, ?, ?, ?, ?)",
        (variant, record_id, index, RUN, COLLECTED if current else "2026-09-01T00:00:00+00:00"),
    )
    return variant


def add_element(conn: sqlite3.Connection, variant: str, element: str, payload: dict) -> str:
    record_id = variant.split("#")[0]
    conn.execute(
        "INSERT INTO elements (unit_id, element, record_id, variant_id, payload, extraction_method, payload_sha256) "
        "VALUES (?, ?, ?, ?, ?, 'code', ?)",
        (variant, element, record_id, variant, json.dumps(payload), sha(payload)),
    )
    return sha(payload)


def choice_answer(choice: str, probabilities: dict[str, float]) -> dict:
    return {
        "type": "choice",
        "choice": choice,
        "confidence": probabilities[choice],
        "probabilities": probabilities,
    }


def noul_answer(p: float) -> dict:
    return {"type": "noul", "noul": p}


def score_answer(score: float, probabilities: dict[str, float], legend: dict[str, str]) -> dict:
    return {
        "type": "score",
        "score": score,
        "confidence": max(probabilities.values()),
        "legend": legend,
        "probabilities": probabilities,
    }


def add_judgment(
    conn: sqlite3.Connection,
    unit_id: str,
    element: str,
    question_id: str,
    answer: dict,
    *,
    state_sha256: str,
    routed_to: str = "none",
    at: str = "2026-10-03T00:00:00+00:00",
    pack_version: str = PACK_VERSION,
    confidence: float | None = None,
) -> int:
    probabilities = answer.get("probabilities")
    if confidence is None:
        confidence = answer.get("confidence")
        if confidence is None and "noul" in answer:
            confidence = max(answer["noul"], 1 - answer["noul"])
    cur = conn.execute(
        "INSERT INTO judgments (unit_id, element, question_id, pack, pack_version, model, answer, probabilities, "
        "confidence, state_sha256, input_tokens, cost_usd, latency_ms, cache_hit, routed_to, run_id, at) "
        "VALUES (?, ?, ?, 'core', ?, ?, ?, ?, ?, ?, 100, 0.0, 5, 0, ?, ?, ?)",
        (
            unit_id,
            element,
            question_id,
            pack_version,
            MODEL,
            json.dumps(answer),
            json.dumps(probabilities) if probabilities is not None else None,
            confidence,
            state_sha256,
            routed_to,
            RUN,
            at,
        ),
    )
    return int(cur.lastrowid)


def add_review(
    conn: sqlite3.Connection,
    judgment_id: int,
    decision: str,
    corrected: dict | None = None,
    *,
    at: str = "2026-10-03T01:00:00+00:00",
) -> None:
    conn.execute(
        "INSERT INTO reviews (judgment_id, reviewer, decision, corrected_answer, note, at) VALUES (?, 'Pat Example', ?, ?, NULL, ?)",
        (judgment_id, decision, json.dumps(corrected) if corrected is not None else None, at),
    )
