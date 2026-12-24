"""Tests for audit.py: the read-only folder report."""

import subprocess

from stacks import audit


def test_audit_finds_books_in_an_organized_library(tmp_path, monkeypatch):
    for p in [tmp_path / "A" / "A - One" / "A - One.m4b", tmp_path / "flat.m4b", tmp_path / ".stacks-x" / "p.m4b"]:
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(b"x")
    monkeypatch.setattr(audit, "inspect", lambda p: {"file": p.name})
    assert sorted(r["file"] for r in audit.audit_dir(tmp_path)) == ["A - One.m4b", "flat.m4b"]


def test_missing_ffprobe_does_not_crash(monkeypatch, tmp_path):
    def boom(*a, **k):
        raise FileNotFoundError(2, "No such file or directory", "ffprobe")

    monkeypatch.setattr(subprocess, "run", boom)
    f = tmp_path / "x.m4b"
    f.write_bytes(b"x")
    assert "ffprobe unavailable" in audit.inspect(f)["error"]


def _book(path, data=b"x"):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


def test_audit_reports_a_broken_symlink_and_carries_on(tmp_path, monkeypatch):
    (tmp_path / "gone.m4b").symlink_to(tmp_path / "nowhere.m4b")
    _book(tmp_path / "ok.m4b")
    monkeypatch.setattr(audit, "_ffprobe", lambda p: {"streams": [{"codec_type": "audio"}], "format": {}})
    rows = audit.audit_dir(tmp_path)
    by = {r["file"]: r for r in rows}
    assert "error" in by["gone.m4b"]
    assert by["ok.m4b"]["audio"] == ["?"] and by["ok.m4b"]["duration_h"] == 0.0
    s = audit.summarize(rows)
    assert [f for f, _ in s["errors"]] == ["gone.m4b"] and s["total_files"] == 1


def test_audit_survives_odd_ffprobe_output(tmp_path, monkeypatch):
    f = _book(tmp_path / "x.m4b")
    for weird in ({"streams": "nope", "format": None, "chapters": [None]},
                  {"format": {"duration": "N/A"}},
                  {"streams": [{"codec_name": "aac"}]}):
        monkeypatch.setattr(audit, "_ffprobe", lambda p, w=weird: w)
        assert "error" not in audit.inspect(f)
    monkeypatch.setattr(audit, "_ffprobe", lambda p: (_ for _ in ()).throw(RuntimeError("boom")))
    assert "boom" in audit.inspect(f)["error"]


def test_a_file_named_like_an_option_is_probed_as_a_file(tmp_path, monkeypatch):
    """Under a relative folder, ``-version.m4b`` reached ffprobe as
    ``-version.m4b``, an option; and the audit's probe had no protocol
    whitelist. All three probes now share one call that has both."""
    calls = []

    def run(cmd, *a, timeout=None, **k):
        calls.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, stdout="{}", stderr="")

    monkeypatch.chdir(tmp_path)
    _book(tmp_path / "lib" / "-version.m4b")
    monkeypatch.setattr(subprocess, "run", run)
    audit.audit_dir(audit.Path("lib"))
    from stacks import downloader
    downloader._probe_audio(audit.Path("lib/-version.m4b"), "channels")
    downloader._has_titled_chapters(audit.Path("lib/-version.m4b"))
    assert len(calls) == 3
    for cmd in calls:
        assert cmd[0] == "ffprobe" and cmd[-1] == str(tmp_path / "lib" / "-version.m4b")
        assert cmd[cmd.index("-protocol_whitelist") + 1] == "file"
