import random
import shutil
import subprocess
from pathlib import Path

import pytest

from stacks import api, downloader

needs_ffmpeg = pytest.mark.skipif(
    not (shutil.which("ffmpeg") and shutil.which("ffprobe")), reason="ffmpeg not installed"
)


def _make(path: Path, channels: int = 1, seconds: int = 10) -> Path:
    subprocess.run(
        [
            "ffmpeg",
            "-y",
            "-loglevel",
            "error",
            "-f",
            "lavfi",
            "-i",
            f"sine=f=440:d={seconds}",
            "-ac",
            str(channels),
            "-c:a",
            "aac",
            "-movflags",
            "+faststart",
            "-f",
            "mp4",
            str(path),
        ],
        check=True,
    )
    return path


def _garble_audio(path: Path) -> Path:
    """Overwrite the audio payload but keep the container intact, like a
    wrong-key decrypt: ffprobe still reads it, decoding doesn't."""
    data = bytearray(path.read_bytes())
    start = data.find(b"mdat") + 8
    rnd = random.Random(1)
    for i in range(start + 100, len(data) - 100):
        data[i] = rnd.randrange(256)
    path.write_bytes(bytes(data))
    return path


@needs_ffmpeg
def test_clean_audio_passes(tmp_path):
    downloader._verify_decodes(_make(tmp_path / "ok.m4b"))


@needs_ffmpeg
def test_garbled_audio_that_still_probes_fails(tmp_path):
    bad = _garble_audio(_make(tmp_path / "bad.m4b"))
    assert downloader._audio_codec(bad) == "aac"  # the container still looks fine
    with pytest.raises(downloader.DownloadError, match="decode"):
        downloader._verify_decodes(bad)


@needs_ffmpeg
def test_more_than_two_channels_fails(tmp_path):
    with pytest.raises(downloader.DownloadError, match="6 channels"):
        downloader._verify_decodes(_make(tmp_path / "six.m4b", channels=6, seconds=2))


@needs_ffmpeg
def test_multichannel_drm_free_book_passes(tmp_path):
    downloader._verify_decodes(_make(tmp_path / "six.m4b", channels=6, seconds=2), codec="MP3")


@needs_ffmpeg
@pytest.mark.parametrize("codec,blames_key", [("AAXC", True), ("AAX_22_64", True), ("MP3", False)])
def test_decode_failure_message_fits_the_format(tmp_path, codec, blames_key):
    bad = _garble_audio(_make(tmp_path / "bad.m4b"))
    with pytest.raises(downloader.DownloadError, match="decode") as ei:
        downloader._verify_decodes(bad, codec=codec)
    assert ("key" in str(ei.value)) is blames_key


@needs_ffmpeg
def test_no_audio_stream_fails(tmp_path):
    f = tmp_path / "v.mp4"
    subprocess.run(
        [
            "ffmpeg",
            "-y",
            "-loglevel",
            "error",
            "-f",
            "lavfi",
            "-i",
            "color=c=black:s=16x16:d=1",
            "-c:v",
            "mpeg4",
            "-f",
            "mp4",
            str(f),
        ],
        check=True,
    )
    with pytest.raises(downloader.DownloadError, match="no readable audio"):
        downloader._verify_decodes(f)


@needs_ffmpeg
def test_download_one_rejects_an_undecodable_result(tmp_path, monkeypatch):
    src = _garble_audio(_make(tmp_path / "src.m4a"))
    monkeypatch.setattr(
        api,
        "resolve_download",
        lambda *a, **k: api.DownloadTarget(
            asin="B000000001", url="https://x.invalid/a", codec="AAXC", key="0" * 32, iv="0" * 32
        ),
    )
    monkeypatch.setattr(
        downloader, "_stream_to_file", lambda url, dest, on_progress=None, cancel=None: shutil.copy(src, dest)
    )
    out = tmp_path / "out"
    r = downloader.download_one(
        None, None, {"asin": "B000000001", "title": "T", "authors": [{"name": "A"}]}, out, fix_chapters=False
    )
    assert not r.ok and "decode" in r.error
    assert list(out.iterdir()) == []  # nothing under the final name, scratch cleaned


@pytest.mark.parametrize(
    "codec, extra",
    [
        ("AAXC", ["-audible_key", "a" * 32, "-audible_iv", "b" * 32]),
        ("AAX", ["-activation_bytes", "1a2b3c4d"]),
    ],
)
def test_encrypted_input_args(tmp_path, monkeypatch, codec, extra):
    seen = []
    monkeypatch.setattr(downloader, "_run_ffmpeg", lambda args, timeout: seen.append(args))
    monkeypatch.chdir(tmp_path)
    target = api.DownloadTarget(
        asin="B000000001", url="https://x", codec=codec, key="a" * 32, iv="b" * 32, activation_bytes="1a2b3c4d"
    )
    downloader._decrypt_and_remux(target, Path("-raw.aaxc"), Path("out.m4b"))
    (args,) = seen
    i = args.index("-i")
    assert args[:i] == [*extra, "-protocol_whitelist", "file", "-f", "mov"]
    assert args[i + 1] == str(tmp_path / "-raw.aaxc")  # absolute: never read as an option
    assert args[-1] == str(tmp_path / "out.m4b")


@needs_ffmpeg
def test_every_ffmpeg_input_is_whitelisted(tmp_path, monkeypatch):
    seen = []
    real = downloader._run_ffmpeg
    monkeypatch.setattr(downloader, "_run_ffmpeg", lambda args, timeout: (seen.append(args), real(args, timeout))[1])
    raw = _make(tmp_path / "raw.mp3", seconds=1)
    downloader._decrypt_and_remux(
        api.DownloadTarget(asin="B000000001", url="https://x", codec="MP3"), raw, tmp_path / "o.m4b"
    )
    assert downloader._inject_chapters(
        tmp_path / "o.m4b", {"chapter_info": {"chapters": [{"title": "One", "start_offset_ms": 0, "length_ms": 500}]}}
    )
    assert len(seen) >= 2
    for args in seen:
        prev = -1
        for i, a in enumerate(args):
            if a == "-i":
                assert "-protocol_whitelist" in args[prev + 1 : i]  # each input gets its own
                assert Path(args[i + 1]).is_absolute()
                prev = i
