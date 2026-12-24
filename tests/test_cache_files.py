import json

import pytest

from stacks import utils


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
