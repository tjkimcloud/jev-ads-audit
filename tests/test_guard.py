import os
import shutil
import subprocess
import sys
import time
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
    display_path,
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


CONTROLLED_ENV = ("CI", "ADSAUDIT_SHOW_PATHS", "ADSAUDIT_REQUIRE_BLOCKLIST", "ADSAUDIT_BLOCKLIST")


def _base_env(**extra):
    """os.environ minus the variables that change guard behaviour, plus extra."""
    env = {k: v for k, v in os.environ.items() if k not in CONTROLLED_ENV}
    env.update(extra)
    return env


def _guard(tmp_path, repo, *args, blocklist_terms=(TERM,), env_extra=None, stdin=None):
    blocklist = tmp_path / "blocklist.txt"
    blocklist.write_text("\n".join(blocklist_terms) + "\n")
    env = _base_env(ADSAUDIT_BLOCKLIST=str(blocklist), **(env_extra or {}))
    return subprocess.run(
        [sys.executable, str(GUARD), *args],
        cwd=repo, env=env, input=stdin, capture_output=True, text=True,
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


def test_message_file_scans_comment_lines(tmp_path):
    repo = _init_repo(tmp_path)
    msg = tmp_path / "COMMIT_EDITMSG"
    msg.write_text("Add report\n# zzsecretbrand mentioned in a comment\n")
    result = _guard(tmp_path, repo, "--message", str(msg))
    assert result.returncode == 1, _out(result)
    assert TERM not in _out(result).lower()


def test_message_file_stops_at_scissors_line(tmp_path):
    repo = _init_repo(tmp_path)
    msg = tmp_path / "COMMIT_EDITMSG"
    msg.write_text(
        "Add report\n"
        "# ------------------------ >8 ------------------------\n"
        "diff --git a/notes.md b/notes.md\n-old zzsecretbrand line\n"
    )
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


ZERO = "0" * 40


def _repo_with_commit(tmp_path):
    repo = _init_repo(tmp_path)
    _stage(repo, "README.md", "public\n")
    _commit(repo, "initial")
    return repo, _git(repo, "rev-parse", "HEAD").stdout.decode().strip()


def test_pre_push_stdin_local_ref_with_term_blocked(tmp_path):
    repo, sha = _repo_with_commit(tmp_path)
    result = _guard(tmp_path, repo, "--pre-push",
                    stdin=f"refs/heads/zzsecretbrand {sha} refs/heads/main {ZERO}\n")
    output = _out(result)
    assert result.returncode == 1, output
    assert "ref name contains blocklist term #1" in output
    assert TERM not in output.lower()


def test_pre_push_stdin_remote_ref_with_term_blocked(tmp_path):
    repo, sha = _repo_with_commit(tmp_path)
    result = _guard(tmp_path, repo, "--pre-push",
                    stdin=f"refs/heads/main {sha} refs/heads/ZZ_Secret_Brand {ZERO}\n")
    assert result.returncode == 1, _out(result)
    assert "secret" not in _out(result).lower()


def test_pre_push_stdin_clean_refs_pass(tmp_path):
    repo, sha = _repo_with_commit(tmp_path)
    stdin = (f"refs/heads/main {sha} refs/heads/main {ZERO}\n"
             f"(delete) {ZERO} refs/heads/old {sha}\n")
    result = _guard(tmp_path, repo, "--pre-push", stdin=stdin)
    assert result.returncode == 0, _out(result)
    assert _guard(tmp_path, repo, "--pre-push", stdin="").returncode == 0


def test_pre_push_scans_sha_not_reachable_from_any_ref(tmp_path):
    repo, _ = _repo_with_commit(tmp_path)
    _stage(repo, "notes.md", "client zzsecretbrand\n")
    _commit(repo, "oops")
    leaked = _git(repo, "rev-parse", "HEAD").stdout.decode().strip()
    _git(repo, "reset", "-q", "--hard", "HEAD~1")
    assert _guard(tmp_path, repo, "--history").returncode == 0  # only the reflog has it
    result = _guard(tmp_path, repo, "--pre-push",
                    stdin=f"refs/heads/leak {leaked} refs/heads/leak {ZERO}\n")
    output = _out(result)
    assert result.returncode == 1, output
    assert "contains blocklist term #1" in output
    assert TERM not in output.lower()


def test_pre_push_unknown_sha_is_a_violation(tmp_path):
    repo, _ = _repo_with_commit(tmp_path)
    result = _guard(tmp_path, repo, "--pre-push",
                    stdin=f"refs/heads/x {'a' * 40} refs/heads/x {ZERO}\n")
    assert result.returncode == 1, _out(result)
    assert "unreadable entry" in result.stdout


# History: merges, stash, tags on blobs/trees, tag name headers

def test_history_catches_content_introduced_only_by_a_merge(tmp_path):
    repo, _ = _repo_with_commit(tmp_path)
    _git(repo, "checkout", "-q", "-b", "side")
    _stage(repo, "side.md", "side\n")
    _commit(repo, "side")
    _git(repo, "checkout", "-q", "-")
    _stage(repo, "main.md", "main\n")
    _commit(repo, "main")
    _git(repo, "merge", "-q", "--no-commit", "side")
    _stage(repo, "evil.md", "client zzsecretbrand\n")  # exists only in the merge commit
    _commit(repo, "merge side")
    _git(repo, "rm", "-q", "evil.md")
    _commit(repo, "remove")
    result = _guard(tmp_path, repo, "--history")
    assert result.returncode == 1, _out(result)
    assert "contains blocklist term #1" in result.stdout


def test_history_ignores_stash(tmp_path):
    repo, _ = _repo_with_commit(tmp_path)
    _write(repo, "README.md", "local notes on zzsecretbrand\n")
    _git(repo, "stash", "-q")
    assert _git(repo, "rev-parse", "--verify", "-q", "refs/stash").returncode == 0
    result = _guard(tmp_path, repo, "--history")
    assert result.returncode == 0, _out(result)


def test_history_scans_tag_pointing_at_blob(tmp_path):
    repo, _ = _repo_with_commit(tmp_path)
    _write(repo, "loose.txt", "client zzsecretbrand\n")
    blob = _git(repo, "hash-object", "-w", "loose.txt").stdout.decode().strip()
    (repo / "loose.txt").unlink()
    _git(repo, "tag", "blobtag", blob)
    result = _guard(tmp_path, repo, "--history")
    assert result.returncode == 1, _out(result)
    assert "contains blocklist term #1" in result.stdout
    assert TERM not in _out(result).lower()


def test_history_scans_annotated_tag_pointing_at_tree(tmp_path):
    repo, _ = _repo_with_commit(tmp_path)
    _write(repo, "x/workspaces/a.yaml", "name: a\n")
    _git(repo, "add", "x")
    tree = _git(repo, "write-tree").stdout.decode().strip()
    _git(repo, "rm", "-q", "-r", "--cached", "x")
    _git(repo, "tag", "-a", "-m", "a tree", "treetag", tree)
    result = _guard(tmp_path, repo, "--history")
    assert result.returncode == 1, _out(result)
    assert "private directory" in result.stdout


def test_history_checks_tag_name_header_inside_tag_object(tmp_path):
    repo, sha = _repo_with_commit(tmp_path)
    tag_obj = (f"object {sha}\ntype commit\ntag ZZSecretBrand-internal\n"
               "tagger T <t@example.com> 1700000000 +0000\n\nclean message\n")
    tag_sha = subprocess.run(["git", "mktag"], cwd=repo, input=tag_obj, text=True,
                             capture_output=True, check=True).stdout.strip()
    _git(repo, "update-ref", "refs/tags/v1", tag_sha)
    result = _guard(tmp_path, repo, "--history")
    output = _out(result)
    assert result.returncode == 1, output
    assert "ref name contains blocklist term #1" in output
    assert TERM not in output.lower()


# Redaction display

def test_show_paths_prints_plain_path_locally(tmp_path):
    repo = _init_repo(tmp_path)
    _stage(repo, "zzsecretbrand_notes.md", "clean\n")
    result = _guard(tmp_path, repo, "--staged", env_extra={"ADSAUDIT_SHOW_PATHS": "1"})
    assert result.returncode == 1
    assert "BLOCKED zzsecretbrand_notes.md:" in result.stdout


def test_show_paths_is_ignored_in_ci(tmp_path):
    repo = _init_repo(tmp_path)
    _stage(repo, "zzsecretbrand_notes.md", "clean\n")
    result = _guard(tmp_path, repo, "--staged", env_extra={"ADSAUDIT_SHOW_PATHS": "1", "CI": "true"})
    assert result.returncode == 1
    assert "<redacted path" in result.stdout
    assert TERM not in _out(result).lower()


def test_redaction_hash_is_salted_with_blocklist(monkeypatch):
    monkeypatch.delenv("ADSAUDIT_SHOW_PATHS", raising=False)
    import hashlib
    one = display_path("zzsecretbrand.md", [TERM])
    two = display_path("zzsecretbrand.md", [TERM, "otherterm"])
    assert one.startswith("<redacted path ") and two.startswith("<redacted path ")
    assert one != two
    unsalted = hashlib.sha256(b"zzsecretbrand.md").hexdigest()[:10]
    assert unsalted not in one


# Required blocklist

def test_required_blocklist_with_empty_file_fails(tmp_path):
    repo, _ = _repo_with_commit(tmp_path)
    empty = tmp_path / "empty.txt"
    empty.write_text("# only a comment\n\n")
    env = _base_env(ADSAUDIT_BLOCKLIST=str(empty), ADSAUDIT_REQUIRE_BLOCKLIST="1")
    result = subprocess.run([sys.executable, str(GUARD), "--all"], cwd=repo, env=env,
                            capture_output=True, text=True)
    assert result.returncode == 1
    assert "blocklist required" in result.stderr
    env.pop("ADSAUDIT_REQUIRE_BLOCKLIST")
    result = subprocess.run([sys.executable, str(GUARD), "--all"], cwd=repo, env=env,
                            capture_output=True, text=True)
    assert result.returncode == 0
    assert "warning: no blocklist" in result.stderr


# The real hook scripts, end to end. gitleaks is stubbed with a no-op script
# earlier on PATH so these tests exercise our hooks, not gitleaks.

def _hooked_repo(tmp_path, stub_gitleaks=True, stub_tail="exit 0"):
    repo, _ = _repo_with_commit(tmp_path)
    for sub in ("scripts", "adsaudit"):
        shutil.copytree(REPO_ROOT / sub, repo / sub, ignore=shutil.ignore_patterns("__pycache__"))
    with open(repo / ".git" / "info" / "exclude", "a") as f:
        f.write("scripts/\nadsaudit/\n")  # untracked copies the hooks run from
    _git(repo, "config", "core.hooksPath", "scripts/hooks")
    stub_dir = tmp_path / "stubbin"
    stub_dir.mkdir()
    stub = stub_dir / ("gitleaks" if stub_gitleaks else "unused-stub")
    # Records its arguments (one per line) so tests can check what the hook passed.
    stub.write_text(f'#!/bin/sh\nprintf "%s\\n" "$@" > "{stub_dir}/gitleaks-args"\n{stub_tail}\n')
    stub.chmod(0o755)
    remote = tmp_path / "remote.git"
    subprocess.run(["git", "init", "-q", "--bare", str(remote)], check=True)
    _git(repo, "remote", "add", "origin", str(remote))
    blocklist = tmp_path / "blocklist.txt"
    blocklist.write_text(TERM + "\n")
    env = _base_env(ADSAUDIT_BLOCKLIST=str(blocklist),
                    PATH=f"{stub_dir}{os.pathsep}{os.environ['PATH']}")
    return repo, env, remote


def _hooked_git(repo, env, *args):
    # No core.hooksPath override here: the repo's scripts/hooks must run.
    cmd = ["git", "-c", "user.name=Test", "-c", "user.email=test@example.com",
           "-c", "commit.gpgsign=false", *args]
    return subprocess.run(cmd, cwd=repo, env=env, capture_output=True, text=True)


def test_commit_msg_hook_blocks_term_end_to_end(tmp_path):
    repo, env, _ = _hooked_repo(tmp_path)
    _write(repo, "notes.md", "clean\n")
    _hooked_git(repo, env, "add", "notes.md")
    result = _hooked_git(repo, env, "commit", "-q", "-m", "Notes for ZZ Secret Brand")
    assert result.returncode != 0, _out(result)
    assert "commit message contains blocklist term #1" in _out(result)
    assert TERM not in _out(result).lower()
    result = _hooked_git(repo, env, "commit", "-q", "-m", "Add notes")
    assert result.returncode == 0, _out(result)


def test_pre_commit_hook_blocks_private_path_end_to_end(tmp_path):
    repo, env, _ = _hooked_repo(tmp_path)
    _write(repo, "workspaces/a.yaml", "name: a\n")
    _hooked_git(repo, env, "add", "-f", "workspaces/a.yaml")
    result = _hooked_git(repo, env, "commit", "-q", "-m", "add data")
    assert result.returncode != 0, _out(result)
    assert "private directory" in _out(result)


def test_pre_push_hook_blocks_unreferenced_sha_end_to_end(tmp_path):
    repo, env, remote = _hooked_repo(tmp_path)
    result = _hooked_git(repo, env, "push", "-q", "origin", "HEAD:refs/heads/main")
    assert result.returncode == 0, _out(result)
    _stage(repo, "notes.md", "client zzsecretbrand\n")
    _commit(repo, "oops")
    leaked = _git(repo, "rev-parse", "HEAD").stdout.decode().strip()
    _git(repo, "reset", "-q", "--hard", "HEAD~1")
    result = _hooked_git(repo, env, "push", "-q", "origin", f"{leaked}:refs/heads/leak")
    output = _out(result)
    assert result.returncode != 0, output
    assert "contains blocklist term #1" in output
    assert TERM not in output.lower()
    refs = subprocess.run(["git", "for-each-ref"], cwd=remote, capture_output=True, text=True).stdout
    assert "refs/heads/leak" not in refs


def test_pre_push_hook_blocks_ref_name_end_to_end(tmp_path):
    repo, env, remote = _hooked_repo(tmp_path)
    result = _hooked_git(repo, env, "push", "-q", "origin", "HEAD:refs/heads/zzsecretbrand-wip")
    assert result.returncode != 0, _out(result)
    assert "ref name contains blocklist term #1" in _out(result)


def test_pre_push_hook_passes_pushed_sha_to_gitleaks(tmp_path):
    repo, env, _ = _hooked_repo(tmp_path)
    sha = _git(repo, "rev-parse", "HEAD").stdout.decode().strip()
    result = _hooked_git(repo, env, "push", "-q", "origin", f"{sha}:refs/heads/main")
    assert result.returncode == 0, _out(result)
    args = (tmp_path / "stubbin" / "gitleaks-args").read_text().splitlines()
    log_opts = next(a for a in args if a.startswith("--log-opts="))
    # A trailing space becomes an empty git argument: git fails, gitleaks scans
    # 0 commits and still reports "no leaks found".
    assert log_opts == f"--log-opts=--full-history --all -m {sha}"


def test_pre_push_hook_stops_when_git_cannot_list_the_push(tmp_path):
    repo, env, _ = _hooked_repo(tmp_path)
    bogus = "ab" * 20  # well-formed but not an object here
    result = subprocess.run(["sh", "scripts/hooks/pre-push"], cwd=repo, env=env, capture_output=True,
                            text=True, input=f"refs/heads/x {bogus} refs/heads/x {ZERO}\n")
    assert result.returncode != 0, _out(result)
    assert not (tmp_path / "stubbin" / "gitleaks-args").exists()  # gitleaks never ran


def _fake_github_token():
    # Built at runtime so this file never contains a token-shaped literal.
    import random
    import string
    rng = random.Random(7)
    return "ghp" + "_" + "".join(rng.choice(string.ascii_letters + string.digits) for _ in range(36))


@pytest.mark.skipif(shutil.which("gitleaks") is None, reason="needs the real gitleaks")
def test_pre_push_hook_gitleaks_scans_merge_only_content(tmp_path):
    repo, env, remote = _hooked_repo(tmp_path, stub_gitleaks=False)
    _git(repo, "checkout", "-q", "-b", "side")
    _stage(repo, "side.md", "side\n")
    _commit(repo, "side")
    _git(repo, "checkout", "-q", "-")
    _stage(repo, "main.md", "main\n")
    _commit(repo, "main")
    _git(repo, "merge", "-q", "--no-commit", "side")
    _stage(repo, "settings.py", f'token = "{_fake_github_token()}"\n')  # only in the merge
    _commit(repo, "merge side")
    _git(repo, "rm", "-q", "settings.py")
    _commit(repo, "remove")
    result = _hooked_git(repo, env, "push", "-q", "origin", "HEAD:refs/heads/main")
    assert result.returncode != 0, _out(result)
    assert "leaks found" in _out(result)
    refs = subprocess.run(["git", "for-each-ref"], cwd=remote, capture_output=True, text=True).stdout
    assert "refs/heads/main" not in refs


def _remote_refs(remote):
    return subprocess.run(["git", "for-each-ref", "--format=%(refname)"], cwd=remote,
                          capture_output=True, text=True).stdout.split()


def test_pre_push_hook_refuses_when_gitleaks_logs_an_error(tmp_path):
    # gitleaks prints git failures as ERR lines yet still exits 0 with "no leaks found".
    tail = "echo 'ERR [git] fatal: bad parent line in commit' >&2\necho 'INF no leaks found' >&2\nexit 0"
    repo, env, remote = _hooked_repo(tmp_path, stub_tail=tail)
    result = _hooked_git(repo, env, "push", "-q", "origin", "HEAD:refs/heads/main")
    assert result.returncode != 0, _out(result)
    assert "refusing to push" in _out(result)
    assert _remote_refs(remote) == []


def test_pre_push_hook_refuses_when_gitleaks_fails(tmp_path):
    repo, env, remote = _hooked_repo(tmp_path, stub_tail="exit 2")
    result = _hooked_git(repo, env, "push", "-q", "origin", "HEAD:refs/heads/main")
    assert result.returncode != 0, _out(result)
    assert _remote_refs(remote) == []


@pytest.mark.skipif(shutil.which("gitleaks") is None, reason="needs the real gitleaks")
def test_pre_push_hook_refuses_malformed_commit_gitleaks_cannot_read(tmp_path):
    repo, env, remote = _hooked_repo(tmp_path, stub_gitleaks=False)
    tree = _git(repo, "rev-parse", "HEAD^{tree}").stdout.decode().strip()
    parent = _git(repo, "rev-parse", "HEAD").stdout.decode().strip()
    who = "T <t@example.com> 1700000000 +0000"
    body = f"tree {tree}\nparent {parent}\nauthor {who}\ncommitter {who}\nparent x\n\nmsg\n".encode()
    sha = subprocess.run([*GIT, "hash-object", "-t", "commit", "--literally", "-w", "--stdin"], cwd=repo,
                         input=body, capture_output=True, check=True).stdout.decode().strip()
    result = _hooked_git(repo, env, "push", "-q", "origin", f"{sha}:refs/heads/main")
    assert result.returncode != 0, _out(result)
    assert "refusing to push" in _out(result)
    assert _remote_refs(remote) == []


def test_pre_push_hook_allows_deleting_term_named_remote_branch_after_fetch(tmp_path):
    repo, env, remote = _hooked_repo(tmp_path)
    assert _hooked_git(repo, env, "push", "-q", "origin", "HEAD:refs/heads/main").returncode == 0
    sha = _git(repo, "rev-parse", "HEAD").stdout.decode().strip()
    subprocess.run(["git", "update-ref", "refs/heads/zzsecretbrand-wip", sha], cwd=remote, check=True)
    _hooked_git(repo, env, "fetch", "-q", "origin")
    assert "refs/remotes/origin/zzsecretbrand-wip" in _git(repo, "for-each-ref").stdout.decode()
    result = _hooked_git(repo, env, "push", "-q", "origin", "--delete", "zzsecretbrand-wip")
    assert result.returncode == 0, _out(result)
    assert "refs/heads/zzsecretbrand-wip" not in _remote_refs(remote)


def test_tracking_ref_with_term_still_blocks_other_pushes(tmp_path):
    repo, sha = _repo_with_commit(tmp_path)
    _git(repo, "update-ref", "refs/remotes/origin/zzsecretbrand-wip", sha)
    stdin = f"refs/heads/main {sha} refs/heads/main {ZERO}\n"
    result = _guard(tmp_path, repo, "--pre-push", "--remote", "origin", stdin=stdin)
    assert result.returncode == 1, _out(result)
    stdin = f"(delete) {ZERO} refs/heads/zzsecretbrand-wip {sha}\n"
    result = _guard(tmp_path, repo, "--pre-push", "--remote", "origin", stdin=stdin)
    assert result.returncode == 0, _out(result)
    result = _guard(tmp_path, repo, "--pre-push", "--remote", "upstream", stdin=stdin)
    assert result.returncode == 1, _out(result)  # deleting on another remote doesn't excuse it


def test_backslashes_in_paths_are_escaped(tmp_path):
    repo = _init_repo(tmp_path)
    blob = subprocess.run([*GIT, "hash-object", "-w", "--stdin"], cwd=repo, input=b"x\n",
                          capture_output=True, check=True).stdout.decode().strip()
    _git(repo, "update-index", "--add", "--cacheinfo", f"100644,{blob},workspaces/a\\nb.yaml")
    result = _guard(tmp_path, repo, "--staged")
    assert result.returncode == 1, _out(result)
    # A real backslash-n in a name must not look like an escaped newline.
    assert "workspaces/a\\\\nb.yaml" in result.stdout, result.stdout


# Raw commit objects

def _write_raw_commit(repo, body: bytes):
    sha = subprocess.run([*GIT, "hash-object", "-t", "commit", "-w", "--literally", "--stdin"], cwd=repo,
                         input=body, capture_output=True, check=True).stdout.decode().strip()
    _git(repo, "update-ref", "refs/heads/main", sha)


def _raw_commit_base(repo):
    tree = _git(repo, "rev-parse", "HEAD^{tree}").stdout.decode().strip()
    parent = _git(repo, "rev-parse", "HEAD").stdout.decode().strip()
    who = b"T <t@example.com> 1700000000 +0000"
    return (f"tree {tree}\nparent {parent}\n".encode() + b"author " + who + b"\ncommitter " + who + b"\n")


def test_history_scans_extra_commit_headers(tmp_path):
    repo, _ = _repo_with_commit(tmp_path)
    _git(repo, "branch", "-M", "main")
    _write_raw_commit(repo, _raw_commit_base(repo) + b"x-client ZZSecretBrand\n\nclean message\n")
    result = _guard(tmp_path, repo, "--history")
    assert result.returncode == 1, _out(result)
    assert "commit message contains blocklist term #1" in result.stdout
    assert TERM not in _out(result).lower()


def test_history_scans_message_past_a_nul_byte(tmp_path):
    repo, _ = _repo_with_commit(tmp_path)
    _git(repo, "branch", "-M", "main")
    _write_raw_commit(repo, _raw_commit_base(repo) + b"\nclean subject\x00 zzsecretbrand\n")
    result = _guard(tmp_path, repo, "--history")
    assert result.returncode == 1, _out(result)
    assert TERM not in _out(result).lower()


def test_duplicate_author_line_is_scanned(tmp_path):
    repo, _ = _repo_with_commit(tmp_path)
    _git(repo, "branch", "-M", "main")
    _write_raw_commit(repo, _raw_commit_base(repo)
                      + b"author ZZSecretBrand <x@example.com> 1700000000 +0000\n\nok\n")
    result = _guard(tmp_path, repo, "--history")
    assert result.returncode == 1, _out(result)
    assert TERM not in _out(result).lower()


def test_parent_line_out_of_place_is_scanned(tmp_path):
    repo, _ = _repo_with_commit(tmp_path)
    _git(repo, "branch", "-M", "main")
    _write_raw_commit(repo, _raw_commit_base(repo) + b"parent zzsecretbrand\n\nok\n")
    result = _guard(tmp_path, repo, "--history")
    assert result.returncode == 1, _out(result)


def test_parent_line_that_is_not_a_sha_is_scanned(tmp_path):
    repo, _ = _repo_with_commit(tmp_path)
    _git(repo, "branch", "-M", "main")
    tree = _git(repo, "rev-parse", "HEAD^{tree}").stdout.decode().strip()
    who = b"T <t@example.com> 1700000000 +0000"
    body = f"tree {tree}\n".encode() + b"parent zzsecretbrand\nauthor " + who + b"\ncommitter " + who + b"\n\nok\n"
    sha = subprocess.run([*GIT, "hash-object", "-t", "commit", "-w", "--literally", "--stdin"], cwd=repo,
                         input=body, capture_output=True, check=True).stdout.decode().strip()
    # update-ref won't point at an unparsable commit, so write the ref file directly.
    (repo / ".git" / "refs" / "heads" / "main").write_text(sha + "\n")
    result = _guard(tmp_path, repo, "--history")
    # Either the header scan or git's own parse failure must refuse; both fail closed.
    assert result.returncode == 1, _out(result)
    assert TERM not in _out(result).lower()
    assert "Traceback" not in _out(result)


def test_duplicate_tag_header_is_scanned(tmp_path):
    repo, sha = _repo_with_commit(tmp_path)
    body = (f"object {sha}\ntype commit\ntag v1\ntagger T <t@example.com> 1700000000 +0000\n"
            "tag ZZSecretBrand\n\nclean\n").encode()
    tag = subprocess.run([*GIT, "hash-object", "-t", "tag", "--literally", "-w", "--stdin"], cwd=repo,
                         input=body, capture_output=True, check=True).stdout.decode().strip()
    _git(repo, "update-ref", "refs/tags/v1", tag)
    result = _guard(tmp_path, repo, "--history")
    assert result.returncode == 1, _out(result)
    assert "tag message contains blocklist term #1" in result.stdout
    assert TERM not in _out(result).lower()


def test_author_and_committer_lines_are_not_scanned(tmp_path):
    repo, _ = _repo_with_commit(tmp_path)
    _git(repo, "branch", "-M", "main")
    tree = _git(repo, "rev-parse", "HEAD^{tree}").stdout.decode().strip()
    who = b"ZZSecretBrand Person <p@example.com> 1700000000 +0000"
    _write_raw_commit(repo, f"tree {tree}\n".encode() + b"author " + who + b"\ncommitter " + who + b"\n\nok\n")
    result = _guard(tmp_path, repo, "--history")
    assert result.returncode == 0, _out(result)


# Pre-push deletions and output escaping

def test_pre_push_allows_deleting_remote_ref_named_with_term(tmp_path):
    repo, sha = _repo_with_commit(tmp_path)
    result = _guard(tmp_path, repo, "--pre-push", stdin=f"(delete) {ZERO} refs/heads/zzsecretbrand {sha}\n")
    assert result.returncode == 0, _out(result)


def test_control_characters_in_paths_are_escaped(tmp_path):
    repo = _init_repo(tmp_path)
    blob = subprocess.run([*GIT, "hash-object", "-w", "--stdin"], cwd=repo, input=b"x\n",
                          capture_output=True, check=True).stdout.decode().strip()
    for name in ("workspaces/a\nBLOCKED fake.yaml", "workspaces/b\u202eyaml.txt"):
        _git(repo, "update-index", "--add", "--cacheinfo", f"100644,{blob},{name}")
    result = _guard(tmp_path, repo, "--staged")
    assert result.returncode == 1, _out(result)
    lines = result.stdout.splitlines()
    assert sum(line.startswith("BLOCKED") for line in lines) == 2, result.stdout
    assert "workspaces/a\\nBLOCKED fake.yaml" in result.stdout
    assert "\u202e" not in result.stdout and "\\u202e" in result.stdout


# Performance: history scan must stay fast (one git log + one cat-file process).

def _fast_import_repo(repo, commits):
    stream = []
    for i in range(1, commits + 1):
        msg = f"commit {i}\n".encode()
        stream.append(b"commit refs/heads/main\n")
        stream.append(f"committer T <t@example.com> {1700000000 + i} +0000\n".encode())
        stream.append(b"data %d\n%s" % (len(msg), msg))
        for j in range(3):
            body = (f"line {i} of public notes\n" * 20).encode() + b"#" * j
            stream.append(f"M 100644 inline src/mod{(i * 3 + j) % 50}/file{j}.py\n".encode())
            stream.append(b"data %d\n%s\n" % (len(body), body))
    subprocess.run(["git", "fast-import", "--quiet"], cwd=repo, input=b"".join(stream), check=True)


def test_history_scan_of_300_commits_is_fast(tmp_path):
    repo = _init_repo(tmp_path)
    setup_start = time.monotonic()
    _fast_import_repo(repo, 300)
    if time.monotonic() - setup_start > 10:
        pytest.skip("git is too slow here to time the scan meaningfully")
    start = time.monotonic()
    result = _guard(tmp_path, repo, "--history")
    elapsed = time.monotonic() - start
    assert result.returncode == 0, _out(result)
    assert elapsed < 3.0, f"--history took {elapsed:.2f}s on 300 commits"
