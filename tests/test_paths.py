import pytest

from adsaudit.errors import UserError
from adsaudit.paths import resolve_workspace


def test_resolves_from_argument(tmp_path):
    (tmp_path / "workspace.yaml").write_text("name: x\n")
    paths = resolve_workspace(str(tmp_path))
    assert paths.db == tmp_path.resolve() / "audit.db"
    assert paths.cache == tmp_path.resolve() / "cache"


def test_resolves_from_env(tmp_path, monkeypatch):
    (tmp_path / "workspace.yaml").write_text("name: x\n")
    monkeypatch.setenv("ADSAUDIT_WORKSPACE", str(tmp_path))
    assert resolve_workspace(None).root == tmp_path.resolve()


def test_missing_workspace_is_user_error(monkeypatch):
    monkeypatch.delenv("ADSAUDIT_WORKSPACE", raising=False)
    with pytest.raises(UserError):
        resolve_workspace(None)


def test_folder_without_config_is_user_error(tmp_path):
    with pytest.raises(UserError):
        resolve_workspace(str(tmp_path))


def test_workspace_yaml_directory_is_user_error(tmp_path):
    (tmp_path / "workspace.yaml").mkdir()
    with pytest.raises(UserError):
        resolve_workspace(str(tmp_path))
