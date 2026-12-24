"""Tests for ui.py: escaping and rendering."""

from pathlib import Path

from stacks import ui


def _no_raw_controls(out: str) -> None:
    assert "\x1b" not in out and "\x9b" not in out


def test_plain_escapes_markup_and_strips_controls():
    assert ui.plain("[/i]") == "\\[/i]"
    assert ui.plain("a\x1b[2Jb\x07c\x9bd\x7fe") == "a[2Jbcde"  # "[2J" isn't a tag, so needs no escape
    assert ui.plain("tab\tnew\nline") == "tab\tnew\nline"
    assert ui.plain(Path("/x/[y]")) == "/x/\\[y]"


def test_render_doctor_lives_in_ui_and_escapes_details():
    from stacks.doctor import Check

    with ui.console.capture() as cap:
        overall = ui.render_doctor([Check("ffmpeg", "fail", "said [/x]\x1b[2J", hint="fix [it]")])
    out = cap.get()
    assert overall == "fail" and "said [/x]" in out and "fix [it]" in out
    _no_raw_controls(out)
