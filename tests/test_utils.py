import os
import stat
import time

import pytest

from stacks import utils
from stacks.matcher import build_index
from stacks.utils import human_duration, human_size, norm, same_person, sanitize, strip_audible, strip_html


def test_norm_strips_accents_punctuation_and_unabridged():
    assert norm("J.R.R. Tolkien's Book: A Tale (Unabridged)") == "j r r tolkien s book a tale"
    assert norm("Café Society") == "cafe society"
    assert norm("") == ""
    assert norm(None) == ""


def test_sanitize_replaces_colons_and_slashes():
    assert sanitize("Author: Subtitle / Weird*Chars") == "Author - Subtitle & Weird-Chars"
    assert sanitize(None) == "Unknown"
    assert sanitize("A" * 200, maxlen=10).__len__() <= 10


def test_sanitize_strips_audible_originals_boilerplate():
    assert sanitize("Twain's Feast: An Audible Original") == "Twain's Feast"


def test_strip_audible_can_return_empty():
    assert strip_audible("Audible Original") == ""
    assert strip_audible(None) is None


def test_same_person_matches_initials_and_typos():
    assert same_person("J.R.R. Tolkien", "J. R. R. Tolkien")
    assert same_person("L.M. Montgomery", "Lucy Maud Montgomery")
    assert same_person("Gabor Mate", "Gabor Maté")
    assert not same_person("Robert Bly", "Robert Moore")
    assert not same_person("Jane Austen", "John Austen")


def test_human_size_and_duration():
    assert human_size(500) == "500B"
    assert "KB" in human_size(2048)
    assert human_duration(3661) == "1h 1m"
    assert human_duration(90) == "1m 30s"
    assert human_duration(45) == "45s"


@pytest.mark.parametrize(
    "raw, expected",
    [
        ("Tom &amp;amp; Jerry &lt;p&gt;chase&lt;/p&gt;", "Tom & Jerry\nchase"),
        ("Proves that a &lt; b and c &gt; d always.", "Proves that a < b and c > d always."),
        ("<p>One</p><p>Two</p>", "One\nTwo"),
        ("Arrows &lt;&lt; and &gt;&gt; stay", "Arrows << and >> stay"),
        ('<a href="x">link</a> text<br/>next', "link text\nnext"),
        # An encoded < is text, never the start of a tag that swallows the rest.
        (
            "<p>Learn why n&lt;m in this course. And much more text follows here.</p>",
            "Learn why n<m in this course. And much more text follows here.",
        ),
        ("<p>Visit &lt;https://example.com&gt; for more.</p>", "Visit <https://example.com> for more."),
        ("<p>Contact &lt;author@example.com&gt;.</p>", "Contact <author@example.com>."),
        # A bare < that begins no well-formed tag is text too.
        ("<p>He wrote x <y in chapter one.</p><p>More.</p>", "He wrote x <y in chapter one.\nMore."),
        ("I <3 NY and x<y and 5 < 6 > 4", "I <3 NY and x<y and 5 < 6 > 4"),
        # Markup encoded twice is still stripped, and entities inside it decoded.
        ("&amp;lt;p&amp;gt;Deep &amp;amp;amp; down&amp;lt;/p&amp;gt;", "Deep & down"),
        # Raw-text elements are text, not markup, so they can't swallow the rest.
        ("<!-- note --><script>x()</script><p>A<br>B</p>", "<script>x()</script>\nA\nB"),
        # A > inside a quoted attribute value doesn't end the <br>.
        ('<p>a<br title="x>y">b</p>', "a\nb"),
        ("<p>a<br data-x='1>2'>b</p>", "a\nb"),
        # List items and headings end a line.
        ("<ul><li>One</li><li>Two</li></ul>", "One\nTwo"),
        ("<ul><li>One<br></li><li>Two</li></ul>", "One\nTwo"),
        ("<h2>Title</h2><p>Body</p>", "Title\nBody"),
        # Indented source HTML loses its indentation and adds no blank lines.
        ("<ul>\n  <li>One</li>\n  <li>Two</li>\n</ul>", "One\nTwo"),
        ("<div>\n\t<p>  First  </p>\n\n\t<p>Second</p>\n</div>", "First\nSecond"),
        ("<p>a</p>\n\n<p>b</p>", "a\nb"),
        ("Para one.<br>\n<br>\nPara two.", "Para one.\n\nPara two."),
        # Whitespace inside a line is not touched.
        ("<p>Spaced   out\ttext  here.</p>", "Spaced   out\ttext  here."),
        ("Plain  text, no  tags.", "Plain  text, no  tags."),
        # Block start tags begin a line too, so missing end tags still break.
        ("Intro:<ul><li>A<li>B</ul>Outro", "Intro:\nA\nB\nOutro"),
        ("Text<h3>Sub</h3>", "Text\nSub"),
        ("Intro: <ol><li>A</li></ol>", "Intro:\nA"),
        ("<p>a</p><p>b</p>", "a\nb"),
        ("<p>a<br></p><p>b</p>", "a\nb"),
        # Inline tags don't break.
        ("<p>An <b>bold</b> and <i>italic</i> word.</p>", "An bold and italic word."),
        # A numeric reference too large for int() decodes to U+FFFD.
        ("a &#" + "9" * 5000 + "; b", "a \ufffd b"),
        ("a &#x" + "f" * 5000 + "; b", "a \ufffd b"),
        ("a &#" + "0" * 5000 + "65; b", "a A b"),
        ("a &amp;#" + "9" * 5000 + "; b", "a \ufffd b"),
        ("a &#x00041; &#0000065; b", "a A A b"),
    ],
)
def test_strip_html(raw, expected):
    assert strip_html(raw) == expected


_NEXT = "<p>Chapter two covers CSS.</p>"


@pytest.mark.parametrize(
    "first, expected",
    [
        (
            "<p>Learn how the &lt;script&gt; tag loads JavaScript. You will also learn the DOM.</p>",
            "Learn how the <script> tag loads JavaScript. You will also learn the DOM.",
        ),
        ("<p>Learn how the &lt;style&gt; tag works.</p>", "Learn how the <style> tag works."),
        ("<p>See &lt;/script&gt; end it.</p>", "See </script> end it."),
        ("<p>Use a <style> element.</p>", "Use a <style> element."),
        ("<p>Use a <template> element.</p>", "Use a <template> element."),
        ("<p>Use an <xmp> element.</p>", "Use an <xmp> element."),
        ("<p>Use an <iframe> element.</p>", "Use an <iframe> element."),
        ("<p>Set the <title> element.</p>", "Set the <title> element."),
        ("<p>Use <TEXTAREA rows=3> and <plaintext>.</p>", "Use <TEXTAREA rows=3> and <plaintext>."),
        ("<p>Or <noscript>, <noembed> and <noframes>.</p>", "Or <noscript>, <noembed> and <noframes>."),
    ],
)
def test_strip_html_keeps_text_after_raw_text_elements(first, expected):
    out = strip_html(first + _NEXT)
    assert out == expected + "\nChapter two covers CSS."
    assert "<p>" not in out


@pytest.mark.parametrize(
    "raw",
    [
        "<!--" * 50000,
        "<!--a" * 50000,
        "<![CDATA[" * 50000,
        "<!" * 50000,
        '<a b="' * 50000,
        "<p>" * 50000,
        "<br>" * 50000,
        "&lt;p&gt;" * 50000,
        "<p>" * 60000 + "x" + "</p>" * 60000,
        "<ul>" * 60000 + "x" + "</ul>" * 60000,
        " " * 200000 + "x",
        "\n " * 100000 + "<li>x",
        "<div>" * 60000 + "x" + "</div>" * 60000,
        "<li>" * 60000 + "x" + "</li>" * 60000,
        "<p>x</p>" * 60000,
        "&#" + "9" * 200000,
    ],
)
def test_strip_html_is_fast_on_hostile_input(raw):
    # Linear inputs of this size take well under 0.5 s; quadratic ones took
    # tens of seconds. The budget is loose so a slow CI runner doesn't flake.
    start = time.perf_counter()
    strip_html(raw)
    assert time.perf_counter() - start < 2.0


_SPACES = " " * 100000


@pytest.mark.parametrize(
    "call",
    [
        lambda: sanitize("T" + _SPACES + "x"),
        lambda: sanitize("T" + " \u200b" * 50000 + "x"),  # a run only once U+200B is gone
        lambda: sanitize("T" + " ?" * 50000 + ":x"),
        lambda: sanitize(". " * 100000 + "x"),
        lambda: strip_audible("T" + _SPACES + "x"),
        lambda: strip_audible("T" + _SPACES + "- An Audible Original"),
        lambda: utils.name_parts("Ann" + _SPACES + "B"),
        lambda: utils.name_parts("Ann ph" + _SPACES + "x"),
        lambda: build_index([{"asin": "B000000001", "title": "a", "subtitle": "a" + _SPACES + "x"}]),
    ],
)
def test_text_helpers_are_fast_on_long_whitespace(call):
    # Each took minutes to hours (cubic or quadratic in the run's length)
    # before whitespace was collapsed first; now well under 0.1 s.
    start = time.perf_counter()
    call()
    assert time.perf_counter() - start < 2.0


@pytest.mark.parametrize("lead", [". ", "-", ": ", "*", "<>|", " . - "])
def test_sanitize_strips_leading_punctuation_before_the_length_cap(lead):
    """The cap ran first, so a long run of leading punctuation filled it and
    the strip then left nothing: the name came out "Unknown"."""
    assert sanitize(lead * 200 + "Real Title") == "Real Title"


def test_sanitize_long_whitespace_keeps_the_usual_output():
    assert sanitize("A" + _SPACES + ":" + _SPACES + "B") == "A - B"
    assert strip_audible("Feast" + _SPACES + ":  An Audible   Original") == "Feast"


def test_atomic_write_keeps_old_file_on_failure_and_leaves_no_temp(tmp_path):
    target = tmp_path / "f.json"
    target.write_text("old")
    with pytest.raises(RuntimeError):
        with utils.atomic_open(target) as f:
            f.write(b"half")
            raise RuntimeError
    assert target.read_text() == "old"
    assert os.listdir(tmp_path) == ["f.json"]


def test_atomic_write_mode_matches_a_plain_open(tmp_path):
    utils.atomic_write(tmp_path / "new", "x")
    plain = tmp_path / "plain"
    plain.write_text("x")
    assert stat.S_IMODE((tmp_path / "new").stat().st_mode) == stat.S_IMODE(plain.stat().st_mode)
    os.chmod(plain, 0o640)
    utils.atomic_write(plain, "y")
    assert stat.S_IMODE(plain.stat().st_mode) == 0o640  # an existing file keeps its mode


def test_release_date_precedence_and_year_shape():
    assert utils.release_date({"release_date": "2004-10-29", "publication_datetime": "1999-01-01T00:00:00Z"}) == (
        "2004",
        "2004-10-29",
    )
    assert utils.release_date({"issue_date": "", "publication_datetime": "2003-05-01T08:00:00Z"}) == (
        "2003",
        "2003-05-01",
    )
    assert utils.release_date({"release_date": "2003"}) == ("2003", "2003")
    assert utils.release_date({"release_date": "../.."}) == (None, "../..")
    assert utils.release_date({"release_date": "20031"}) == (None, "20031")
    assert utils.release_date({"release_date": 2003}) == ("2003", "2003")
    assert utils.release_date({}) == (None, None)


def test_sanitize_drops_control_and_format_characters():
    assert utils.sanitize("Evil\u202eKOOB") == "EvilKOOB"
    assert utils.sanitize("Zero\u200bWidth\ufeff") == "ZeroWidth"
    assert utils.sanitize("Del\x7fete\x85") == "Delete"
    assert utils.sanitize("Tab\there") == "Tab here"  # whitespace still collapses, as before


def _old_sanitize(s, maxlen=90):
    """utils.sanitize as it was before Cc/Cf stripping, verbatim."""
    import html
    import re
    import unicodedata

    s = unicodedata.normalize("NFC", html.unescape(s or ""))
    s = utils.strip_audible(s) or s
    s = s.replace("/", " & ").replace("\\", " & ")
    s = re.sub(r'[?"\x00-\x1f]', "", s)
    s = re.sub(r"\s*:\s*", " - ", s)
    s = re.sub(r"[*<>|]", "-", s)
    s = re.sub(r"\s*-\s*-\s*", " - ", s)
    s = re.sub(r"(?<=\w)-\s+", " - ", s)
    s = re.sub(r"\s+", " ", s).strip(" .-")
    if len(s) > maxlen:
        s = s[:maxlen].rstrip(" ,;:-")
    return s or "Unknown"


def test_sanitize_leaves_ordinary_names_alone():
    names = (
        "Brian Jacques - Mossflower",
        "Gabor Maté",
        "三体",
        "Author: Subtitle / Weird*Chars",
        "Twain's Feast: An Audible Original",
        "Émile Zola - L'Assommoir (1877)",
        'a\\b?c"d<e>|f',
        "Tom &amp; Jerry",
        "  .-Trim me-. ",
        "x" * 120,
        "Line\nbreak\ttab",
        "",
        None,
        "😀 emoji 👍🏽",
    )
    for name in names:
        assert utils.sanitize(name) == _old_sanitize(name), name
        assert utils.sanitize(name, 20) == _old_sanitize(name, 20), name


def test_sanitize_keeps_zwnj_zwj_and_soft_hyphen():
    persian = "می\u200cخواهم"  # noqa: RUF001 - ZWNJ is part of the spelling
    family = "\U0001f468\u200d\U0001f469\u200d\U0001f467"  # one emoji, joined by ZWJ
    assert utils.sanitize(persian) == persian
    assert utils.sanitize(family) == family
    assert utils.sanitize("Wort\u00adtrennung") == "Wort\u00adtrennung"


def test_sanitize_still_drops_bidi_and_invisible_controls():
    for c in (
        "\u202e",
        "\u202a",
        "\u2066",
        "\u2069",
        "\u200e",
        "\u200f",
        "\u061c",
        "\u200b",
        "\u2060",
        "\ufeff",
        "\x00",
        "\x1b",
        "\x7f",
        "\x9b",
    ):
        assert utils.sanitize(f"Mo{c}ss") == "Moss", repr(c)


def test_atomic_open_keeps_the_old_files_owner(tmp_path, monkeypatch):
    target = tmp_path / "metadata.json"
    target.write_text("old")
    st = target.stat()
    calls = []
    monkeypatch.setattr(utils.os, "fchown", lambda fd, uid, gid: calls.append((uid, gid)), raising=False)
    utils.atomic_write(target, "new")
    assert calls == [(st.st_uid, st.st_gid)] and target.read_text() == "new"


def test_atomic_open_ignores_a_refused_chown(tmp_path, monkeypatch):
    target = tmp_path / "metadata.json"
    target.write_text("old")

    def refuse(fd, uid, gid):
        raise PermissionError("not root")

    monkeypatch.setattr(utils.os, "fchown", refuse, raising=False)
    utils.atomic_write(target, "new")
    assert target.read_text() == "new"


def test_atomic_open_does_not_chown_a_new_file(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(utils.os, "fchown", lambda *a: calls.append(a), raising=False)
    utils.atomic_write(tmp_path / "fresh.json", "x")
    assert calls == []


def test_truncation_never_leaves_a_trailing_dot_or_space():
    # Windows and SMB shares drop a trailing dot, so the name on disk would
    # differ from the planned one.
    title = "The Very Long Collected Stories of Somebody With Extensive Notes and Commentary, Vol. 2 of 3"
    assert sanitize(title, 85) == "The Very Long Collected Stories of Somebody With Extensive Notes and Commentary, Vol"
    assert sanitize("Ann Author Jr. . . . x", 17) == "Ann Author Jr"
    assert utils.fit_bytes("ab. cd", 3) == "ab"
    assert utils.fit_bytes("ab . cd", 4) == "ab"
