from pathlib import Path

import pytest

from adsaudit.config.loader import SECRET_PATTERN, WorkspaceConfigError, load_workspace
from adsaudit.config.schema import Channel

ACME = Path(__file__).resolve().parents[1] / "examples" / "acme"


def _write(tmp_path, text):
    (tmp_path / "workspace.yaml").write_text(text, encoding="utf-8")
    return tmp_path


MINIMAL = """
name: t
subject: {name: Sub}
brands:
  - {name: Sub, role: subject}
  - {name: Comp, role: competitor}
channels: [linkedin]
"""


def test_acme_loads():
    ws = load_workspace(ACME)
    assert ws.name == "acme-demo"
    assert [b.name for b in ws.brands] == ["Acme Data", "Globex Leads", "Initech Intel"]
    assert ws.sampling_for(Channel.META).full_per_brand == "all"


def test_defaults_fill_missing_sections(tmp_path):
    ws = load_workspace(_write(tmp_path, MINIMAL))
    assert ws.regions == ["US"]
    assert ws.sampling_for(Channel.LINKEDIN).full_per_brand == 100
    assert ws.alerts_enabled is False


def test_unknown_field_gives_readable_error(tmp_path):
    with pytest.raises(WorkspaceConfigError) as exc:
        load_workspace(_write(tmp_path, MINIMAL + "chanels: [meta]\n"))
    assert "chanels" in str(exc.value)


def test_exactly_one_subject_required(tmp_path):
    text = MINIMAL.replace("{name: Comp, role: competitor}", "{name: Comp, role: subject}")
    with pytest.raises(WorkspaceConfigError) as exc:
        load_workspace(_write(tmp_path, text))
    assert "exactly one brand" in str(exc.value)


def test_subject_name_must_match_subject_brand(tmp_path):
    text = MINIMAL.replace("subject: {name: Sub}", "subject: {name: Other}")
    with pytest.raises(WorkspaceConfigError):
        load_workspace(_write(tmp_path, text))


def test_secret_in_config_is_rejected_without_echoing_it(tmp_path):
    secret = "sk-" + "a" * 24  # built at runtime and low-entropy, so gitleaks doesn't flag the test itself
    with pytest.raises(WorkspaceConfigError) as exc:
        load_workspace(_write(tmp_path, MINIMAL + f"digest_owner: {secret}\n"))
    assert "Secrets belong in .env" in str(exc.value)
    assert secret not in str(exc.value)


def test_missing_file(tmp_path):
    with pytest.raises(WorkspaceConfigError):
        load_workspace(tmp_path)


def test_yaml_syntax_error_does_not_echo_values(tmp_path):
    token = "Zq9" + "x" * 25  # not a recognised secret shape
    with pytest.raises(WorkspaceConfigError) as exc:
        load_workspace(_write(tmp_path, f"digest_owner: {token}: [\n"))
    assert token not in str(exc.value)
    assert "line" in str(exc.value)


def test_yaml_tag_problem_is_redacted(tmp_path):
    token = "Zq9" + "x" * 25
    with pytest.raises(WorkspaceConfigError) as exc:
        load_workspace(_write(tmp_path, f"name: !{token} x\n"))
    assert token not in str(exc.value)
    assert "invalid YAML" in str(exc.value)
    assert "at invalid YAML" not in str(exc.value)


def test_secret_error_reports_line_number_only(tmp_path):
    secret = "sk-" + "a" * 24
    with pytest.raises(WorkspaceConfigError) as exc:
        load_workspace(_write(tmp_path, f"name: t\n\n# {secret}\n"))
    assert "line 3" in str(exc.value)
    assert secret not in str(exc.value)


def test_long_key_masked_in_validation_error(tmp_path):
    key = "Zq9" + "x" * 30
    with pytest.raises(WorkspaceConfigError) as exc:
        load_workspace(_write(tmp_path, MINIMAL + f"{key}: 1\n"))
    assert key not in str(exc.value)
    assert "<long key>" in str(exc.value)


def test_empty_brand_and_subject_names_rejected(tmp_path):
    with pytest.raises(WorkspaceConfigError):
        load_workspace(_write(tmp_path, MINIMAL.replace("subject: {name: Sub}", 'subject: {name: ""}')))
    with pytest.raises(WorkspaceConfigError):
        load_workspace(_write(tmp_path, MINIMAL.replace("{name: Comp,", '{name: "",')))


def test_workspace_yaml_directory_rejected(tmp_path):
    (tmp_path / "workspace.yaml").mkdir()
    with pytest.raises(WorkspaceConfigError):
        load_workspace(tmp_path)


def test_secret_in_comment_is_rejected(tmp_path):
    secret = "sk-" + "a" * 24
    with pytest.raises(WorkspaceConfigError) as exc:
        load_workspace(_write(tmp_path, MINIMAL + f"# key {secret}\n"))
    assert "Secrets belong in .env" in str(exc.value)


def test_invalid_yaml_reports_line(tmp_path):
    with pytest.raises(WorkspaceConfigError) as exc:
        load_workspace(_write(tmp_path, "name: [unclosed\nother: 1\n"))
    assert "line" in str(exc.value)


SECRET_SAMPLES = [
    "sk-" + "a" * 20,
    "sk-ant-" + "a" * 20,
    "sk_live_" + "a" * 16,
    "rk_live_" + "a" * 16,
    "apify_api_" + "a" * 12,
    "fc-" + "a" * 16,
    "AKIA" + "A" * 16,
    "AIza" + "a" * 35,
    "ghp_" + "a" * 30,
    "github_pat_" + "a" * 30,
    "xoxb-" + "a" * 12,
    "Bearer " + "a" * 24,
    "a1" * 32,
]


@pytest.mark.parametrize("sample", SECRET_SAMPLES)
def test_secret_patterns_detected(sample):
    assert SECRET_PATTERN.search(f"value: {sample}")


@pytest.mark.parametrize(
    "text",
    ["risk-assessment-framework-v2", "task-force-alpha-bravo-charlie", "desk-research-notes-2026"],
)
def test_secret_pattern_ignores_ordinary_slugs(text):
    assert not SECRET_PATTERN.search(text)


def test_non_utf8_file_rejected(tmp_path):
    (tmp_path / "workspace.yaml").write_bytes(b"name: \xff\xfe\n")
    with pytest.raises(WorkspaceConfigError) as exc:
        load_workspace(tmp_path)
    assert "UTF-8" in str(exc.value)


def test_yaml_root_list_rejected(tmp_path):
    with pytest.raises(WorkspaceConfigError):
        load_workspace(_write(tmp_path, "- a\n- b\n"))


def test_empty_file_mentions_required_fields(tmp_path):
    with pytest.raises(WorkspaceConfigError) as exc:
        load_workspace(_write(tmp_path, ""))
    assert "name" in str(exc.value) and "brands" in str(exc.value)


@pytest.mark.parametrize(
    "extra",
    [
        "sampling: {linkedin: {full_per_brand: true}}\n",
        "sampling: {linkedin: {full_per_brand: -5}}\n",
        "sampling: {linkedin: {pilot_per_brand: 0}}\n",
        "sampling: {linkedin: {lookback_months: 0}}\n",
        "retention_days: 0\n",
        "retention_days: true\n",
        "review_capacity_minutes: -1\n",
        "budgets: {confirm_above_usd: .nan}\n",
        "budgets: {confirm_above_usd: -1}\n",
        "budgets: {confirm_above_usd: true}\n",
        "budgets: {per_run_usd: {apify: -2.0}}\n",
        "budgets: {per_run_usd: {apify: .inf}}\n",
    ],
)
def test_bad_numbers_rejected(tmp_path, extra):
    with pytest.raises(WorkspaceConfigError):
        load_workspace(_write(tmp_path, MINIMAL + extra))


def test_all_and_ints_accepted(tmp_path):
    ws = load_workspace(
        _write(tmp_path, MINIMAL + "sampling: {linkedin: {pilot_per_brand: all, full_per_brand: 15}}\n")
    )
    s = ws.sampling_for(Channel.LINKEDIN)
    assert (s.pilot_per_brand, s.full_per_brand) == ("all", 15)


def _with_id(raw_id):
    return MINIMAL.replace(
        "{name: Comp, role: competitor}",
        "{name: Comp, role: competitor, ids: {linkedin: [{id: %s, kind: page}]}}" % raw_id,
    )


@pytest.mark.parametrize("raw_id", ["1234567890123456", "0123", "0x1F", "1:30", "1_000", "true", "1.5"])
def test_unquoted_platform_id_rejected(tmp_path, raw_id):
    with pytest.raises(WorkspaceConfigError) as exc:
        load_workspace(_write(tmp_path, _with_id(raw_id)))
    assert "quoted" in str(exc.value)


def test_quoted_platform_id_loads(tmp_path):
    ws = load_workspace(_write(tmp_path, _with_id('"0123"')))
    assert ws.brands[1].ids[Channel.LINKEDIN][0].id == "0123"


def test_empty_name_rejected(tmp_path):
    with pytest.raises(WorkspaceConfigError):
        load_workspace(_write(tmp_path, MINIMAL.replace("name: t", 'name: ""')))


def test_channels_must_be_non_empty_and_unique(tmp_path):
    with pytest.raises(WorkspaceConfigError):
        load_workspace(_write(tmp_path, MINIMAL.replace("[linkedin]", "[]")))
    with pytest.raises(WorkspaceConfigError) as exc:
        load_workspace(_write(tmp_path, MINIMAL.replace("[linkedin]", "[linkedin, linkedin]")))
    assert "duplicate" in str(exc.value)


def test_sampling_key_must_be_enabled_channel(tmp_path):
    with pytest.raises(WorkspaceConfigError) as exc:
        load_workspace(_write(tmp_path, MINIMAL + "sampling: {meta: {full_per_brand: 5}}\n"))
    assert "meta" in str(exc.value)


def test_duplicate_brand_names_rejected(tmp_path):
    text = MINIMAL.replace("{name: Comp, role: competitor}", "{name: Comp, role: competitor}\n  - {name: Comp, role: competitor}")
    with pytest.raises(WorkspaceConfigError) as exc:
        load_workspace(_write(tmp_path, text))
    assert "duplicate brand names" in str(exc.value)


@pytest.mark.parametrize("given, expected", [(["us", " GB "], ["US", "GB"]), (["eu", "De"], ["EU", "DE"])])
def test_regions_are_normalized(tmp_path, given, expected):
    ws = load_workspace(_write(tmp_path, MINIMAL + f"regions: {given}\n"))
    assert ws.regions == expected


@pytest.mark.parametrize("bad", ["USA", "U", "Europe", "1A", "U.S."])
def test_regions_must_be_two_letter_codes_or_eu(tmp_path, bad):
    with pytest.raises(WorkspaceConfigError, match="regions"):
        load_workspace(_write(tmp_path, MINIMAL + f"regions: [US, '{bad}']\n"))
