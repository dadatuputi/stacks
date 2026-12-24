"""Exit codes, output escaping, option validation and the other CLI/menu
fixes from review batch D."""

from pathlib import Path

import pytest
from typer.testing import CliRunner

from stacks import api, auth as auth_mod, catalog, cli, config, interactive, organizer, ui
from stacks.downloader import DownloadResult

EVIL = "Evil [/i] [bold]Book\x1b[2J\x9b31m"


@pytest.fixture(autouse=True)
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("STACKS_HOME", str(tmp_path / "h"))
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    return tmp_path


class _Session:
    def __enter__(self):
        return (None, None)

    def __exit__(self, *a):
        return False


def _items():
    return [
        {"asin": "B000000001", "title": "One", "authors": [{"name": "A"}]},
        {"asin": "B000000002", "title": EVIL, "authors": [{"name": EVIL}], "pdf_url": "https://x/p.pdf"},
    ]


def _no_raw_controls(out: str) -> None:
    assert "\x1b" not in out and "\x9b" not in out


# ------------------------------------------------------------------ plain()


def test_plain_escapes_markup_and_strips_controls():
    assert ui.plain("[/i]") == "\\[/i]"
    assert ui.plain("a\x1b[2Jb\x07c\x9bd\x7fe") == "a[2Jbcde"  # "[2J" isn't a tag, so needs no escape
    assert ui.plain("tab\tnew\nline") == "tab\tnew\nline"
    assert ui.plain(Path("/x/[y]")) == "/x/\\[y]"


def test_evil_title_neither_crashes_nor_reaches_output_raw(monkeypatch):
    def fake_many(auth, client, items, dest, on_task_done, **k):
        for i in items:
            on_task_done(
                DownloadResult(
                    asin=i["asin"], title=i["title"], path=None, ok=False, error="ffmpeg: [/red] \x1b[31mboom"
                )
            )

    monkeypatch.setattr(interactive.downloader, "download_many", fake_many)
    with ui.console.capture() as cap:
        run = interactive.run_downloads(
            None, None, _items()[1:], Path("/nowhere"), "high", 1, False, False, False, skip_existing=False
        )
    out = cap.get()
    assert len(run.results) == 1 and not run.results[0].ok and not run.ok
    _no_raw_controls(out)
    assert "[/i]" in out and "[/red]" in out and "1 failed" in out


def test_library_list_shows_metadata_literally(monkeypatch):
    monkeypatch.setattr(catalog, "load_cached_items", _items)
    r = CliRunner().invoke(cli.app, ["library", "list"])
    assert r.exit_code == 0, r.output
    _no_raw_controls(r.output)
    assert "[/i]" in r.output


def test_menu_catch_all_escapes_and_debug_prints_traceback(monkeypatch):
    monkeypatch.setattr(interactive, "banner", lambda: None)
    monkeypatch.setattr(interactive.console, "clear", lambda: None)
    monkeypatch.setattr(auth_mod, "status", lambda profile: {"signed_in": True, "name": EVIL, "locale": "us"})
    picks = iter(["sync", "exit"])
    monkeypatch.setattr(interactive, "_key_select", lambda *a, **k: next(picks))

    def boom(profile):
        raise RuntimeError(EVIL)

    monkeypatch.setattr(interactive, "_menu_sync", boom)
    monkeypatch.setenv("STACKS_DEBUG", "1")
    with ui.console.capture() as cap:
        interactive.run("default")
    out = cap.get()
    _no_raw_controls(out)
    assert "unexpected error: Evil [/i]" in out and "Traceback" in out


# --------------------------------------------------------------- exit codes


def _download_cli(monkeypatch, results, step_failures=()):
    monkeypatch.setattr(catalog, "load_cached_items", _items)
    monkeypatch.setattr(cli, "open_session", lambda profile: _Session())
    got = {}

    def fake(*a, **k):
        got.update(args=a, kw=k)
        return interactive.DownloadRun(list(results), list(step_failures))

    monkeypatch.setattr(interactive, "run_downloads", fake)
    return got


def test_download_exits_nonzero_when_a_download_failed(monkeypatch):
    _download_cli(monkeypatch, [DownloadResult("B000000001", "One", None, False, "boom")])
    assert CliRunner().invoke(cli.app, ["download", "B000000001"]).exit_code == 1


def test_download_exits_zero_when_all_ok(monkeypatch):
    _download_cli(monkeypatch, [DownloadResult("B000000001", "One", Path("x"), True)])
    assert CliRunner().invoke(cli.app, ["download", "B000000001"]).exit_code == 0


def test_pdfs_prints_reasons_and_exits_nonzero(monkeypatch, tmp_path):
    monkeypatch.setattr(catalog, "load_cached_items", _items)
    monkeypatch.setattr(cli, "open_session", lambda profile: _Session())
    monkeypatch.setattr(api, "fetch_companion_pdf", lambda auth, item, dest: (False, "HTTP 403 [x]\x1b[2J"))
    r = CliRunner().invoke(cli.app, ["pdfs", "--out", str(tmp_path / "p")])
    assert r.exit_code == 1
    _no_raw_controls(r.output)
    assert "HTTP 403 [x]" in r.output and "0/1" in r.output and "✓" not in r.output


# ------------------------------------------------------------------ quality


def test_quality_is_an_enum_choice(monkeypatch):
    got = _download_cli(monkeypatch, [])
    r = CliRunner().invoke(cli.app, ["download", "B000000001", "--quality", "NORMAL"])
    assert r.exit_code == 0, r.output
    assert got["args"][4] == "normal"
    assert CliRunner().invoke(cli.app, ["download", "B000000001", "--quality", "ultra"]).exit_code == 2


def test_unknown_quality_in_settings_falls_back():
    config.settings_file().write_text('{"quality": "ultra", "workers": 2}')
    with ui.console.capture() as cap:
        s = config.Settings.load()
    assert s.quality == "high" and s.workers == 2
    assert cap.get() == ""  # load() reports, the caller prints
    assert len(s.warnings) == 1 and "unknown quality 'ultra'" in s.warnings[0]


# ---------------------------------------------------------------- passwords


def test_choose_file_password_requires_matching_entries(monkeypatch):
    answers = iter(["one", "two", "pw", "pw"])  # a mismatch is asked again
    monkeypatch.setattr(auth_mod.getpass, "getpass", lambda prompt="": next(answers))
    assert auth_mod.choose_file_password() == "pw"


class _Ask:
    def __init__(self, value):
        self.value = value

    def ask(self):
        return self.value


@pytest.mark.parametrize("second,ok", [("pw", True), ("pX", False), (None, False)])
def test_menu_new_password_is_confirmed(monkeypatch, second, ok):
    answers = iter(["pw", second])
    monkeypatch.setattr(interactive.questionary, "password", lambda *a, **k: _Ask(next(answers)))
    if ok:
        assert interactive._new_file_password(True) == "pw"
    else:
        with pytest.raises(auth_mod.AuthError):
            interactive._new_file_password(True)
    assert interactive._new_file_password(False) is None


# ------------------------------------------------------- PDFs after download


def test_pdf_step_reports_fetched_missing_and_failed(monkeypatch, tmp_path):
    items = [
        {"asin": "B000000001", "title": "NoPdf"},
        {"asin": "B000000002", "title": "Good", "pdf_url": "u"},
        {"asin": "B000000003", "title": "Bad", "pdf_url": "u"},
    ]

    def fake_many(auth, client, items, dest, on_task_done, **k):
        for i in items:
            on_task_done(DownloadResult(i["asin"], i["title"], tmp_path / f"{i['asin']}.m4b", True))

    monkeypatch.setattr(interactive.downloader, "download_many", fake_many)
    monkeypatch.setattr(
        api,
        "fetch_companion_pdf",
        lambda auth, item, dest: (True, "downloaded") if item["title"] == "Good" else (False, "HTTP 500"),
    )
    with ui.console.capture() as cap:
        interactive.run_downloads(None, None, items, tmp_path, "high", 1, False, False, True, skip_existing=False)
    out = " ".join(cap.get().split())
    assert "1 fetched" in out and "1 book(s) have none" in out and "1 failed" in out and "Bad: HTTP 500" in out


# ------------------------------------------------------- option validation


@pytest.mark.parametrize(
    "args",
    [
        ["enrich", "/does/not/exist"],
        ["organize", "/does/not/exist"],
        ["metadata", "/does/not/exist"],
        ["audit", "/does/not/exist"],
        ["library", "list", "--limit", "-1"],
        ["auth", "import", "/does/not/exist"],
    ],
)
def test_typer_rejects_bad_arguments(args):
    assert CliRunner().invoke(cli.app, args).exit_code == 2


def test_cover_size_is_bounded(tmp_path):
    for size in ("5", "100000"):
        assert CliRunner().invoke(cli.app, ["enrich", str(tmp_path), "--cover-size", size]).exit_code == 2


def test_enrich_rejects_a_file_as_folder(tmp_path):
    f = tmp_path / "x.m4b"
    f.write_bytes(b"")
    assert CliRunner().invoke(cli.app, ["enrich", str(f)]).exit_code == 2


# --------------------------------------------------------------------- ASINs


def test_lowercase_asin_is_upper_cased(monkeypatch):
    got = _download_cli(monkeypatch, [])
    r = CliRunner().invoke(cli.app, ["download", "b000000001"])
    assert r.exit_code == 0, r.output
    assert [i["asin"] for i in got["args"][2]] == ["B000000001"]


def test_unknown_asin_suggests_a_sync(monkeypatch):
    got = _download_cli(monkeypatch, [])
    r = CliRunner().invoke(cli.app, ["download", "B0ZZZZZZZZ"])
    assert r.exit_code == 1 and "args" not in got
    assert "B0ZZZZZZZZ" in r.output and "stacks library sync" in r.output


# -------------------------------------------------------------------- --version


def test_version_flag():
    r = CliRunner().invoke(cli.app, ["--version"])
    assert r.exit_code == 0 and r.output.startswith("stacks ")


# ------------------------------------------------------------ organize default


def test_organize_defaults_to_src_library(monkeypatch, tmp_path):
    src = tmp_path / "src"
    src.mkdir()
    (src / "a.m4b").write_bytes(b"")
    monkeypatch.setattr(catalog, "load_cached_items", _items)
    monkeypatch.setattr(organizer, "file_asin", lambda p: "B000000001")
    got = {}
    monkeypatch.setattr(organizer, "apply_plan", lambda entries, out, *a, **k: got.setdefault("out", out) and [])
    r = CliRunner().invoke(cli.app, ["organize", str(src), "--apply"])
    assert r.exit_code == 0, r.output
    assert got["out"] == src / "Library"
    assert "PATH/Library" in CliRunner().invoke(cli.app, ["organize", "--help"]).output


# ------------------------------------------------------------- render_doctor


def test_render_doctor_lives_in_ui_and_escapes_details():
    from stacks.doctor import Check

    with ui.console.capture() as cap:
        overall = ui.render_doctor([Check("ffmpeg", "fail", "said [/x]\x1b[2J", hint="fix [it]")])
    out = cap.get()
    assert overall == "fail" and "said [/x]" in out and "fix [it]" in out
    _no_raw_controls(out)
