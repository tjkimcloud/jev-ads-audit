import shutil
import sqlite3
from contextlib import closing
from importlib import resources
from pathlib import Path

import pytest

from adsaudit import cli
from adsaudit.db.connection import MigrationError, _migration_files

ACME = Path(__file__).resolve().parent.parent / "examples" / "acme"


@pytest.fixture(autouse=True)
def _isolated(tmp_path, monkeypatch):
    # No ADSAUDIT_WORKSPACE from the developer's shell, and no .env picked up from the repo.
    monkeypatch.delenv("ADSAUDIT_WORKSPACE", raising=False)
    monkeypatch.chdir(tmp_path)


@pytest.fixture
def ws(tmp_path):
    dest = tmp_path / "acme"
    shutil.copytree(ACME, dest)
    return dest


def run(capsys, *argv):
    code = cli.main(list(argv))
    out, err = capsys.readouterr()
    return code, out, err


def _edit(ws, old, new):
    path = ws / "workspace.yaml"
    text = path.read_text()
    assert old in text
    path.write_text(text.replace(old, new))


def test_status_on_acme_copy(capsys, ws):
    code, out, err = run(capsys, "-w", str(ws), "status")
    assert code == 0, err
    assert "acme-demo" in out
    assert "Globex Leads" in out
    assert "1/2 verified" in out
    assert _migration_files()[-1][0] in out
    assert "No runs yet." in out
    assert (ws / "audit.db").is_file()


def test_status_reports_reconciliation_honestly(capsys, ws):
    from adsaudit.db.connection import database
    from adsaudit.ops.costs import record_cost
    from adsaudit.ops.failures import record_failure
    from adsaudit.ops.manifest import start_run

    with database(ws / "audit.db") as conn:
        run_id = start_run(conn, "acme-demo", "competitor", {})
        record_cost(conn, run_id, "jev", "judge", 1000, "input_token", 0.002)
        record_cost(conn, run_id, "jev", "judge", 500, "input_token", 0.001, actual_usd=0.0011)
        record_cost(conn, run_id, "apify", "collect", 20, "ad", 0.10)
        record_failure(conn, run_id, "media", "HTTP 403", "marked_missing")
    code, out, err = run(capsys, "-w", str(ws), "status")
    assert code == 0, err
    assert run_id in out
    assert "marked_missing" in out
    assert "jev: estimated $0.0030; reconciled 1/2 rows: actual $0.0011 vs estimated $0.0010" in out
    assert "apify: estimated $0.1000; not reconciled" in out


def test_workspace_from_env(capsys, ws, monkeypatch):
    monkeypatch.setenv("ADSAUDIT_WORKSPACE", str(ws))
    code, out, _ = run(capsys, "status")
    assert code == 0
    assert "acme-demo" in out


def test_estimate_on_acme_copy(capsys, ws):
    code, out, err = run(capsys, "-w", str(ws), "estimate")
    assert code == 0, err
    assert "estimate" in out.lower()
    assert "Total (raw)" in out
    assert "Gated total" in out
    assert "Full estimate" in out
    assert "volume ratios are pre-pilot estimates" in out
    # meta sampling is "all": the assumption is surfaced
    assert "active ads/brand assumed" in out
    assert not (ws / "audit.db").exists()


def test_estimate_lists_brands_without_ids_and_unknown_provider_is_user_error(capsys, ws):
    code, out, err = run(capsys, "-w", str(ws), "estimate")
    assert code == 0, err
    assert "No meta ID (not counted): Initech Intel" in out
    assert "No google ID (not counted): Globex Leads" in out
    assert "No chatgpt ID" not in out  # every Acme brand has a chatgpt display-name ID
    _edit(ws, "google: serpapi", "google: scrapezilla")
    code, _, err = run(capsys, "-w", str(ws), "estimate")
    assert code == 2
    assert "providers.google" in err and "scrapezilla" in err


def test_estimate_pilot(capsys, ws):
    code, out, err = run(capsys, "-w", str(ws), "estimate", "--pilot")
    assert code == 0, err
    assert "Pilot estimate" in out


def test_estimate_warns_uncapped_and_unknown_budget_keys(capsys, ws):
    _edit(ws, "jev: 1.0}", "jevv: 1.0}")
    code, out, err = run(capsys, "-w", str(ws), "estimate")
    assert code == 0, err
    assert "no per-run cap: jev" in out
    assert "budget key matches no provider: jevv (typo?)" in out


def test_estimate_over_budget(capsys, ws):
    _edit(ws, "apify: 5.0", "apify: 0.01")
    code, out, err = run(capsys, "-w", str(ws), "estimate")
    assert code == 0, err
    assert "Over budget: apify $" in out
    assert "> cap $0.01" in out
    assert "a run would stop here" in out


def test_estimate_all_sampling_outside_meta_is_user_error(capsys, ws):
    _edit(
        ws,
        "linkedin: {pilot_per_brand: 15, full_per_brand: 100, lookback_months: 12}",
        "linkedin: {pilot_per_brand: all, full_per_brand: 100, lookback_months: 12}",
    )
    code, _, err = run(capsys, "-w", str(ws), "estimate")
    assert code == 2
    assert err.startswith("error: ")
    assert "linkedin" in err


def test_no_workspace_is_user_error(capsys):
    code, _, err = run(capsys, "status")
    assert code == 2
    assert "No workspace given" in err
    assert "Traceback" not in err


def test_config_typo_is_user_error(capsys, ws):
    with (ws / "workspace.yaml").open("a") as f:
        f.write("chanels: [meta]\n")
    code, _, err = run(capsys, "-w", str(ws), "status")
    assert code == 2
    assert "chanels" in err


def test_foreign_database_is_user_error(capsys, ws):
    with closing(sqlite3.connect(ws / "audit.db")) as conn:
        conn.execute("CREATE TABLE notes (body TEXT)")
        conn.commit()
    before = (ws / "audit.db").read_bytes()
    code, _, err = run(capsys, "-w", str(ws), "status")
    assert code == 2
    assert "not an adsaudit database" in err
    assert (ws / "audit.db").read_bytes() == before


def test_migration_error_exits_1_without_traceback(capsys, ws, monkeypatch):
    def boom(_path):
        raise MigrationError("0002_x", "disk I/O error")

    monkeypatch.setattr(cli, "database", boom)
    code, _, err = run(capsys, "-w", str(ws), "status")
    assert code == 1
    assert err.strip() == "error: migration 0002_x failed: disk I/O error"


def test_init_creates_workspace_then_refuses(capsys, tmp_path):
    code, out, err = run(capsys, "init", "client-x")
    assert code == 0, err
    created = tmp_path / "workspaces" / "client-x" / "workspace.yaml"
    text = created.read_text()
    assert 'name: "client-x"' in text
    assert "acme-demo" not in text
    assert text.startswith("# Fictional example workspace.")  # template comments preserved
    assert "client-x" in out
    code, _, err = run(capsys, "init", "client-x")
    assert code == 2
    assert "already exists" in err


def test_init_name_shows_in_status(capsys, tmp_path):
    code, _, err = run(capsys, "init", "bar")
    assert code == 0, err
    code, out, err = run(capsys, "-w", str(tmp_path / "workspaces" / "bar"), "status")
    assert code == 0, err
    assert "Workspace: bar" in out


def test_init_quotes_yaml_lookalike_names(capsys, tmp_path):
    for name in ("123", "true", "null"):
        code, _, err = run(capsys, "init", name)
        assert code == 0, err


def test_packaged_template_matches_acme_example():
    packaged = resources.files("adsaudit.templates").joinpath("workspace.yaml").read_bytes()
    assert packaged == (ACME / "workspace.yaml").read_bytes()


def test_init_with_template(capsys, tmp_path):
    template = tmp_path / "tpl.yaml"
    template.write_text((ACME / "workspace.yaml").read_text().replace("Globex Leads", "Hooli Data"))
    code, _, err = run(capsys, "init", "client-y", "--template", str(template))
    assert code == 0, err
    text = (tmp_path / "workspaces" / "client-y" / "workspace.yaml").read_text()
    assert "Hooli Data" in text
    assert 'name: "client-y"' in text


def test_init_invalid_template_removes_folder(capsys, tmp_path):
    template = tmp_path / "tpl.yaml"
    template.write_text("name: from-template\n")
    code, _, err = run(capsys, "init", "client-y", "--template", str(template))
    assert code == 2
    assert err.startswith("error: ")
    assert not (tmp_path / "workspaces" / "client-y").exists()


def test_init_missing_template(capsys, tmp_path):
    code, _, err = run(capsys, "init", "client-z", "--template", str(tmp_path / "nope.yaml"))
    assert code == 2
    assert not (tmp_path / "workspaces" / "client-z").exists()


@pytest.mark.parametrize(
    "name", ["../escape", "a/b", ".hidden", "", "CON", "nul", "Aux", "prn", "com1", "LPT9"]
)
def test_init_rejects_unsafe_names(capsys, tmp_path, name):
    code, _, err = run(capsys, "init", name)
    assert code == 2
    assert not (tmp_path / "escape").exists()
    assert not (tmp_path / "workspaces").exists()


def test_init_in_unwritable_cwd(capsys, tmp_path, monkeypatch):
    locked = tmp_path / "locked"
    locked.mkdir()
    locked.chmod(0o500)
    monkeypatch.chdir(locked)
    try:
        code, _, err = run(capsys, "init", "client-x")
    finally:
        locked.chmod(0o700)
    assert code == 2
    assert err.startswith("error: Permission denied: ")
    assert "Traceback" not in err


def test_control_characters_are_escaped(capsys, ws):
    _edit(ws, "- name: Globex Leads", '- name: "Globex \\e[31mLeads\\a"')
    for argv in (("status",), ("estimate",)):
        code, out, err = run(capsys, "-w", str(ws), *argv)
        assert code == 0, err
    code, out, err = run(capsys, "-w", str(ws), "status")
    assert "\x1b" not in out and "\x07" not in out
    assert "Globex \\x1b[31mLeads\\x07" in out


def test_safe_escapes_c0_c1_and_del():
    assert cli._safe("a\x1bb\x07c\x7fd\x9be\u00e9") == "a\\x1bb\\x07c\\x7fd\\x9be\u00e9"
    assert cli._safe("line\nbreak") == "line\\x0abreak"


def test_safe_escapes_format_characters_and_line_separators():
    # Bidi overrides and isolates, zero-width characters, BOM, soft hyphen, a tag character (Cf).
    text = "a‮b⁦c​d‍e﻿f­g\U000e0041h"
    assert cli._safe(text) == "a\\u202eb\\u2066c\\u200bd\\u200de\\ufefff\\xadg\\U000e0041h"
    # U+2028/U+2029 (line/paragraph separator) are Zl/Zp, not Cf, but still break lines.
    assert cli._safe("x y z") == "x\\u2028y\\u2029z"


def test_safe_keeps_ordinary_unicode():
    text = "Acme Data éè 中文 العربية \U0001f680 tab-free"
    assert cli._safe(text) == text


def test_console_width_is_120_when_not_a_tty():
    assert cli._console().width == 120


def test_console_uses_terminal_width_on_a_tty(monkeypatch):
    monkeypatch.setattr(cli.sys.stdout, "isatty", lambda: True, raising=False)
    monkeypatch.setenv("COLUMNS", "200")
    assert cli._console().width == 200


def test_no_command_is_usage_error(capsys):
    with pytest.raises(SystemExit) as exc:
        cli.main([])
    assert exc.value.code == 2


# -- review flags ----------------------------------------------------------------------------------


@pytest.fixture
def fake_serve(monkeypatch):
    seen = {}

    def serve(ws_root, workspace, **kw):
        seen.update(kw)

    monkeypatch.setattr(cli, "serve", serve)
    return seen


def test_review_defaults_to_ad_view_with_no_filters(capsys, ws, fake_serve):
    code, _, err = run(capsys, "-w", str(ws), "review", "--no-browser")
    assert code == 0, err
    assert fake_serve["mode"] == "ads"
    assert fake_serve["only_questions"] is None and fake_serve["max_ads"] is None


def test_review_mode_cards(capsys, ws, fake_serve):
    assert run(capsys, "-w", str(ws), "review", "--no-browser", "--mode", "cards")[0] == 0
    assert fake_serve["mode"] == "cards"


def test_review_focus_applies_exactly_the_focus_list(capsys, ws, fake_serve):
    from adsaudit.review.queue import FOCUS_QUESTIONS

    assert run(capsys, "-w", str(ws), "review", "--no-browser", "--focus")[0] == 0
    assert fake_serve["only_questions"] == list(FOCUS_QUESTIONS)


def test_review_questions_list_and_ads_cap(capsys, ws, fake_serve):
    code, _, err = run(capsys, "-w", str(ws), "review", "--no-browser", "--questions", " hook_type, tone ,pains_present", "--ads", "15")
    assert code == 0, err
    assert fake_serve["only_questions"] == ["hook_type", "tone", "pains_present"]
    assert fake_serve["max_ads"] == 15


def test_review_rejects_unknown_questions(capsys, ws, fake_serve):
    code, _, err = run(capsys, "-w", str(ws), "review", "--no-browser", "--questions", "hook_type,nope")
    assert code == 2
    assert "nope" in err
    assert fake_serve == {}


@pytest.mark.parametrize(
    "argv",
    [("--focus", "--questions", "tone"), ("--ads", "0"), ("--ads", "x"), ("--mode", "slides"), ("--questions", " , ")],
)
def test_review_rejects_bad_flags(capsys, ws, fake_serve, argv):
    with pytest.raises(SystemExit) as e:
        cli.main(["-w", str(ws), "review", "--no-browser", *argv])
    assert e.value.code == 2
    assert fake_serve == {}


def test_review_focus_error_names_focus_when_the_packs_lack_a_focus_question(capsys, ws, fake_serve, monkeypatch):
    monkeypatch.setattr(cli, "FOCUS_QUESTIONS", ("hook_type", "not_in_pack"))
    code, _, err = run(capsys, "-w", str(ws), "review", "--no-browser", "--focus")
    assert code == 2
    assert "--focus" in err and "not_in_pack" in err and "--questions" not in err
    assert fake_serve == {}
