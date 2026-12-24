"""Every ffprobe/ffmpeg run has a timeout, and running out of time is a clean
failure, never a hang or a traceback."""

import subprocess
from pathlib import Path

import pytest

from stacks import api, audit, doctor, downloader


def _timeouts(monkeypatch):
    """Make every subprocess.run time out, recording the timeout it was given."""
    seen = []

    def run(cmd, *a, timeout=None, **k):
        seen.append((cmd[0], timeout))
        raise subprocess.TimeoutExpired(cmd, timeout)

    monkeypatch.setattr(subprocess, "run", run)
    return seen


def test_audit_probe_times_out_as_an_error_row(tmp_path, monkeypatch):
    seen = _timeouts(monkeypatch)
    f = tmp_path / "a.m4b"
    f.write_bytes(b"x")
    row = audit.inspect(f)
    assert seen == [("ffprobe", audit.PROBE_TIMEOUT_S)] and audit.PROBE_TIMEOUT_S == 120
    assert "no answer in 120 s" in row["error"]


def test_downloader_probes_time_out_quietly(tmp_path, monkeypatch):
    seen = _timeouts(monkeypatch)
    f = tmp_path / "a.m4b"
    f.write_bytes(b"x")
    assert downloader._audio_codec(f) is None
    assert downloader._has_titled_chapters(f) is True  # a failed probe never blocks
    assert seen == [("ffprobe", 120), ("ffprobe", 120)]


def test_decode_check_timeout_is_a_download_error(tmp_path, monkeypatch):
    monkeypatch.setattr(downloader, "_probe_audio", lambda path, field: "2")
    seen = _timeouts(monkeypatch)
    with pytest.raises(downloader.DownloadError, match="was stopped"):
        downloader._verify_decodes(tmp_path / "a.m4b")
    assert seen == [("ffmpeg", downloader.PROBE_TIMEOUT_S)]


def test_remux_timeout_scales_with_size_and_is_a_download_error(tmp_path, monkeypatch):
    raw = tmp_path / "raw.aaxc"
    raw.write_bytes(b"\0" * (3 << 20))
    seen = _timeouts(monkeypatch)
    target = api.DownloadTarget(asin="B000000001", url="https://x", codec="AAXC", key="a" * 32, iv="b" * 32)
    with pytest.raises(downloader.DownloadError, match="stopped after"):
        downloader._decrypt_and_remux(target, raw, tmp_path / "out.m4b")
    ((cmd, timeout),) = seen
    assert cmd == "ffmpeg" and timeout == downloader.FFMPEG_BASE_TIMEOUT_S + 3


def test_chapter_injection_timeout_leaves_the_file_alone(tmp_path, monkeypatch):
    book = tmp_path / "book.m4b"
    book.write_bytes(b"original")
    seen = _timeouts(monkeypatch)
    payload = {"chapter_info": {"chapters": [{"title": "One", "start_offset_ms": 0, "length_ms": 500}]}}
    assert downloader._inject_chapters(book, payload) is False
    assert book.read_bytes() == b"original"
    assert seen and all(t and t >= downloader.FFMPEG_BASE_TIMEOUT_S for _, t in seen)


def test_scaled_timeout_is_generous_for_a_big_book(tmp_path):
    assert downloader.scaled_timeout(tmp_path / "missing") == downloader.FFMPEG_BASE_TIMEOUT_S
    big = tmp_path / "big.aaxc"
    with open(big, "wb") as f:
        f.truncate(1 << 30)  # sparse: a 1 GiB size that costs no disk
    # a 1 GiB copy gets over 20 minutes; re-encoding gets hours
    assert downloader.scaled_timeout(big) > 20 * 60
    assert downloader.scaled_timeout(big, downloader.ENCODE_MIN_BYTES_PER_S) > 4 * 3600


def _drm_free(tmp_path, monkeypatch, fail):
    """A DRM-free AAC book whose stream copy fails with ``fail``. Returns the
    list the ffmpeg runs are recorded in (args, timeout) and the remux call."""
    raw = tmp_path / "raw.m4a"
    raw.write_bytes(b"x")
    monkeypatch.setattr(downloader, "_audio_codec", lambda path: "aac")
    runs = []

    def run(args, timeout):
        runs.append((args, timeout))
        if len(runs) == 1:
            raise fail

    monkeypatch.setattr(downloader, "_run_ffmpeg", run)
    target = api.DownloadTarget(asin="B000000001", url="https://x", codec="MPEG")
    return runs, lambda: downloader._decrypt_and_remux(target, raw, tmp_path / "out.m4b")


def test_drm_free_copy_timeout_is_not_retried_as_a_re_encode(tmp_path, monkeypatch):
    runs, remux = _drm_free(tmp_path, monkeypatch, downloader.FfmpegTimeout("ffmpeg was stopped after 300 s"))
    with pytest.raises(downloader.FfmpegTimeout):
        remux()
    ((args, _),) = runs
    assert args[args.index("-c") + 1] == "copy"


def test_drm_free_copy_failure_falls_through_to_a_re_encode(tmp_path, monkeypatch):
    runs, remux = _drm_free(tmp_path, monkeypatch, downloader.DownloadError("ffmpeg failed: bad stream"))
    remux()
    (copy, copy_t), (encode, encode_t) = runs
    assert copy[copy.index("-c") + 1] == "copy" and encode[encode.index("-c:a") + 1] == "aac"
    assert encode_t > copy_t


def test_run_ffmpeg_timeout_is_a_timeout_error(monkeypatch):
    _timeouts(monkeypatch)
    with pytest.raises(downloader.FfmpegTimeout, match="stopped after 5 s"):
        downloader._run_ffmpeg(["-version"], 5)
    assert issubclass(downloader.FfmpegTimeout, downloader.DownloadError)


def test_doctor_capture_times_out_to_empty(monkeypatch):
    seen = _timeouts(monkeypatch)
    assert doctor._capture(["ffmpeg", "-version"]) == ""
    assert seen == [("ffmpeg", doctor.CAPTURE_TIMEOUT_S)]


def test_no_subprocess_call_without_a_timeout():
    """A new subprocess call in src/ must pass timeout= too."""
    import re

    src = Path(downloader.__file__).parent
    found = 0
    for py in src.glob("*.py"):
        text = py.read_text()
        for m in re.finditer(r"subprocess\.(run|Popen|check_output|check_call|call)\(", text):
            found += 1
            depth, i = 1, m.end()
            while depth:
                depth += {"(": 1, ")": -1}.get(text[i], 0)
                i += 1
            assert "timeout=" in text[m.end() : i], f"{py.name}: subprocess.{m.group(1)} without timeout"
        # an aliased import (from subprocess import run) would dodge the pattern above
        assert not re.search(r"from subprocess import", text), f"{py.name}: import subprocess, not names from it"
    assert found  # the pattern still matches the code
