import json
import subprocess
from pathlib import Path

import httpx

import pytest

from stacks import absmeta, api, audit, catalog, config, doctor, organizer
from stacks.utils import strip_html


# --- text -----------------------------------------------------------------

@pytest.mark.parametrize("raw, expected", [
    ("Tom &amp;amp; Jerry &lt;p&gt;chase&lt;/p&gt;", "Tom & Jerry chase"),
    ("Proves that a &lt; b and c &gt; d always.", "Proves that a < b and c > d always."),
    ("<p>One</p><p>Two</p>", "One\nTwo"),
    ("Arrows &lt;&lt; and &gt;&gt; stay", "Arrows << and >> stay"),
    ('<a href="x">link</a> text<br/>next', "link text\nnext"),
])
def test_strip_html(raw, expected):
    assert strip_html(raw) == expected


def test_absmeta_description_keeps_comparisons():
    meta = absmeta.build_metadata({"asin": "B1", "title": "T", "publisher_summary": "a &lt; b and c &gt; d"})
    assert meta["description"] == "a < b and c > d"


# --- catalog search ---------------------------------------------------------

DUNES = [
    {"asin": "B3", "title": "Dune Messiah", "authors": [{"name": "Frank Herbert"}]},
    {"asin": "B1", "title": "Children of Dune", "authors": [{"name": "Frank Herbert"}]},
    {"asin": "B2", "title": "Dune", "authors": [{"name": "Frank Herbert"}]},
    {"asin": "B4", "title": "Something", "series": [{"title": "Dune Saga"}], "authors": [{"name": "X"}]},
]


def test_search_ranks_exact_then_prefix_then_contains():
    assert [i["asin"] for i in catalog.search_items(DUNES, "dune")] == ["B2", "B3", "B1", "B4"]


# --- missing ffprobe --------------------------------------------------------

def test_missing_ffprobe_does_not_crash(monkeypatch, tmp_path):
    def boom(*a, **k):
        raise FileNotFoundError(2, "No such file or directory", "ffprobe")

    monkeypatch.setattr(subprocess, "run", boom)
    f = tmp_path / "x.m4b"
    f.write_bytes(b"x")
    assert "ffprobe unavailable" in audit.inspect(f)["error"]


# --- library cache ----------------------------------------------------------

class _FakeClient:
    def __init__(self, fail_groups=(), bad_groups=(), flaky=None):
        self.fail_groups, self.bad_groups, self.flaky = set(fail_groups), set(bad_groups), dict(flaky or {})

    def get(self, path, **params):
        g = params.get("response_groups", "")
        self.calls = getattr(self, "calls", []) + [params]
        if params.get("num_results") != 1 and set(g.split(", ")) & self.bad_groups:
            from audible.exceptions import BadRequest
            raise BadRequest(httpx.Response(400), {"message": "bad group"})
        if params.get("num_results") == 1:
            if g in self.bad_groups:
                from audible.exceptions import BadRequest
                raise BadRequest(httpx.Response(400), {"message": f"bad group {g}"})
            if self.flaky.get(g, 0) > 0:
                self.flaky[g] -= 1
                raise RuntimeError("429")
            return {"items": []}
        return {"items": [{"asin": "B000000001", "title": "One"}]}


@pytest.fixture
def stacks_home(tmp_path, monkeypatch):
    monkeypatch.setenv("STACKS_HOME", str(tmp_path))
    monkeypatch.setattr(api.time, "sleep", lambda s: None)
    return tmp_path


def test_damaged_cache_is_refetched_and_written_atomically(stacks_home):
    cache = config.library_cache_file()
    cache.write_text('{"items": [{"asin": "B000000001"')  # truncated by an interrupted sync
    items = api.fetch_library(_FakeClient())
    assert [i["asin"] for i in items] == ["B000000001"]
    assert json.loads(cache.read_text())["items"][0]["asin"] == "B000000001"
    assert [p.name for p in cache.parent.iterdir() if p.name.endswith(".tmp")] == []


def test_sync_asks_for_the_fixed_groups_in_one_request(stacks_home):
    client = _FakeClient()
    api.fetch_library(client, refresh=True)
    (call,) = client.calls
    assert call["response_groups"] == ", ".join(api.LIBRARY_GROUPS)
    assert json.loads(config.library_cache_file().read_text())["response_groups"] == api.LIBRARY_GROUPS


def test_sync_asks_for_no_account_only_group():
    for group in ("order_details", "price", "customer_rights", "listening_status", "provided_review",
                  "percent_complete", "is_finished"):
        assert group not in api.LIBRARY_GROUPS


def test_sync_falls_back_to_probing_only_on_a_400(stacks_home):
    client = _FakeClient(bad_groups={"badge_types"})
    items = api.fetch_library(client, refresh=True)
    assert [i["asin"] for i in items] == ["B000000001"]
    full = [c for c in client.calls if c.get("num_results") != 1]
    probes = [c for c in client.calls if c.get("num_results") == 1]
    assert len(full) == 2 and len(probes) == len(api.LIBRARY_GROUPS)
    assert "badge_types" not in full[-1]["response_groups"].split(", ")
    assert "badge_types" not in json.loads(config.library_cache_file().read_text())["response_groups"]


def test_sync_error_other_than_400_is_not_probed(stacks_home):
    class Down(_FakeClient):
        def get(self, path, **params):
            self.calls = getattr(self, "calls", []) + [params]
            raise RuntimeError("503")

    client = Down()
    with pytest.raises(RuntimeError, match="503"):
        api.fetch_library(client, refresh=True)
    assert len(client.calls) == 1


def test_probe_groups_drops_only_rejected_names(stacks_home):
    client = _FakeClient(bad_groups={"nope"}, flaky={"series": 2})
    assert api.probe_groups(client, ["series", "nope", "media"]) == ["series", "media"]


def test_probe_groups_raises_on_persistent_failure(stacks_home):
    with pytest.raises(RuntimeError):
        api.probe_groups(_FakeClient(flaky={"series": 5}), ["series"])


# --- doctor -----------------------------------------------------------------

def test_doctor_fails_when_missing_dir_cannot_be_created(tmp_path, monkeypatch):
    volumes = tmp_path / "Volumes"
    volumes.mkdir()
    real_tmp = doctor.tempfile.TemporaryFile

    def temporary_file(*a, dir=None, **k):
        if Path(dir) == volumes:
            raise PermissionError(13, "Permission denied")
        return real_tmp(*a, dir=dir, **k)

    monkeypatch.setattr(doctor.tempfile, "TemporaryFile", temporary_file)
    c = doctor.check_download_dir(str(volumes / "Drive" / "Audiobooks"))
    assert c.status == "fail" and "can't be created" in c.detail

    ok = doctor.check_download_dir(str(tmp_path / "fresh" / "Audiobooks"))
    assert ok.status in ("ok", "warn")


# --- organizer / metadata -----------------------------------------------------

def _book(path, asin):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"x")
    return path


ITEM_A = {"asin": "B00000000A", "title": "Dune", "authors": [{"name": "Frank Herbert"}], "narrators": [{"name": "Scott Brick"}]}
ITEM_B = {"asin": "B00000000B", "title": "Dune", "authors": [{"name": "Frank Herbert"}], "narrators": [{"name": "Full Cast"}]}


def test_apply_plan_does_not_overwrite_another_editions_folder(tmp_path, monkeypatch):
    lib = tmp_path / "lib"
    existing = _book(lib / "Frank Herbert" / "Frank Herbert - Dune" / "Frank Herbert - Dune.m4b", "A")
    absmeta.write_sidecars(existing.parent, ITEM_A)
    monkeypatch.setattr(organizer, "file_asin", lambda p: "B00000000A" if p == existing else "B00000000B")

    incoming = _book(tmp_path / "in" / "new.m4b", "B")
    entries = organizer.plan({ITEM_B["asin"]: ITEM_B}, {incoming: ITEM_B["asin"]}, {})
    organizer.apply_plan(entries, lib, None, write_cover=False, copy=False)

    assert json.loads((existing.parent / "audible.json").read_text())["asin"] == "B00000000A"
    moved = lib / "Frank Herbert" / "Frank Herbert - Dune [B00000000B]" / "Frank Herbert - Dune [B00000000B].m4b"
    assert moved.exists() and not incoming.exists()


def test_sidecar_targets_skip_folders_with_several_books(tmp_path, monkeypatch):
    asins = {}
    flat = tmp_path / "Audiobooks"
    for name, asin in [("a.m4b", "B00000000A"), ("b.m4b", "B00000000B")]:
        asins[_book(flat / name, asin)] = asin
    one = _book(flat / "Author" / "Book" / "Book.m4b", "B00000000A")
    asins[one] = "B00000000A"
    stray = _book(flat / "stray.m4b", None)
    asins[stray] = None
    monkeypatch.setattr(organizer, "file_asin", lambda p: asins.get(p))

    targets, unmatched, mixed = organizer.sidecar_targets(flat, {"B00000000A": ITEM_A, "B00000000B": ITEM_B})
    assert targets == [(one.parent, ITEM_A)]
    assert unmatched == [stray]
    assert mixed == [flat]


def test_sync_fallback_warns_once_naming_the_dropped_groups(stacks_home):
    warnings = []
    api.fetch_library(_FakeClient(bad_groups={"badge_types", "reviews"}), refresh=True, warn_cb=warnings.append)
    (message,) = warnings
    assert "badge_types, reviews" in message
    assert all(g not in message for g in api.LIBRARY_GROUPS if g not in ("badge_types", "reviews"))


def test_sync_without_a_refused_group_does_not_warn(stacks_home):
    warnings = []
    api.fetch_library(_FakeClient(), refresh=True, warn_cb=warnings.append)
    assert warnings == []
