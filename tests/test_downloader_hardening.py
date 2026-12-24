import httpx
import pytest

from stacks import downloader

BODY = bytes(range(256)) * 40
SIGNED = "https://cdn.example.net/book.aaxc?Signature=SECRETSIG&Key-Pair-Id=KP"


def _install(monkeypatch, handler, hook=False):
    calls = []

    def wrapped(request):
        calls.append(request)
        return handler(request, len(calls))

    real = downloader._http_client
    monkeypatch.setattr(
        downloader,
        "_http_client",
        lambda: (
            real(transport=httpx.MockTransport(wrapped))
            if hook
            else httpx.Client(transport=httpx.MockTransport(wrapped), follow_redirects=True)
        ),
    )
    return calls


def test_refused_download_error_omits_the_signed_query(tmp_path, monkeypatch):
    _install(monkeypatch, lambda req, n: httpx.Response(403))
    with pytest.raises(downloader.DownloadError) as ei:
        downloader._stream_to_file(SIGNED, tmp_path / "a", backoff=0)
    msg = str(ei.value)
    assert "403" in msg and "cdn.example.net" in msg
    assert "SECRETSIG" not in msg and "Signature" not in msg
    assert ei.value.__cause__ is None and ei.value.__suppress_context__


def test_retried_server_error_omits_the_signed_query(tmp_path, monkeypatch):
    _install(monkeypatch, lambda req, n: httpx.Response(503))
    with pytest.raises(downloader.DownloadError) as ei:
        downloader._stream_to_file(SIGNED, tmp_path / "a", attempts=2, backoff=0)
    assert "503" in str(ei.value) and "SECRETSIG" not in str(ei.value)


def test_transport_error_omits_the_signed_query(tmp_path, monkeypatch):
    def handler(req, n):
        raise httpx.ConnectError(f"cannot connect to {req.url}", request=req)

    _install(monkeypatch, handler)
    with pytest.raises(downloader.DownloadError) as ei:
        downloader._stream_to_file(SIGNED, tmp_path / "a", attempts=2, backoff=0)
    assert "ConnectError" in str(ei.value) and "SECRETSIG" not in str(ei.value)


def test_empty_download_is_a_failure(tmp_path, monkeypatch):
    _install(monkeypatch, lambda req, n: httpx.Response(200, headers={"content-length": "0"}, content=b""))
    with pytest.raises(downloader.DownloadError, match="empty"):
        downloader._stream_to_file(SIGNED, tmp_path / "a", backoff=0)
    assert not (tmp_path / "a").exists() and not (tmp_path / "a.part").exists()


def test_empty_download_without_length_is_a_failure(tmp_path, monkeypatch):
    _install(monkeypatch, lambda req, n: httpx.Response(200, stream=httpx.ByteStream(b"")))
    with pytest.raises(downloader.DownloadError, match="empty"):
        downloader._stream_to_file(SIGNED, tmp_path / "a", backoff=0)


def _resume_handler(start_override):
    def handler(req, n):
        rng = req.headers.get("range")
        if not rng:  # first or restarted attempt: claim the full length, cut at 4000
            cut = 4000 if n == 1 else len(BODY)
            return httpx.Response(200, headers={"content-length": str(len(BODY))}, stream=httpx.ByteStream(BODY[:cut]))
        start = start_override
        return httpx.Response(
            206,
            headers={
                "content-length": str(len(BODY) - start),
                "content-range": f"bytes {start}-{len(BODY) - 1}/{len(BODY)}",
            },
            stream=httpx.ByteStream(BODY[start:]),
        )

    return handler


def test_resume_at_the_wrong_offset_restarts_from_zero(tmp_path, monkeypatch):
    calls = _install(monkeypatch, _resume_handler(start_override=3000))
    downloader._stream_to_file(SIGNED, tmp_path / "a", backoff=0)
    assert (tmp_path / "a").read_bytes() == BODY
    assert [c.headers.get("range") for c in calls] == [None, "bytes=4000-", None]


def test_resume_with_unparseable_content_range_restarts(tmp_path, monkeypatch):
    def handler(req, n):
        if req.headers.get("range"):
            return httpx.Response(206, headers={"content-range": "garbage"}, stream=httpx.ByteStream(BODY[4000:]))
        cut = 4000 if n == 1 else len(BODY)
        return httpx.Response(200, headers={"content-length": str(len(BODY))}, stream=httpx.ByteStream(BODY[:cut]))

    calls = _install(monkeypatch, handler)
    downloader._stream_to_file(SIGNED, tmp_path / "a", backoff=0)
    assert (tmp_path / "a").read_bytes() == BODY
    assert [c.headers.get("range") for c in calls] == [None, "bytes=4000-", None]


def test_resume_at_the_right_offset_is_kept(tmp_path, monkeypatch):
    calls = _install(monkeypatch, _resume_handler(start_override=4000))
    downloader._stream_to_file(SIGNED, tmp_path / "a", backoff=0)
    assert (tmp_path / "a").read_bytes() == BODY
    assert len(calls) == 2


def test_plain_http_url_is_refused(tmp_path, monkeypatch):
    calls = _install(monkeypatch, lambda req, n: httpx.Response(200, content=BODY))
    with pytest.raises(downloader.DownloadError, match="non-https"):
        downloader._stream_to_file("http://cdn.example.net/a.aaxc", tmp_path / "a", backoff=0)
    assert calls == []


@pytest.mark.parametrize("hook", [True, False], ids=["request-hook", "final-url-check"])
def test_redirect_to_plain_http_is_refused(tmp_path, monkeypatch, hook):
    def handler(req, n):
        if req.url.scheme == "https":
            return httpx.Response(302, headers={"location": "http://cdn.example.net/plain.aaxc"})
        return httpx.Response(200, content=BODY)

    calls = _install(monkeypatch, handler, hook=hook)
    with pytest.raises(downloader.DownloadError, match="non-https"):
        downloader._stream_to_file(SIGNED, tmp_path / "a", backoff=0)
    assert not (tmp_path / "a").exists()
    if hook:  # the hook stops the cleartext request before it is sent
        assert [c.url.scheme for c in calls] == ["https"]


def test_real_client_refuses_http_before_sending():
    seen = []
    with downloader._http_client(transport=httpx.MockTransport(lambda r: seen.append(r) or httpx.Response(200))) as c:
        with pytest.raises(downloader.DownloadError, match=r"non-https URL \(host cdn\.example\.net\)"):
            c.get("http://cdn.example.net/a?Signature=SECRETSIG")
    assert seen == []
