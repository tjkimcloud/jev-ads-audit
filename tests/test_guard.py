import os
import subprocess
import sys
from pathlib import Path

from adsaudit.ops.guard import (
    MAX_FILE_BYTES,
    check_content,
    check_files,
    check_path,
    load_blocklist,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
GUARD = REPO_ROOT / "scripts" / "private_guard.py"


def test_private_paths_are_blocked():
    assert check_path("workspaces/client/workspace.yaml")
    assert check_path("private/linkedin_scraper.py")
    assert check_path(".env")
    assert check_path("data/audit.db")


def test_normal_source_paths_pass():
    assert check_path("adsaudit/cli.py") == []
    assert check_path(".env.example") == []
    assert check_path("examples/acme/workspace.yaml") == []


def test_blocklisted_term_is_caught_case_insensitively_without_echoing_it():
    violations = check_content("notes.md", b"Client ZZSecretBrand spent a lot", ["zzsecretbrand"])
    assert len(violations) == 1
    assert "zzsecretbrand" not in violations[0].reason.lower()
    assert "#1" in violations[0].reason


def test_large_files_are_blocked():
    assert check_content("big.bin", b"x" * (MAX_FILE_BYTES + 1), [])


def test_check_files_combines_path_and_content_rules():
    files = {"workspaces/a.yaml": b"ok", "README.md": b"zzsecretbrand"}
    paths = sorted(v.path for v in check_files(files, ["zzsecretbrand"]))
    assert paths == ["README.md", "workspaces/a.yaml"]


def test_load_blocklist_skips_comments_and_blanks(tmp_path):
    f = tmp_path / "blocklist.txt"
    f.write_text("# private terms\n\nzzsecretbrand\n  other  \n")
    assert load_blocklist(f) == ["zzsecretbrand", "other"]


def test_load_blocklist_missing_file_returns_empty(tmp_path):
    assert load_blocklist(tmp_path / "nope.txt") == []


def _run_guard_in_repo(tmp_path, filename, content, blocklist_terms):
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    target = repo / filename
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content)
    subprocess.run(["git", "add", filename], cwd=repo, check=True)
    blocklist = tmp_path / "blocklist.txt"
    blocklist.write_text("\n".join(blocklist_terms) + "\n")
    env = {**os.environ, "ADSAUDIT_BLOCKLIST": str(blocklist)}
    return subprocess.run(
        [sys.executable, str(GUARD), "--staged"],
        cwd=repo, env=env, capture_output=True, text=True,
    )


def test_seeded_leak_is_blocked_end_to_end(tmp_path):
    result = _run_guard_in_repo(tmp_path, "notes.md", "Our client zzsecretbrand.\n", ["zzsecretbrand"])
    output = result.stdout + result.stderr
    assert result.returncode == 1
    assert "notes.md" in output
    assert "zzsecretbrand" not in output


def test_staged_workspace_file_is_blocked_end_to_end(tmp_path):
    result = _run_guard_in_repo(tmp_path, "workspaces/x/workspace.yaml", "name: x\n", ["zzsecretbrand"])
    assert result.returncode == 1
    assert "private directory" in result.stdout


def test_clean_commit_passes_end_to_end(tmp_path):
    result = _run_guard_in_repo(tmp_path, "notes.md", "Nothing private here.\n", ["zzsecretbrand"])
    assert result.returncode == 0, result.stdout + result.stderr


def test_required_blocklist_missing_fails(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    env = {**os.environ, "ADSAUDIT_BLOCKLIST": str(tmp_path / "missing.txt"), "ADSAUDIT_REQUIRE_BLOCKLIST": "1"}
    result = subprocess.run([sys.executable, str(GUARD), "--all"], cwd=repo, env=env, capture_output=True, text=True)
    assert result.returncode == 1
