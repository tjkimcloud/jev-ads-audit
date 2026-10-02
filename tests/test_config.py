from pathlib import Path

import pytest

from adsaudit.config.loader import WorkspaceConfigError, load_workspace
from adsaudit.config.schema import Channel

ACME = Path(__file__).resolve().parents[1] / "examples" / "acme"


def _write(tmp_path, text):
    (tmp_path / "workspace.yaml").write_text(text)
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
