import httpx
import pytest

from stacks import downloader

BODY = bytes(range(256)) * 40  # 10,240 bytes


def _install(monkeypatch, handler):
    calls = []

    def wrapped(request):
        calls.append(request)
        return handler(request, len(calls))

    monkeypatch.setattr(
        downloader,
        "_http_client",
        lambda: httpx.Client(transport=httpx.MockTransport(wrapped), follow_redirects=True),
    )
    return calls


def _range_start(request):
    rng = request.headers.get("range")
    return int(rng.split("=")[1].rstrip("-")) if rng else 0


def _serve(request, cut_at=None):
    """Serve BODY honouring Range; claim the full length but stop at cut_at."""
    start = _range_start(request)
    end = len(BODY) if cut_at is None else cut_at
    headers = {"content-length": str(len(BODY) - start)}
    status = 200
    if start:
        status = 206
        headers["content-range"] = f"bytes {start}-{len(BODY) - 1}/{len(BODY)}"
    return httpx.Response(status, headers=headers, stream=httpx.ByteStream(BODY[start:end]))


def test_plain_download(tmp_path, monkeypatch):
    calls = _install(monkeypatch, lambda req, n: _serve(req))
    seen = []
    downloader._stream_to_file(
        "https://x.invalid/a", tmp_path / "a.aaxc", on_progress=lambda d, t: seen.append((d, t)), backoff=0
    )
    assert (tmp_path / "a.aaxc").read_bytes() == BODY
    assert seen[-1] == (len(BODY), len(BODY))
    assert len(calls) == 1
    assert calls[0].headers["user-agent"] == downloader.AUDIBLE_UA
    assert not (tmp_path / "a.aaxc.part").exists()


def test_truncated_stream_resumes_with_range(tmp_path, monkeypatch):
    calls = _install(monkeypatch, lambda req, n: _serve(req, cut_at=4000 if n == 1 else None))
    downloader._stream_to_file("https://x.invalid/a", tmp_path / "a.aaxc", backoff=0)
    assert (tmp_path / "a.aaxc").read_bytes() == BODY
    assert [c.headers.get("range") for c in calls] == [None, "bytes=4000-"]


def test_server_ignoring_range_restarts_cleanly(tmp_path, monkeypatch):
    def handler(req, n):
        if n == 1:
            return _serve(req, cut_at=4000)
        # 200 with the whole body, ignoring Range
        return httpx.Response(200, headers={"content-length": str(len(BODY))}, stream=httpx.ByteStream(BODY))

    _install(monkeypatch, handler)
    downloader._stream_to_file("https://x.invalid/a", tmp_path / "a.aaxc", backoff=0)
    assert (tmp_path / "a.aaxc").read_bytes() == BODY


def test_persistent_truncation_fails_instead_of_keeping_a_short_file(tmp_path, monkeypatch):
    _install(monkeypatch, lambda req, n: _serve(req, cut_at=_range_start(req) + 100))
    with pytest.raises(downloader.DownloadError, match="after 3 attempts"):
        downloader._stream_to_file("https://x.invalid/a", tmp_path / "a.aaxc", attempts=3, backoff=0)
    assert not (tmp_path / "a.aaxc").exists()
    assert not (tmp_path / "a.aaxc.part").exists()


def test_server_error_is_retried(tmp_path, monkeypatch):
    calls = _install(monkeypatch, lambda req, n: httpx.Response(503) if n == 1 else _serve(req))
    downloader._stream_to_file("https://x.invalid/a", tmp_path / "a.aaxc", backoff=0)
    assert (tmp_path / "a.aaxc").read_bytes() == BODY
    assert len(calls) == 2


def test_client_error_is_not_retried(tmp_path, monkeypatch):
    calls = _install(monkeypatch, lambda req, n: httpx.Response(403))
    with pytest.raises(downloader.DownloadError, match="HTTP 403"):
        downloader._stream_to_file("https://x.invalid/a", tmp_path / "a.aaxc", backoff=0)
    assert len(calls) == 1


def test_connection_error_is_retried(tmp_path, monkeypatch):
    def handler(req, n):
        if n == 1:
            raise httpx.ConnectError("boom", request=req)
        return _serve(req)

    _install(monkeypatch, handler)
    downloader._stream_to_file("https://x.invalid/a", tmp_path / "a.aaxc", backoff=0)
    assert (tmp_path / "a.aaxc").read_bytes() == BODY


def test_more_bytes_than_announced_fails_and_cleans_up(tmp_path, monkeypatch):
    _install(
        monkeypatch, lambda req, n: httpx.Response(200, headers={"content-length": "10"}, stream=httpx.ByteStream(BODY))
    )
    with pytest.raises(downloader.DownloadError, match="more than"):
        downloader._stream_to_file("https://x.invalid/a", tmp_path / "a.aaxc", backoff=0)
    assert not (tmp_path / "a.aaxc.part").exists()


def test_no_content_length_accepts_what_arrives(tmp_path, monkeypatch):
    calls = _install(monkeypatch, lambda req, n: httpx.Response(200, stream=httpx.ByteStream(BODY)))
    downloader._stream_to_file("https://x.invalid/a", tmp_path / "a.aaxc", backoff=0)
    assert (tmp_path / "a.aaxc").read_bytes() == BODY
    assert calls[0].headers["accept-encoding"] == "identity"
