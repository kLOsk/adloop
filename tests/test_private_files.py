"""Credential files are owner-only from the first byte and replaced in one step."""

from __future__ import annotations

import json
import os
import stat

import pytest

from adloop.private_files import (
    restrict_to_owner,
    write_private_json,
    write_private_text,
)

posix_only = pytest.mark.skipif(os.name == "nt", reason="POSIX file modes")


def _mode(path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


@pytest.fixture
def permissive_umask():
    old = os.umask(0o022)
    yield
    os.umask(old)


@posix_only
def test_a_new_file_is_owner_only_under_a_permissive_umask(tmp_path, permissive_umask):
    target = tmp_path / "nested" / "token.json"
    write_private_text(target, "secret")
    assert target.read_text() == "secret"
    assert _mode(target) == 0o600


@posix_only
def test_a_world_readable_file_is_replaced_by_an_owner_only_one(tmp_path, permissive_umask):
    target = tmp_path / "token.json"
    target.write_text("old secret")
    target.chmod(0o644)
    write_private_json(target, {"refresh_token": "new"}, indent=2)
    assert json.loads(target.read_text()) == {"refresh_token": "new"}
    assert _mode(target) == 0o600


@posix_only
def test_the_secret_is_never_in_a_file_others_can_read(tmp_path, permissive_umask, monkeypatch):
    # The target keeps its old content and mode until the finished,
    # owner-only file replaces it.
    target = tmp_path / "token.json"
    target.write_text("old secret")
    target.chmod(0o644)
    seen = {}
    real_replace = os.replace

    def spy(src, dst):
        seen["target_before"] = (target.read_text(), _mode(target))
        seen["temp"] = (open(src).read(), stat.S_IMODE(os.stat(src).st_mode))
        real_replace(src, dst)

    monkeypatch.setattr("adloop.private_files.os.replace", spy)
    write_private_text(target, "new secret")
    assert seen["target_before"] == ("old secret", 0o644)
    assert seen["temp"] == ("new secret", 0o600)
    assert target.read_text() == "new secret"


def test_a_failed_write_leaves_the_old_file_and_no_temporary_file(tmp_path, monkeypatch):
    target = tmp_path / "token.json"
    target.write_text("old secret")

    def boom(src, dst):
        raise OSError("disk full")

    monkeypatch.setattr("adloop.private_files.os.replace", boom)
    with pytest.raises(OSError, match="disk full"):
        write_private_text(target, "new secret")
    assert target.read_text() == "old secret"
    assert [f.name for f in tmp_path.iterdir()] == ["token.json"]


@posix_only
def test_restrict_to_owner_takes_group_and_other_access_away(tmp_path):
    target = tmp_path / "token.json"
    target.write_text("secret")
    target.chmod(0o644)
    restrict_to_owner(target)
    assert _mode(target) == 0o600


@posix_only
def test_restrict_to_owner_leaves_a_private_file_and_a_missing_one_alone(tmp_path):
    target = tmp_path / "token.json"
    target.write_text("secret")
    target.chmod(0o400)
    restrict_to_owner(target)
    assert _mode(target) == 0o400
    restrict_to_owner(tmp_path / "missing.json")


@posix_only
def test_the_reddit_token_file_is_owner_only(tmp_path, permissive_umask):
    from adloop.reddit.auth import load_token_file, save_token_file

    target = tmp_path / "reddit_token.json"
    save_token_file(target, {"refresh_token": "rt"})
    assert load_token_file(target) == {"refresh_token": "rt"}
    assert _mode(target) == 0o600
