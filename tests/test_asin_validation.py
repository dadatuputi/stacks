import json
import types

import pytest

from stacks import api, config, downloader
from stacks.utils import valid_asin

GOOD = "B06Y4G67WB"
HOSTILE = ["../../etc/x", "B06Y4G67W", "B06Y4G67WB\n", "b06y4g67wb", "B06Y4G67W/", "", None, 1234567890]


@pytest.fixture
def stacks_home(tmp_path, monkeypatch):
    monkeypatch.setenv("STACKS_HOME", str(tmp_path / "h"))
    monkeypatch.setattr(api.time, "sleep", lambda s: None)
    return tmp_path / "h"


@pytest.mark.parametrize("value", HOSTILE)
def test_valid_asin_rejects(value):
    assert not valid_asin(value)


@pytest.mark.parametrize("value", [GOOD, "0553293354"])
def test_valid_asin_accepts(value):
    assert valid_asin(value)


class _Client:
    def __init__(self, items):
        self.items = items

    def get(self, path, **params):
        if params.get("num_results") == 1:
            return {"items": []}
        return {"items": self.items}


def test_fetch_library_drops_invalid_asins(stacks_home):
    items = [{"asin": GOOD, "title": "ok"}, {"asin": "../x", "title": "bad"}, {"title": "no asin"}, "junk"]
    out = api.fetch_library(_Client(items), refresh=True)
    assert [i["asin"] for i in out] == [GOOD]


def test_cached_library_drops_invalid_asins(stacks_home):
    config.library_cache_file().write_text(json.dumps({"items": [{"asin": GOOD}, {"asin": "../../x"}, 5]}))
    out = api.fetch_library(_Client([]))
    assert [i["asin"] for i in out] == [GOOD]


def test_download_one_refuses_an_invalid_asin(tmp_path, monkeypatch):
    monkeypatch.setattr(api, "resolve_download", lambda *a, **k: pytest.fail("must not reach the network"))
    r = downloader.download_one(None, None, {"asin": "../evil", "title": "x"}, tmp_path / "out")
    assert not r.ok and "invalid ASIN" in r.error
    assert not (tmp_path / "out").exists()


def test_companion_pdf_refuses_an_invalid_asin(tmp_path, monkeypatch):
    monkeypatch.setattr(api.httpx, "Client", lambda **kw: pytest.fail("must not reach the network"))
    auth = types.SimpleNamespace(locale=types.SimpleNamespace(domain="com"), website_cookies={"a": "b"})
    ok, why = api.fetch_companion_pdf(
        auth, {"asin": "x/../y", "pdf_url": "https://cdn.example.net/a.pdf"}, tmp_path / "a.pdf"
    )
    assert not ok and "invalid ASIN" in why


def test_license_and_chapter_requests_refuse_an_invalid_asin():
    with pytest.raises(api.ApiError, match="invalid ASIN"):
        api.get_license(None, "../x")
    with pytest.raises(api.ApiError, match="invalid ASIN"):
        api.fetch_chapters(None, "../x", cache={})
