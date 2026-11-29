"""Tests for the clone step of gristle_ingest_github and stored-clone path safety.

These use a real local git repository as the "remote" (no network), because the
behavior under test is git's: which refs a shallow clone accepts, and what ends
up in the clone's ``.git/config``.
"""

from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

import pytest
from git import GitCommandError, Repo

from gristle.mcp import server


@pytest.fixture
def source_repo(tmp_path: Path) -> tuple[str, str, str]:
    """A repo with two commits on ``main``. Returns (path, first_sha, second_sha)."""
    src = tmp_path / "source"
    repo = Repo.init(src, initial_branch="main")
    with repo.config_writer() as cfg:
        cfg.set_value("user", "name", "Test")
        cfg.set_value("user", "email", "test@example.invalid")
        # GitHub serves any reachable commit by SHA; a plain local repo only does
        # so when this is enabled.
        cfg.set_value("uploadpack", "allowReachableSHA1InWant", "true")
    (src / "a.txt").write_text("first\n", encoding="utf-8")
    repo.index.add(["a.txt"])
    first = repo.index.commit("first").hexsha
    (src / "a.txt").write_text("second\n", encoding="utf-8")
    repo.index.add(["a.txt"])
    second = repo.index.commit("second").hexsha
    repo.close()
    return str(src), first, second


class TestCloneRepo:
    def test_default_branch(self, source_repo, tmp_path):
        src, _first, second = source_repo
        dest = str(tmp_path / "clone")
        server._clone_repo(src, src, dest, None)
        with Repo(dest) as repo:
            assert repo.head.commit.hexsha == second

    def test_branch_name(self, source_repo, tmp_path):
        src, _first, second = source_repo
        dest = str(tmp_path / "clone")
        server._clone_repo(src, src, dest, "main")
        with Repo(dest) as repo:
            assert repo.head.commit.hexsha == second

    def test_full_commit_sha(self, source_repo, tmp_path):
        """A commit SHA is not a branch name: `git clone --branch <sha>` fails, so
        the SHA must be fetched explicitly."""
        src, first, _second = source_repo
        dest = str(tmp_path / "clone")
        server._clone_repo(Path(src).as_uri(), Path(src).as_uri(), dest, first)
        with Repo(dest) as repo:
            assert repo.head.commit.hexsha == first
        assert (Path(dest) / "a.txt").read_text(encoding="utf-8") == "first\n"

    def test_credentials_are_not_left_in_the_stored_clone(self, source_repo, tmp_path):
        src, _first, _second = source_repo
        dest = str(tmp_path / "clone")
        stored = "https://github.com/owner/repo.git"
        server._clone_repo(src, stored, dest, None)
        with Repo(dest) as repo:
            assert list(repo.remote("origin").urls) == [stored]
        assert src not in (Path(dest) / ".git" / "config").read_text(encoding="utf-8")

    def test_credentials_are_not_left_after_a_failed_sha_fetch(self, source_repo, tmp_path):
        """The token-bearing URL is used for the fetch only, so even a fetch that
        fails leaves just the credential-free URL in .git/config."""
        src, _first, _second = source_repo
        dest = tmp_path / "clone"
        stored = "https://github.com/owner/repo.git"
        with pytest.raises(GitCommandError):
            server._clone_repo(Path(src).as_uri(), stored, str(dest), "0" * 40)
        config = (dest / ".git" / "config").read_text(encoding="utf-8")
        assert Path(src).as_uri() not in config
        assert stored in config

    def test_sha_fetch_records_the_stored_url(self, source_repo, tmp_path):
        src, first, _second = source_repo
        dest = str(tmp_path / "clone")
        stored = "https://github.com/owner/repo.git"
        server._clone_repo(Path(src).as_uri(), stored, dest, first)
        with Repo(dest) as repo:
            assert repo.head.commit.hexsha == first
            assert list(repo.remote("origin").urls) == [stored]


class TestRepoStorageDir:
    @pytest.fixture(autouse=True)
    def _storage_root(self, tmp_path):
        with patch.object(server.settings, "repo_storage_path", tmp_path / "repos"):
            yield

    def test_plain_id_is_a_child_of_the_root(self, tmp_path):
        assert server._repo_storage_dir("my-app") == (tmp_path / "repos" / "my-app").resolve()

    @pytest.mark.parametrize("repo_id", ["..", "../other", "a/b", "a/../../b", "", "."])
    def test_ids_that_leave_the_root_are_refused(self, repo_id):
        assert server._repo_storage_dir(repo_id) is None

    def test_absolute_path_is_refused(self, tmp_path):
        assert server._repo_storage_dir(str(tmp_path / "elsewhere")) is None


class TestIngestGithubGuards:
    async def test_escaping_repo_id_is_rejected_before_any_clone(self, tmp_path):
        with (
            patch.object(server.settings, "repo_storage_path", tmp_path / "repos"),
            patch.object(server, "_clone_repo") as clone,
        ):
            result = await server.gristle_ingest_github("owner/repo", repo_id="../escape")
        assert "error" in result
        clone.assert_not_called()

    async def test_token_is_redacted_from_a_failed_clone_error(self, tmp_path):
        token = "ghs_secretvalue123"

        def boom(clone_url, *_args):
            raise RuntimeError(f"fatal: unable to access '{clone_url}'")

        with (
            patch.object(server.settings, "repo_storage_path", tmp_path / "repos"),
            patch.object(server, "_clone_repo", side_effect=boom),
        ):
            result = await server.gristle_ingest_github("owner/repo", token=token, repo_id="app")
        assert token not in result["error"]
        assert "***" in result["error"]
