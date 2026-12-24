"""Exit status of `stacks download` for follow-up-step failures and unmatched
names, literal output of values ending in a backslash, settings.json
validation, the sanitized crash handler, and auth.py's escaped values."""

import sys

import pytest
from typer.testing import CliRunner

from stacks import api, auth as auth_mod, catalog, cli, config, doctor, interactive, organizer, tagger, ui
from stacks.downloader import DownloadResult


class _Session:
    def __enter__(self):
        return (None, None)

    def __exit__(self, *a):
        return False


ITEMS = [
    {"asin": "B000000001", "title": "One", "authors": [{"name": "A"}], "pdf_url": "u"},
    {"asin": "B000000002", "title": "Two", "authors": [{"name": "B"}]},
    {"asin": "B000000003", "title": "Twofold", "authors": [{"name": "C"}]},
    {"asin": "B000000004", "title": "Twofer", "authors": [{"name": "D"}]},
]


def _cli_with_real_run_downloads(monkeypatch, tmp_path):
    """Drive `stacks download` through the real run_downloads, with the
    network and ffmpeg parts faked: every download succeeds."""
    monkeypatch.setattr(catalog, "load_cached_items", lambda: ITEMS)
    monkeypatch.setattr(cli, "open_session", lambda profile: _Session())
    monkeypatch.setattr(config, "pdf_cache_dir", lambda: tmp_path / "pdfs")
    monkeypatch.setattr(interactive, "pdf_cache_dir", lambda: tmp_path / "pdfs")

    def fake_many(auth, client, items, dest, on_task_done, **k):
        for i in items:
            p = dest / f"{i['asin']}.m4b"
            p.write_bytes(b"")
            on_task_done(DownloadResult(i["asin"], i["title"], p, True))

    monkeypatch.setattr(interactive.downloader, "download_many", fake_many)
    monkeypatch.setattr(tagger, "stamp", lambda *a, **k: ["title"])
    monkeypatch.setattr(api, "fetch_companion_pdf", lambda auth, item, dest: (True, "downloaded"))
    return ["download", "--out", str(tmp_path / "dl"), "--no-organize"]


def _run(args):
    r = CliRunner().invoke(cli.app, args)
    return r, " ".join(r.output.split())


# ------------------------------------------------------------- exit status


def test_download_all_steps_ok_exits_zero(monkeypatch, tmp_path):
    base = _cli_with_real_run_downloads(monkeypatch, tmp_path)
    r, _ = _run([*base, "B000000001"])
    assert r.exit_code == 0, r.output


def test_failed_tag_stamp_exits_one(monkeypatch, tmp_path):
    base = _cli_with_real_run_downloads(monkeypatch, tmp_path)

    def bad_stamp(*a, **k):
        raise OSError("read-only file system")

    monkeypatch.setattr(tagger, "stamp", bad_stamp)
    r, out = _run([*base, "B000000001"])
    assert r.exit_code == 1, r.output
    assert "1 failed" in out and "One: read-only file system" in out


def test_failed_pdf_exits_one(monkeypatch, tmp_path):
    base = _cli_with_real_run_downloads(monkeypatch, tmp_path)
    monkeypatch.setattr(api, "fetch_companion_pdf", lambda auth, item, dest: (False, "HTTP 403"))
    r, out = _run([*base, "B000000001"])
    assert r.exit_code == 1, r.output
    assert "One: HTTP 403" in out


def test_failed_organize_exits_one(monkeypatch, tmp_path):
    base = _cli_with_real_run_downloads(monkeypatch, tmp_path)

    def bad_apply(*a, **k):
        raise PermissionError("no write access")

    monkeypatch.setattr(organizer, "apply_plan", bad_apply)
    r, out = _run([a for a in base if a != "--no-organize"] + ["--organize", "B000000001"])
    assert r.exit_code == 1, r.output
    assert "organizing failed: no write access" in out


def test_run_downloads_reports_step_failures(monkeypatch, tmp_path):
    _cli_with_real_run_downloads(monkeypatch, tmp_path)
    monkeypatch.setattr(api, "fetch_companion_pdf", lambda auth, item, dest: (False, "HTTP 500"))
    (tmp_path / "dl").mkdir()
    run = interactive.run_downloads(
        None, None, ITEMS[:1], tmp_path / "dl", "high", 1, False, False, True, skip_existing=False
    )
    assert all(r.ok for r in run.results) and not run.ok
    assert run.step_failures == ["PDF for One: HTTP 500"]


@pytest.mark.parametrize(
    "names",
    [
        ["B000000001", "no such book"],  # a search term that matches nothing
        ["B000000001", "B0ZZZZZZZZ"],  # an ASIN not in the library
        ["B000000001", "Tw"],  # several titles, none exact
    ],
)
def test_unmatched_name_exits_one_after_downloading_the_rest(monkeypatch, tmp_path, names):
    base = _cli_with_real_run_downloads(monkeypatch, tmp_path)
    r, out = _run(base + names)
    assert r.exit_code == 1, r.output
    assert (tmp_path / "dl" / "B000000001.m4b").exists()  # the found book was still processed
    assert "nothing downloaded for 1 of the ASINs/search terms" in out


# ------------------------------------------------------ trailing backslash


def test_trailing_backslash_prints_once_in_tables_and_lines(monkeypatch, tmp_path):
    item = {"asin": "B000000009", "title": "Ends in \\", "authors": [{"name": "Back\\"}]}
    monkeypatch.setattr(catalog, "load_cached_items", lambda: [item])
    r = CliRunner().invoke(cli.app, ["library", "list"])
    assert r.exit_code == 0
    assert "Ends in \\ " in r.output and "\\\\" not in r.output

    with ui.console.capture() as cap:
        ui.console.print(ui.detail_line("x\\", "why\\"))
        ui.warn(ui.plain("w\\"))
        ui.info(ui.plain("i\\"))
        ui.error(ui.plain("e\\"))
    out = cap.get()
    assert "x\\: why\\\n" in out and "w\\\n" in out and "i\\\n" in out and "e\\\n" in out
    assert "\\\\" not in out


def test_detail_lines_and_cells_drop_controls():
    with ui.console.capture() as cap:
        ui.console.print(ui.detail_line("[/i]\x1b[2J", "\x9b31m[b]"))
    out = cap.get()
    assert "\x1b" not in out and "\x9b" not in out and "[/i][2J: 31m[b]" in out


# ---------------------------------------------------------------- settings


@pytest.mark.parametrize(
    "text, field",
    [
        ('["not", "an", "object"]', None),
        ('"just a string"', None),
        ('{"workers": "4"}', "workers"),
        ('{"workers": true}', "workers"),
        ('{"workers": 0}', "workers"),
        ('{"workers": -2}', "workers"),
        ('{"workers": 2.5}', "workers"),
        ('{"download_dir": 5}', "download_dir"),
        ('{"download_dir": null}', "download_dir"),
        ('{"auto_enrich": 1}', "auto_enrich"),
        ("not json", None),
    ],
)
def test_bad_settings_warn_and_fall_back(text, field):
    config.settings_file().write_text(text)
    with ui.console.capture() as cap:
        s = config.Settings.load()
    assert cap.get() == ""
    assert s.warnings and all(w.startswith("settings.json: ") for w in s.warnings)
    if field:
        assert field in s.warnings[0]
    defaults = config.Settings()
    assert (s.workers, s.download_dir, s.auto_enrich) == (defaults.workers, defaults.download_dir, defaults.auto_enrich)


def test_good_settings_load_without_warnings():
    # cover_size and locale were settings once; nothing read them, and an
    # old settings.json that still has them loads without a warning
    config.settings_file().write_text(
        '{"workers": 2, "download_dir": "/x", "auto_enrich": false, "unknown": 1, "cover_size": 500, "locale": "uk"}'
    )
    s = config.Settings.load()
    assert (s.workers, s.download_dir, s.auto_enrich, s.warnings) == (2, "/x", False, [])


def test_download_prints_settings_warnings(monkeypatch, tmp_path):
    base = _cli_with_real_run_downloads(monkeypatch, tmp_path)
    config.settings_file().write_text('{"workers": "lots"}')
    r, out = _run([*base, "B000000001"])
    assert r.exit_code == 0, r.output
    assert "workers should be int, not 'lots'; using 4" in out


def test_doctor_reports_settings_problems():
    assert doctor.check_settings([]).status == "ok"
    c = doctor.check_settings(["settings.json: workers should be int"])
    assert c.status == "warn" and "workers" in c.detail


# ------------------------------------------------------------ crash handler


EVIL = "boom [/i]\x1b[2J\nsecond line"


def _crash(monkeypatch, exc):
    def boom(*a, **k):
        raise exc

    monkeypatch.setattr(catalog, "load_cached_items", boom)
    monkeypatch.setattr(sys, "argv", ["stacks", "library", "list"])


def test_unexpected_error_is_one_sanitized_line(monkeypatch):
    _crash(monkeypatch, RuntimeError(EVIL))
    with ui.console.capture() as cap, pytest.raises(SystemExit) as ex:
        cli.main()
    out = cap.get()
    assert ex.value.code == 1
    assert "\x1b" not in out and "Traceback" not in out
    assert "unexpected error: RuntimeError: boom [/i][2J second line" in out
    assert "STACKS_DEBUG=1" in out


def test_unexpected_error_traceback_only_with_debug(monkeypatch):
    _crash(monkeypatch, RuntimeError(EVIL))
    monkeypatch.setenv("STACKS_DEBUG", "1")
    with ui.console.capture() as cap, pytest.raises(SystemExit) as ex:
        cli.main()
    out = cap.get()
    assert ex.value.code == 1
    assert "Traceback" in out and "\x1b" not in out


def test_auth_error_is_still_a_plain_message(monkeypatch):
    _crash(monkeypatch, auth_mod.AuthError("wrong password [x]"))
    with ui.console.capture() as cap, pytest.raises(SystemExit) as ex:
        cli.main()
    out = cap.get()
    assert ex.value.code == 1 and "wrong password [x]" in out and "unexpected" not in out


def test_typer_pretty_exceptions_are_off():
    assert cli.app.pretty_exceptions_enable is False


# -------------------------------------------------------------------- auth


class _Ask:
    def __init__(self, value):
        self.value = value

    def ask(self):
        return self.value


def test_captcha_url_is_shown_literally(monkeypatch):
    monkeypatch.setattr(auth_mod, "_prompt_code", lambda message: "abc")
    with ui.console.capture() as cap:
        assert auth_mod._captcha_callback("https://x/c?a=[b]\x1b[2J") == "abc"
    out = cap.get()
    assert "https://x/c?a=[b][2J" in out and "\x1b" not in out


def test_login_success_line_shows_path_literally(monkeypatch, tmp_path):
    monkeypatch.setenv("STACKS_HOME", str(tmp_path / "h[b]x"))
    monkeypatch.setattr(auth_mod.questionary, "text", lambda *a, **k: _Ask("me@example.com"))
    monkeypatch.setattr(auth_mod.questionary, "confirm", lambda *a, **k: _Ask(False))
    monkeypatch.setattr(auth_mod.getpass, "getpass", lambda prompt="": "pw")
    monkeypatch.setattr(auth_mod.audible.Authenticator, "from_login", classmethod(lambda cls, *a, **k: object()))
    monkeypatch.setattr(auth_mod, "_save", lambda auth, dest, password: None)
    with auth_mod.console.capture() as cap, ui.console.capture():
        auth_mod.login("p", locale="us")
    assert "h[b]x/auth-p.json" in "".join(cap.get().split())  # joined: the line may wrap


# ------------------------------------------- after merging PRs 20-22 (main)


def _fake_apply_log(lines):
    def apply_plan(entries, out, pdf_dir, write_cover, copy, force=False, replace=False):
        return list(lines)

    return apply_plan


def test_failures_are_only_error_lines():
    log = [
        f"{organizer.SKIPPED}/x/a.m4b",
        f"{organizer.KEPT}/y/metadata.json: edited",
        "Author/Book/b.m4b",
        f"{organizer.FAILED}/z: couldn't write",
    ]
    assert organizer.failures(log) == [log[3]]


def test_post_download_organize_error_line_is_a_step_failure(monkeypatch, tmp_path):
    _cli_with_real_run_downloads(monkeypatch, tmp_path)
    monkeypatch.setattr(
        organizer,
        "apply_plan",
        _fake_apply_log(
            [
                f"{organizer.SKIPPED}/lib/[b]x.m4b",
                f"{organizer.KEPT}/lib/A/metadata.json: edited",
                f"{organizer.FAILED}/lib/A [/i]: couldn't write metadata.json/audible.json (disk full)",
            ]
        ),
    )
    (tmp_path / "dl").mkdir()
    with ui.console.capture() as cap:
        run = interactive.run_downloads(
            None, None, ITEMS[:1], tmp_path / "dl", "high", 1, False, True, False, skip_existing=False
        )
    out = cap.get()
    assert not run.ok
    assert run.step_failures == ["organizing: ERROR /lib/A [/i]: couldn't write metadata.json/audible.json (disk full)"]
    assert "/lib/[b]x.m4b" in out and "/lib/A [/i]" in out  # printed literally, not as markup


def test_post_download_organize_skip_and_kept_are_only_warnings(monkeypatch, tmp_path):
    _cli_with_real_run_downloads(monkeypatch, tmp_path)
    monkeypatch.setattr(
        organizer,
        "apply_plan",
        _fake_apply_log([f"{organizer.SKIPPED}/lib/x.m4b", f"{organizer.KEPT}/lib/A/metadata.json: edited"]),
    )
    (tmp_path / "dl").mkdir()
    run = interactive.run_downloads(
        None, None, ITEMS[:1], tmp_path / "dl", "high", 1, False, True, False, skip_existing=False
    )
    assert run.ok and run.step_failures == []


def test_post_download_stamps_fresh_with_force_and_existing_without(monkeypatch, tmp_path):
    _cli_with_real_run_downloads(monkeypatch, tmp_path)

    def fake_many(auth, client, items, dest, on_task_done, **k):
        for n, i in enumerate(items):
            p = dest / f"{i['asin']}.m4b"
            p.write_bytes(b"")
            on_task_done(DownloadResult(i["asin"], i["title"], p, True, existing=bool(n)))

    monkeypatch.setattr(interactive.downloader, "download_many", fake_many)
    seen = {}
    monkeypatch.setattr(tagger, "stamp", lambda path, item, opts: seen.__setitem__(item["asin"], opts.force) or [])
    (tmp_path / "dl").mkdir()
    run = interactive.run_downloads(
        None, None, ITEMS[:2], tmp_path / "dl", "high", 1, True, False, False, skip_existing=False
    )
    assert run.ok and seen == {"B000000001": True, "B000000002": False}


def test_cli_organize_apply_exits_one_on_an_error_line(monkeypatch, tmp_path):
    monkeypatch.setattr(catalog, "load_cached_items", lambda: ITEMS)
    inbox = tmp_path / "in"
    inbox.mkdir()
    (inbox / "One_B000000001.m4b").write_bytes(b"x")
    monkeypatch.setattr(
        organizer,
        "apply_plan",
        _fake_apply_log([f"{organizer.FAILED}/lib/[red]A: couldn't write metadata.json/audible.json (disk full)"]),
    )
    r, out = _run(["organize", str(inbox), "--apply"])
    assert r.exit_code == 1, r.output
    assert "ERROR /lib/[red]A: couldn't write" in out

    monkeypatch.setattr(organizer, "apply_plan", _fake_apply_log([f"{organizer.KEPT}/lib/[red]A/metadata.json: x"]))
    r, out = _run(["organize", str(inbox), "--apply"])
    assert r.exit_code == 0, r.output
    assert "KEPT /lib/[red]A/metadata.json" in out


def test_cli_metadata_failure_and_kept_print_literally(monkeypatch, tmp_path):
    monkeypatch.setattr(catalog, "load_cached_items", lambda: ITEMS)
    lib = tmp_path / "lib"
    lib.mkdir()
    monkeypatch.setattr(organizer, "sidecar_targets", lambda path, by_asin: ([(lib / "[b]A", ITEMS[0])], [], []))
    monkeypatch.setattr(
        organizer,
        "write_metadata",
        lambda targets, force=False: (0, [lib / "[i]K" / "metadata.json"], [(lib / "[b]A", "[u]full")]),
    )
    r, out = _run(["metadata", str(lib)])
    assert r.exit_code == 1, r.output
    squeezed = out.replace(" ", "")  # long paths may wrap
    assert "[b]A:[u]full" in squeezed and "[i]K/metadata.json" in squeezed


def test_main_prints_home_dir_error_cleanly(monkeypatch, capsys):
    def boom(**k):
        raise config.HomeDirError("/x [b] belongs to another user")

    monkeypatch.setattr(cli, "app", boom)
    with pytest.raises(SystemExit) as e:
        cli.main()
    assert e.value.code == 1
    out = " ".join(capsys.readouterr().out.split())
    assert "/x [b] belongs to another user" in out and "Traceback" not in out and "unexpected error" not in out


def test_auth_logout_exits_1_when_the_login_is_kept(monkeypatch, tmp_path):
    from typer.testing import CliRunner

    from stacks import auth as auth_mod, cli, config

    monkeypatch.setenv("STACKS_HOME", str(tmp_path))
    config.auth_file("default").write_text("{}")
    monkeypatch.setattr(
        auth_mod,
        "logout",
        lambda profile, deregister=True: (False, "couldn't deregister [HTTP 503] — kept the auth file"),
    )
    result = CliRunner().invoke(cli.app, ["auth", "logout"])
    assert result.exit_code == 1
    assert "[HTTP 503]" in result.output


def test_auth_logout_with_nothing_to_sign_out_of_exits_0(monkeypatch, tmp_path):
    from typer.testing import CliRunner

    from stacks import auth as auth_mod, cli

    monkeypatch.setenv("STACKS_HOME", str(tmp_path))
    monkeypatch.setattr(auth_mod, "logout", lambda profile, deregister=True: (False, "not signed in"))
    result = CliRunner().invoke(cli.app, ["auth", "logout"])
    assert result.exit_code == 0


def test_strip_control_drops_bidi_and_zero_width_like_sanitize():
    """A title with U+202E printed reversed in the terminal: strip_control
    let bidi and zero-width characters through while sanitize removed them
    from file names. Both now use utils.INVISIBLE."""
    from stacks import utils

    evil = "Book\u202egnp.exe\u200b\u2066x\u2069\ufeff\x1b[2J"
    assert ui.strip_control(evil) == "Bookgnp.exex[2J"
    assert all(c not in ui.strip_control(evil) for c in utils.INVISIBLE)
    assert (
        ui.strip_control("\u0646\u0627\u200c\u0645 \U0001f468\u200d\U0001f469")
        == "\u0646\u0627\u200c\u0645 \U0001f468\u200d\U0001f469"
    )  # ZWNJ/ZWJ stay
