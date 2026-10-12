"""End to end on the fictional Acme workspace: `adsaudit run` with Jev mocked at requests.post."""

from __future__ import annotations

import json
import shutil
import sqlite3
import threading
from contextlib import closing
from pathlib import Path
from unittest.mock import MagicMock

import pytest
import requests

from adsaudit import cli
from adsaudit.judge.client import PROVIDERS
from adsaudit.packs import build_requests, load_packs
from adsaudit.stages import judge as judge_mod
from adsaudit.stages.judge import estimate_tokens

ACME = Path(__file__).resolve().parent.parent / "examples" / "acme"
MODEL = PROVIDERS["typesafe"]["model"]


@pytest.fixture(autouse=True)
def _isolated(tmp_path, monkeypatch):
    monkeypatch.delenv("ADSAUDIT_WORKSPACE", raising=False)
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    monkeypatch.setenv("TYPESAFE_API_KEY", "test-fake-key-not-real")
    monkeypatch.setattr(judge_mod, "BACKOFF_SCALE", 0.0)
    monkeypatch.setattr(judge_mod, "RATE_PER_SECOND", 10_000)
    monkeypatch.chdir(tmp_path)  # no .env picked up from the repo

    def refuse(*args, **kwargs):
        raise RuntimeError("test tried to reach the network")

    monkeypatch.setattr(requests.sessions.Session, "request", refuse)


class FakeJev:
    """Deterministic answers built from each request's questions: choice = first criterion key,
    noul = 0.7, score = level 1."""

    def __init__(self):
        self.bodies = []
        self.lock = threading.Lock()

    @staticmethod
    def answer(q):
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
        answers = {qid: self.answer(q) for qid, q in body["questions"].items()}
        r = MagicMock()
        r.status_code = 200
        r.headers = {}
        payload = {
            "model": MODEL,
            "answers": answers,
            "usage": {"input_tokens": estimate_tokens(body["state"], body["questions"])},
        }
        r.json.return_value = payload
        r.text = json.dumps(payload)
        return r


@pytest.fixture
def jev(monkeypatch):
    fake = FakeJev()
    monkeypatch.setattr("adsaudit.judge.client.requests.post", fake)
    return fake


@pytest.fixture
def ws(tmp_path):
    dest = tmp_path / "acme"
    shutil.copytree(ACME, dest)
    return dest


def run(capsys, *argv):
    code = cli.main(list(argv))
    out, err = capsys.readouterr()
    return code, out, err


def _db(ws) -> sqlite3.Connection:
    conn = sqlite3.connect(ws / "audit.db")
    conn.row_factory = sqlite3.Row
    return conn


def _count(ws, sql, *args) -> int:
    with closing(_db(ws)) as conn:
        return conn.execute(sql, args).fetchone()[0]


def _latest_run(ws) -> sqlite3.Row:
    with closing(_db(ws)) as conn:
        return conn.execute("SELECT * FROM runs ORDER BY run_id DESC LIMIT 1").fetchone()


ALL = "normalize,elements,judge"


def test_full_pipeline_on_acme(capsys, ws, jev):
    code, out, err = run(capsys, "-w", str(ws), "run", "--stages", ALL)
    assert code == 0, err
    assert "normalize:" in out and "elements:" in out and "judge (" in out

    raw_files = len(list((ACME / "raw").glob("*.json")))
    ads = _count(ws, "SELECT COUNT(*) FROM ads")
    assert 0 < ads <= raw_files
    variants = _count(ws, "SELECT COUNT(*) FROM current_variants")
    assert variants >= ads
    assert _count(ws, "SELECT COUNT(*) FROM elements") == variants * 8
    judgments = _count(ws, "SELECT COUNT(*) FROM judgments")
    assert judgments > 0
    assert _count(ws, "SELECT COUNT(*) FROM judgments WHERE model = ?", MODEL) == judgments

    # Every element the packs ask about has every one of its questions answered.
    resolved = load_packs(["core"])
    with closing(_db(ws)) as conn:
        rows = conn.execute(
            "SELECT e.* FROM elements e JOIN current_variants v ON v.variant_id = e.variant_id "
            "WHERE e.skipped_reason IS NULL AND e.payload_sha256 IS NOT NULL"
        ).fetchall()
        assert rows
        for row in rows:
            wanted = {qid for req in build_requests(row, resolved) for qid in req.questions}
            got = {
                r[0] for r in conn.execute(
                    "SELECT question_id FROM judgments WHERE unit_id = ? AND element = ? AND state_sha256 = ?",
                    (row["unit_id"], row["element"], row["payload_sha256"]),
                )
            }
            assert wanted <= got, (row["unit_id"], row["element"])

    first = _latest_run(ws)
    assert first["kind"] == "competitor" and first["status"] == "succeeded"
    manifest = json.loads(first["manifest"])
    assert manifest["stages"] == ["normalize", "elements", "judge"]
    assert manifest["pack_version"] == resolved.pack_version
    assert manifest["model"] == MODEL
    assert manifest["providers"]["judge"] == "typesafe"
    paid = _count(ws, "SELECT COUNT(*) FROM costs WHERE run_id = ? AND estimated_usd > 0", first["run_id"])
    assert paid == len(jev.bodies)

    # Rerun: nothing pending, no calls.
    calls = len(jev.bodies)
    code, out, err = run(capsys, "-w", str(ws), "run", "--stages", ALL)
    assert code == 0, err
    assert len(jev.bodies) == calls

    # Fresh database, same cache: every answer comes from the cache at zero cost.
    (ws / "audit.db").unlink()
    for side in ("audit.db-wal", "audit.db-shm"):
        (ws / side).unlink(missing_ok=True)
    code, out, err = run(capsys, "-w", str(ws), "run", "--stages", ALL)
    assert code == 0, err
    assert len(jev.bodies) == calls
    rerun = _latest_run(ws)
    assert _count(ws, "SELECT COUNT(*) FROM judgments") == judgments
    assert _count(ws, "SELECT COUNT(*) FROM judgments WHERE cache_hit = 0") == 0
    assert _count(ws, "SELECT COALESCE(SUM(estimated_usd), 0) FROM costs WHERE run_id = ?", rerun["run_id"]) == 0

    code, out, err = run(capsys, "-w", str(ws), "export", "--csv")
    assert code == 0, err
    folder = Path(out.strip())
    for table in ("ads", "variants", "elements", "judgments", "reviews", "runs", "costs"):
        assert (folder / f"{table}.csv").is_file(), table
    assert len((folder / "judgments.csv").read_text(encoding="utf-8-sig").splitlines()) == judgments + 1


def test_dry_run_makes_no_calls_and_writes_no_judgments(capsys, ws, jev):
    code, out, err = run(capsys, "-w", str(ws), "run", "--stages", ALL, "--dry-run")
    assert code == 0, err
    assert "dry run" in out
    assert jev.bodies == []
    assert _count(ws, "SELECT COUNT(*) FROM judgments") == 0
    assert _count(ws, "SELECT COUNT(*) FROM costs") == 0
    assert _latest_run(ws)["status"] == "succeeded"


def test_limit_judges_only_that_many_units(capsys, ws, jev):
    code, out, err = run(capsys, "-w", str(ws), "run", "--stages", ALL, "--limit", "2")
    assert code == 0, err
    assert _count(ws, "SELECT COUNT(DISTINCT unit_id) FROM judgments") == 2


def test_stages_run_in_order_and_unknown_stage_is_user_error(capsys, ws, jev):
    code, _, err = run(capsys, "-w", str(ws), "run", "--stages", "normalize,bogus")
    assert code == 2 and "bogus" in err
    code, out, err = run(capsys, "-w", str(ws), "run", "--stages", "elements,normalize")
    assert code == 0, err
    assert out.index("normalize:") < out.index("elements:")


def test_missing_raw_folder_fails_the_run(capsys, ws, jev):
    code, _, err = run(capsys, "-w", str(ws), "run", "--stages", "normalize", "--raw", str(ws / "nope"))
    assert code == 2
    assert "No raw ads yet: add JSON files to" in err and "import-csv" in err and "init NAME --demo" in err
    assert _latest_run(ws)["status"] == "failed"


def test_init_without_demo_then_run_explains_how_to_get_ads(capsys, tmp_path, jev):
    assert run(capsys, "init", "plain")[0] == 0
    code, _, err = run(capsys, "-w", "workspaces/plain", "run", "--stages", "normalize")
    assert code == 2
    assert "No raw ads yet" in err and str(tmp_path / "workspaces" / "plain" / "raw") in err


def test_packaged_demo_raw_matches_examples():
    from importlib import resources

    packaged = resources.files("adsaudit.templates").joinpath("demo_raw")
    names = sorted(p.name for p in packaged.iterdir() if p.name.endswith(".json"))
    expected = sorted(p.name for p in (ACME / "raw").glob("*.json"))
    assert names == expected and len(names) == 60
    for name in names:
        assert packaged.joinpath(name).read_bytes() == (ACME / "raw" / name).read_bytes(), name


def _readme_block() -> list[list[str]]:
    """The README quickstart's `uv run adsaudit ...` lines, as argv lists (comments stripped)."""
    readme = (ACME.parent.parent / "README.md").read_text(encoding="utf-8")
    section = readme.split("## Quickstart", 1)[1].split("\n## ", 1)[0]
    block = section.split("```bash", 1)[1].split("```", 1)[0]
    cmds = []
    for line in block.splitlines():
        line = line.split("#", 1)[0].strip()
        if line.startswith("uv run adsaudit "):
            cmds.append(line.removeprefix("uv run adsaudit ").split())
    return cmds


def test_readme_quickstart_runs_end_to_end(capsys, tmp_path, jev):
    cmds = _readme_block()
    assert cmds[0] == ["init", "acme", "--demo"]
    assert any(c[c.index("-w") + 2] == "run" and "--dry-run" in c for c in cmds if "-w" in c)
    for argv in cmds:
        code, out, err = run(capsys, *argv)
        assert code == 0, (argv, err)
    assert jev.bodies == []
    ws = tmp_path / "workspaces" / "acme"
    assert len(list((ws / "raw").glob("*.json"))) == 60
    assert _count(ws, "SELECT COUNT(*) FROM ads") == 60
    assert _count(ws, "SELECT COUNT(*) FROM judgments") == 0


def _set_confirm_threshold(ws, value):
    path = ws / "workspace.yaml"
    text = path.read_text()
    assert "confirm_above_usd: 3.0" in text
    path.write_text(text.replace("confirm_above_usd: 3.0", f"confirm_above_usd: {value}"))


def test_judge_above_confirm_threshold_asks_and_declining_stops(capsys, ws, jev, monkeypatch):
    _set_confirm_threshold(ws, 0.0)
    asked = []
    monkeypatch.setattr("builtins.input", lambda prompt="": asked.append(prompt) or "n")
    code, _, err = run(capsys, "-w", str(ws), "run", "--stages", ALL)
    assert code == 2 and "not confirmed" in err
    assert asked and jev.bodies == []
    assert _latest_run(ws)["status"] == "failed"


def test_judge_above_confirm_threshold_with_yes_runs(capsys, ws, jev, monkeypatch):
    _set_confirm_threshold(ws, 0.0)
    monkeypatch.setattr("builtins.input", lambda prompt="": pytest.fail("asked despite --yes"))
    code, _, err = run(capsys, "-w", str(ws), "run", "--stages", ALL, "--yes")
    assert code == 0, err
    assert jev.bodies


def test_judge_above_confirm_threshold_accepted(capsys, ws, jev, monkeypatch):
    _set_confirm_threshold(ws, 0.0)
    monkeypatch.setattr("builtins.input", lambda prompt="": "y")
    code, _, err = run(capsys, "-w", str(ws), "run", "--stages", ALL)
    assert code == 0, err
    assert jev.bodies


def test_import_csv_then_normalize(capsys, ws, jev):
    csv_path = ws / "ads.csv"
    header = (
        "library_id,advertiser_platform_id,advertiser_name,format,library_url,first_seen,last_seen,"
        "still_active,body,headline,description,cta_text,destination_url,image_url,regions\n"
    )
    row = (
        "900000001,acme-data,Acme Data,image,https://example.com/ad/1,2026-09-01,2026-09-20,true,"
        "Verified contacts without credit limits.,Stop paying per record,,Learn more,"
        "https://example.com/acme,https://example.com/a.png,US\n"
    )
    csv_path.write_text(header + row, encoding="utf-8")
    out_dir = ws / "csv-raw"
    code, out, err = run(capsys, "-w", str(ws), "import-csv", str(csv_path), "--platform", "linkedin", "--out", str(out_dir))
    assert code == 0, err
    assert "1 ad" in out
    assert len(list(out_dir.glob("*.json"))) == 1
    code, _, err = run(capsys, "-w", str(ws), "run", "--stages", "normalize", "--raw", str(out_dir))
    assert code == 0, err
    assert _count(ws, "SELECT COUNT(*) FROM ads WHERE record_id LIKE '%900000001%'") == 1


def test_import_csv_defaults_to_workspace_raw_and_bad_platform_is_user_error(capsys, ws):
    csv_path = ws / "ads.csv"
    csv_path.write_text("library_id\n", encoding="utf-8")
    code, _, err = run(capsys, "-w", str(ws), "import-csv", str(csv_path), "--platform", "myspace")
    assert code == 2 and "platform" in err.lower()


def test_eval_on_hand_inserted_reviews(capsys, ws, jev):
    code, _, err = run(capsys, "-w", str(ws), "run", "--stages", ALL)
    assert code == 0, err
    with closing(_db(ws)) as conn:
        rows = conn.execute(
            "SELECT judgment_id, answer FROM judgments WHERE question_id != 'hook_candidate' ORDER BY judgment_id LIMIT 6"
        ).fetchall()
        for row in rows:
            conn.execute(
                "INSERT INTO reviews (judgment_id, reviewer, decision, at) VALUES (?, 'Pat Example', 'confirm', '2026-10-06T00:00:00+00:00')",
                (row["judgment_id"],),
            )
        conn.commit()
    code, out, err = run(capsys, "-w", str(ws), "eval")
    assert code == 0, err
    assert "agreement" in out
    run_row = _latest_run(ws)
    assert run_row["kind"] == "eval" and run_row["status"] == "succeeded"
    assert (ws / "reports" / f"eval-{run_row['run_id']}.md").is_file()


def test_eval_repeat_needs_yes(capsys, ws, jev):
    code, _, err = run(capsys, "-w", str(ws), "run", "--stages", ALL)
    assert code == 0, err
    calls = len(jev.bodies)
    code, _, err = run(capsys, "-w", str(ws), "eval", "--repeat", "1")
    assert code == 2 and "--yes" in err
    assert len(jev.bodies) == calls


def test_eval_repeat_with_yes_calls_jev(capsys, ws, jev):
    code, _, err = run(capsys, "-w", str(ws), "run", "--stages", ALL)
    assert code == 0, err
    calls = len(jev.bodies)
    code, out, err = run(capsys, "-w", str(ws), "eval", "--repeat", "1", "--yes")
    assert code == 0, err
    assert "Repeatability" in out
    assert len(jev.bodies) > calls


def test_review_no_browser_starts_and_stops(capsys, ws, jev, monkeypatch):
    seen = {}

    def fake_serve(ws_root, workspace, *, reviewer, open_browser, questions, out, **_):
        seen.update(reviewer=reviewer, open_browser=open_browser, questions=questions)
        out("Review page: http://127.0.0.1:1/#t")

    monkeypatch.setattr(cli, "serve", fake_serve)
    code, out, err = run(capsys, "-w", str(ws), "review", "--reviewer", "Pat Example", "--no-browser")
    assert code == 0, err
    assert seen["reviewer"] == "Pat Example" and seen["open_browser"] is False
    assert "hook_type" in seen["questions"] and "instructions" in seen["questions"]["hook_type"]
    assert "Review page" in out
