import json

import pytest

from stacks import api, catalog, config, utils


def test_write_atomic_writes_and_leaves_no_temp(tmp_path):
    p = tmp_path / "c.json"
    utils.atomic_write(p, '{"a": 1}')
    utils.atomic_write(p, '{"a": 2}')
    assert json.loads(p.read_text()) == {"a": 2}
    assert [q.name for q in tmp_path.iterdir()] == ["c.json"]


def test_write_atomic_failure_keeps_old_file_and_cleans_up(tmp_path, monkeypatch):
    p = tmp_path / "c.json"
    p.write_text("old")

    def boom(src, dst):
        raise OSError("rename failed")

    monkeypatch.setattr(utils.os, "replace", boom)
    with pytest.raises(OSError):
        utils.atomic_write(p, "new")
    assert p.read_text() == "old"
    assert [q.name for q in tmp_path.iterdir()] == ["c.json"]


def test_write_atomic_replaces_a_symlink_instead_of_following_it(tmp_path):
    victim = tmp_path / "victim"
    victim.write_text("keep")
    p = tmp_path / "c.json"
    p.symlink_to(victim)
    utils.atomic_write(p, "{}")
    assert victim.read_text() == "keep" and not p.is_symlink()


def test_write_atomic_fsyncs(tmp_path, monkeypatch):
    synced = []
    real = utils.os.fsync
    monkeypatch.setattr(utils.os, "fsync", lambda fd: (synced.append(fd), real(fd))[1])
    utils.atomic_write(tmp_path / "c.json", "{}")
    assert synced


@pytest.mark.parametrize("content", [
    b"[1]",                  # valid JSON, wrong top level
    b'{"items": 3}',         # items not a list
    b"{broken",              # damaged JSON
    b"\xff\xfe\x00garbage",  # not UTF-8
])
def test_a_damaged_library_cache_is_no_cache(stacks_home, content):
    config.library_cache_file().write_bytes(content)
    assert api.load_cached_library() is None
    assert catalog.load_cached_items() == []


def test_library_cache_items_are_validated_by_every_reader(stacks_home):
    config.library_cache_file().write_text(json.dumps({"items": [1, {"asin": "../x"}, {"asin": "B000000001"}]}))
    assert api.load_cached_library() == [{"asin": "B000000001"}]
    assert catalog.load_cached_items() == [{"asin": "B000000001"}]
    config.library_cache_file().write_text('{"items": [1]}')
    assert catalog.load_cached_items() == [] and api.load_cached_library() == []


def test_fetch_library_refetches_over_a_damaged_cache(stacks_home):
    config.library_cache_file().write_text("[1]")

    class Client:
        def get(self, path, **kw):
            return {"items": [{"asin": "B000000001"}]}
    assert api.fetch_library(Client()) == [{"asin": "B000000001"}]
    assert api.load_cached_library() == [{"asin": "B000000001"}]
    # and a valid cache is read without asking Audible
    assert api.fetch_library(None) == [{"asin": "B000000001"}]
