import os
import subprocess
import sys
from pathlib import Path

import pytest

from adsaudit.ops.guard import (
    MAX_FILE_BYTES,
    BlocklistError,
    check_content,
    check_files,
    check_message,
    check_path,
    check_ref,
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


TERM = "zzsecretbrand"
GIT = ["git", "-c", "user.name=Test", "-c", "user.email=test@example.com",
       "-c", "commit.gpgsign=false", "-c", "core.hooksPath=/dev/null"]


def _git(repo, *args):
    return subprocess.run([*GIT, *args], cwd=repo, check=True, capture_output=True)


def _init_repo(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    return repo


def _write(repo, filename, content):
    target = repo / filename
    target.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(content, bytes):
        target.write_bytes(content)
    else:
        target.write_text(content)


def _stage(repo, filename, content):
    _write(repo, filename, content)
    _git(repo, "add", "--", filename)


def _commit(repo, message="test commit"):
    _git(repo, "commit", "-q", "-m", message)


def _guard(tmp_path, repo, *args, blocklist_terms=(TERM,), env_extra=None):
    blocklist = tmp_path / "blocklist.txt"
    blocklist.write_text("\n".join(blocklist_terms) + "\n")
    env = {**os.environ, "ADSAUDIT_BLOCKLIST": str(blocklist), **(env_extra or {})}
    return subprocess.run(
        [sys.executable, str(GUARD), *args],
        cwd=repo, env=env, capture_output=True, text=True,
    )


def _run_guard_in_repo(tmp_path, filename, content, blocklist_terms):
    repo = _init_repo(tmp_path)
    _stage(repo, filename, content)
    return _guard(tmp_path, repo, "--staged", blocklist_terms=blocklist_terms)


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


# --- Regression tests for the hardened guard -------------------------------


def _out(result):
    return result.stdout + result.stderr


# Path rules

def test_private_dir_anywhere_in_path_is_blocked():
    assert check_path("sub/workspaces/b.yaml")
    assert check_path("Workspaces/x.yaml")
    assert check_path("cache/x.json")
    assert check_path("assets/media/clip.json")
    assert check_path("PRIVATE/notes.md")


def test_data_suffixes_are_case_insensitive():
    assert check_path("AUDIT.DB")
    assert check_path("data/x.SQLite3")


def test_env_variants_are_blocked_but_example_is_allowed():
    assert check_path(".env.local")
    assert check_path("config/.env.production")
    assert check_path(".env.example") == []


def test_archives_and_office_files_are_blocked():
    assert check_path("report.zip")
    assert check_path("export.XLSX")
    assert check_path("deck.pdf")


def test_nested_and_case_variant_paths_blocked_end_to_end(tmp_path):
    for name in ["sub/workspaces/b.yaml", "Workspaces/x.yaml", "AUDIT.DB", ".env.local", "cache/x.json"]:
        case_dir = tmp_path / name.replace("/", "_")
        case_dir.mkdir()
        result = _run_guard_in_repo(case_dir, name, "ok\n", [TERM])
        assert result.returncode == 1, (name, _out(result))


def test_env_example_allowed_end_to_end(tmp_path):
    result = _run_guard_in_repo(tmp_path, ".env.example", "API_KEY=\n", [TERM])
    assert result.returncode == 0, _out(result)


def test_opaque_files_blocked_regardless_of_content_end_to_end(tmp_path):
    for name in ["report.zip", "export.XLSX"]:
        case_dir = tmp_path / name
        case_dir.mkdir()
        result = _run_guard_in_repo(case_dir, name, "harmless text\n", [TERM])
        assert result.returncode == 1, (name, _out(result))
        assert "archive or office file" in result.stdout


# Non-ASCII paths

def test_non_ascii_private_path_blocked_by_staged(tmp_path):
    result = _run_guard_in_repo(tmp_path, "workspaces/cl\u00efent/a.yaml", "name: x\n", [TERM])
    assert result.returncode == 1, _out(result)
    assert "private directory" in result.stdout


def test_non_ascii_private_path_blocked_by_all(tmp_path):
    repo = _init_repo(tmp_path)
    _stage(repo, "workspaces/cl\u00efent/a.yaml", "name: x\n")
    _commit(repo)
    result = _guard(tmp_path, repo, "--all")
    assert result.returncode == 1, _out(result)
    assert "private directory" in result.stdout


def test_non_ascii_clean_path_with_term_content_blocked_by_all(tmp_path):
    repo = _init_repo(tmp_path)
    _stage(repo, "docs/r\u00e9sum\u00e9.md", "about zzsecretbrand\n")
    _commit(repo)
    result = _guard(tmp_path, repo, "--all")
    assert result.returncode == 1, _out(result)


# --all reads the index, not the working tree

def test_all_reads_index_not_working_tree(tmp_path):
    repo = _init_repo(tmp_path)
    _stage(repo, "notes.md", "client zzsecretbrand\n")
    _commit(repo)
    _write(repo, "notes.md", "clean now\n")  # working tree differs from index
    result = _guard(tmp_path, repo, "--all")
    assert result.returncode == 1, _out(result)


def test_all_passes_on_clean_repo(tmp_path):
    repo = _init_repo(tmp_path)
    _stage(repo, "README.md", "Nothing private here.\n")
    _stage(repo, "docs/guide.md", "More public docs.\n")
    _commit(repo)
    result = _guard(tmp_path, repo, "--all")
    assert result.returncode == 0, _out(result)


def test_unreadable_index_entry_is_a_violation(tmp_path):
    repo = _init_repo(tmp_path)
    _git(repo, "update-index", "--add", "--cacheinfo",
         "160000,1111111111111111111111111111111111111111,vendor/sub")
    result = _guard(tmp_path, repo, "--all")
    assert result.returncode == 1, _out(result)
    assert "unreadable entry" in result.stdout


# Type changes

@pytest.mark.skipif(not hasattr(os, "symlink") or sys.platform == "win32", reason="needs symlinks")
def test_type_change_symlink_to_file_is_checked(tmp_path):
    repo = _init_repo(tmp_path)
    os.symlink("README.md", repo / "link")
    _stage(repo, "README.md", "public\n")
    _git(repo, "add", "link")
    _commit(repo)
    (repo / "link").unlink()
    _stage(repo, "link", "client zzsecretbrand\n")
    status = _git(repo, "diff", "--cached", "--name-status").stdout.decode()
    assert status.startswith("T"), status
    result = _guard(tmp_path, repo, "--staged")
    assert result.returncode == 1, _out(result)


# Blocklist terms in paths

def test_term_in_filename_is_blocked_and_redacted(tmp_path):
    result = _run_guard_in_repo(tmp_path, "zzsecretbrand_notes.md", "clean content\n", [TERM])
    output = _out(result)
    assert result.returncode == 1, output
    assert "<redacted path" in output
    assert TERM not in output.lower()


def test_path_redaction_applies_to_all_violations_for_that_path():
    violations = check_path("workspaces/ZZSecretBrand/a.yaml", [TERM])
    assert {v.reason for v in violations} >= {"private directory", "path contains blocklist term #1"}
    assert all(v.path.startswith("<redacted path ") for v in violations)
    content_violations = check_files({"ZZ-Secret-Brand.md": b"zzsecretbrand"}, [TERM])
    assert content_violations
    assert all(TERM not in v.path.lower() and "secret" not in v.path.lower() for v in content_violations)


# Content: encodings, binaries

def test_utf16_content_with_term_is_blocked(tmp_path):
    repo = _init_repo(tmp_path)
    _stage(repo, "notes.txt", "Client ZZSecretBrand budget\n".encode("utf-16"))
    result = _guard(tmp_path, repo, "--staged")
    assert result.returncode == 1, _out(result)
    assert "blocklist term #1" in result.stdout


def test_utf16_unit_check():
    assert check_content("a.txt", b"\xfe\xff" + "zzsecretbrand".encode("utf-16-be"), [TERM])
    assert check_content("a.txt", b"\xff\xfe" + "zzsecretbrand".encode("utf-16-le"), [TERM])
    assert check_content("a.txt", "clean".encode("utf-16"), [TERM]) == []


PNG = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x02\x00\x00\x00"


def test_binary_content_is_blocked(tmp_path):
    repo = _init_repo(tmp_path)
    _stage(repo, "notes.bin", b"\x00\x01\x02 some bytes \x00")
    result = _guard(tmp_path, repo, "--staged")
    assert result.returncode == 1, _out(result)
    assert "binary file" in result.stdout


def test_png_allowed_in_docs_but_blocked_elsewhere(tmp_path):
    repo = _init_repo(tmp_path)
    _stage(repo, "docs/shot.png", PNG)
    result = _guard(tmp_path, repo, "--staged")
    assert result.returncode == 0, _out(result)
    _git(repo, "rm", "-q", "--cached", "docs/shot.png")
    _stage(repo, "assets/shot.png", PNG)
    result = _guard(tmp_path, repo, "--staged")
    assert result.returncode == 1, _out(result)
    assert "binary file" in result.stdout


def test_png_in_examples_allowed_unit():
    assert check_content("examples/acme/ad.png", PNG, [TERM]) == []
    assert check_content("assets/ad.png", PNG, [TERM])


# Term normalization

def test_separator_variant_matches_term():
    assert check_content("notes.md", b"Client ZZ-Secret Brand spent", [TERM])
    assert check_content("notes.md", "Client \uff3a\uff3asecret_brand".encode(), [TERM])  # fullwidth ZZ


def test_check_message_reports_term_number_only():
    violations = check_message("commit message", "Notes for ZZ Secret Brand", ["other", TERM])
    assert violations == [check_message("commit message", "zzsecretbrand", ["other", TERM])[0]]
    assert violations[0].path == "commit message"
    assert violations[0].reason == "commit message contains blocklist term #2"
    assert check_message("commit message", "clean", [TERM]) == []


# Blocklist loading

def test_short_term_in_blocklist_is_rejected_without_echoing(tmp_path):
    f = tmp_path / "blocklist.txt"
    f.write_text("zzsecretbrand\nabc\n")
    with pytest.raises(BlocklistError) as info:
        load_blocklist(f)
    assert "abc" not in str(info.value)
    assert "2" in str(info.value)


def test_short_term_makes_guard_exit_1_without_echoing(tmp_path):
    repo = _init_repo(tmp_path)
    _stage(repo, "README.md", "hello\n")
    result = _guard(tmp_path, repo, "--staged", blocklist_terms=(TERM, "abc"))
    assert result.returncode == 1
    assert "abc" not in _out(result)


def test_blocklist_error_is_a_value_error():
    assert issubclass(BlocklistError, ValueError)


def test_env_blocklist_pointing_to_missing_file_raises(tmp_path, monkeypatch):
    monkeypatch.setenv("ADSAUDIT_BLOCKLIST", str(tmp_path / "missing.txt"))
    with pytest.raises(BlocklistError):
        load_blocklist()


def test_env_blocklist_pointing_to_missing_file_fails_guard(tmp_path):
    repo = _init_repo(tmp_path)
    _stage(repo, "README.md", "hello\n")
    env = {**os.environ, "ADSAUDIT_BLOCKLIST": str(tmp_path / "missing.txt")}
    env.pop("ADSAUDIT_REQUIRE_BLOCKLIST", None)
    result = subprocess.run([sys.executable, str(GUARD), "--staged"], cwd=repo, env=env,
                            capture_output=True, text=True)
    assert result.returncode == 1, _out(result)


# History

def test_deleted_private_file_is_caught_by_history_not_all(tmp_path):
    repo = _init_repo(tmp_path)
    _stage(repo, "workspaces/c.yaml", "name: c\n")
    _commit(repo, "add data")
    _git(repo, "rm", "-q", "workspaces/c.yaml")
    _commit(repo, "remove data")
    assert _guard(tmp_path, repo, "--all").returncode == 0
    result = _guard(tmp_path, repo, "--history")
    assert result.returncode == 1, _out(result)
    assert "private directory" in result.stdout


def test_history_catches_term_in_deleted_file_content(tmp_path):
    repo = _init_repo(tmp_path)
    _stage(repo, "notes.md", "client zzsecretbrand\n")
    _commit(repo)
    _stage(repo, "notes.md", "clean\n")
    _commit(repo)
    result = _guard(tmp_path, repo, "--history")
    assert result.returncode == 1, _out(result)
    assert TERM not in _out(result).lower()


def test_history_catches_term_in_commit_message(tmp_path):
    repo = _init_repo(tmp_path)
    _stage(repo, "README.md", "public\n")
    _commit(repo, "Kickoff notes for ZZSecretBrand")
    result = _guard(tmp_path, repo, "--history")
    output = _out(result)
    assert result.returncode == 1, output
    assert "commit message contains blocklist term #1" in output
    assert TERM not in output.lower()


def test_history_passes_on_clean_repo_and_empty_repo(tmp_path):
    repo = _init_repo(tmp_path)
    assert _guard(tmp_path, repo, "--history").returncode == 0
    _stage(repo, "README.md", "public\n")
    _commit(repo, "initial")
    result = _guard(tmp_path, repo, "--history")
    assert result.returncode == 0, _out(result)


# Commit-msg mode

def test_message_file_with_term_fails(tmp_path):
    repo = _init_repo(tmp_path)
    msg = tmp_path / "COMMIT_EDITMSG"
    msg.write_text("Add ZZSecretBrand report\n")
    result = _guard(tmp_path, repo, "--message", str(msg))
    assert result.returncode == 1, _out(result)
    assert TERM not in _out(result).lower()


def test_message_file_ignores_comment_lines(tmp_path):
    repo = _init_repo(tmp_path)
    msg = tmp_path / "COMMIT_EDITMSG"
    msg.write_text("Add report\n# zzsecretbrand mentioned in a comment\n")
    result = _guard(tmp_path, repo, "--message", str(msg))
    assert result.returncode == 0, _out(result)


# Ref names and tag messages

def test_check_ref_redacts_and_numbers_term():
    violations = check_ref("refs/heads/feature/ZZ-Secret-Brand", ["other", TERM])
    assert len(violations) == 1
    assert violations[0].reason == "ref name contains blocklist term #2"
    assert violations[0].path.startswith("<redacted ref ")
    assert "secret" not in violations[0].path.lower()
    assert check_ref("refs/heads/main", [TERM]) == []


def test_history_blocks_branch_named_with_term(tmp_path):
    repo = _init_repo(tmp_path)
    _stage(repo, "README.md", "public\n")
    _commit(repo, "initial")
    _git(repo, "branch", "zzsecretbrand-audit")
    result = _guard(tmp_path, repo, "--history")
    output = _out(result)
    assert result.returncode == 1, output
    assert "ref name contains blocklist term #1" in output
    assert TERM not in output.lower()


def test_history_blocks_tag_named_with_term(tmp_path):
    repo = _init_repo(tmp_path)
    _stage(repo, "README.md", "public\n")
    _commit(repo, "initial")
    _git(repo, "tag", "ZZSecretBrand-v1")
    result = _guard(tmp_path, repo, "--history")
    assert result.returncode == 1, _out(result)
    assert TERM not in _out(result).lower()


def test_history_blocks_annotated_tag_message_with_term(tmp_path):
    repo = _init_repo(tmp_path)
    _stage(repo, "README.md", "public\n")
    _commit(repo, "initial")
    _git(repo, "tag", "-a", "v1.0", "-m", "Release for ZZ Secret Brand")
    result = _guard(tmp_path, repo, "--history")
    output = _out(result)
    assert result.returncode == 1, output
    assert "tag message contains blocklist term #1" in output
    assert TERM not in output.lower()


def test_history_passes_with_clean_refs_and_tags(tmp_path):
    repo = _init_repo(tmp_path)
    _stage(repo, "README.md", "public\n")
    _commit(repo, "initial")
    _git(repo, "branch", "feature/clean")
    _git(repo, "tag", "-a", "v1.0", "-m", "First release")
    _git(repo, "tag", "light")
    result = _guard(tmp_path, repo, "--history")
    assert result.returncode == 0, _out(result)


def _guard_stdin(tmp_path, repo, stdin, *args):
    blocklist = tmp_path / "blocklist.txt"
    blocklist.write_text(TERM + "\n")
    env = {**os.environ, "ADSAUDIT_BLOCKLIST": str(blocklist)}
    return subprocess.run([sys.executable, str(GUARD), "--refs-from-stdin", *args],
                          cwd=repo, env=env, input=stdin, capture_output=True, text=True)


def test_pre_push_stdin_local_ref_with_term_blocked(tmp_path):
    repo = _init_repo(tmp_path)
    sha = "a" * 40
    result = _guard_stdin(tmp_path, repo,
                          f"refs/heads/zzsecretbrand {sha} refs/heads/main {'0' * 40}\n")
    output = _out(result)
    assert result.returncode == 1, output
    assert "ref name contains blocklist term #1" in output
    assert TERM not in output.lower()


def test_pre_push_stdin_remote_ref_with_term_blocked(tmp_path):
    repo = _init_repo(tmp_path)
    sha = "a" * 40
    result = _guard_stdin(tmp_path, repo,
                          f"refs/heads/main {sha} refs/heads/ZZ_Secret_Brand {'0' * 40}\n")
    assert result.returncode == 1, _out(result)
    assert "secret" not in _out(result).lower()


def test_pre_push_stdin_clean_refs_pass(tmp_path):
    repo = _init_repo(tmp_path)
    sha = "a" * 40
    stdin = (f"refs/heads/main {sha} refs/heads/main {'0' * 40}\n"
             f"(delete) {'0' * 40} refs/heads/old {sha}\n")
    result = _guard_stdin(tmp_path, repo, stdin)
    assert result.returncode == 0, _out(result)
    assert _guard_stdin(tmp_path, repo, "").returncode == 0
