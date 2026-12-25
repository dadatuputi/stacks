"""Text-normalization helpers shared by the matcher, tagger, and organizer.

Ported and consolidated from a working set of one-off scripts that were
battle-tested against a real 262-book Audible library, so the regexes here
are opinionated on purpose (they're tuned to what Audible's title/author
strings actually look like, not a general-purpose "clean any string" tool).
"""

from __future__ import annotations

import html
import json
import os
import re
import shutil
import stat
import tempfile
import unicodedata
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from html.parser import HTMLParser
from pathlib import Path
from typing import Any, cast

import httpx
from mutagen.mp4 import MP4, MP4Tags

#: The mean string of the iTunes-style freeform atoms (``----:<mean>:<name>``)
#: stacks reads and writes: ASIN, SERIES, AUDIBLE_RATING and the rest.
FF = "com.apple.iTunes"

# Audible's error text names the account ("customer [A3...]", "Customer id
# [A3...]", '"customer_id": "A3..."', "customer_id: 'A3...'", "customer-id
# A3...", "customer_id=A3...", URL-encoded "customer_id%3DA3...",
# "amzn1.account.<id>"). Errors end up in logs, CI's included, so the id is
# masked wherever Audible's text is shown. Every quantifier is bounded, and
# the amzn1 id has no end anchor to backtrack from: up to 512 characters of
# it are masked, however long it is.
_CUSTOMER_ID = re.compile(
    r"""(customer(?:[ _-]?id)?["']?\s{0,3}(?:[:=]|%3D)?\s{0,3}["']?)"""
    r"(?:\[[^\]\s]{1,64}\]|(?:\b|(?<=%3D))(?-i:A[0-9A-Z]{9,64})\b)"
    r"|(amzn1\.account\.)[0-9A-Z]{1,512}",
    re.IGNORECASE,
)


def redact_customer_id(text: object) -> str:
    """``str(text)`` with any Audible customer id replaced by ``[customer]``."""
    return _CUSTOMER_ID.sub(lambda m: f"{m[1] or m[2]}[customer]", str(text))


AUDIBLE_BOILERPLATE = re.compile(
    r"\s*[:\-–—]?\s*\b(an?\s+)?audible\s+originals?\b"
    r"(\s+(drama|production|series|audio\s+drama))?\s*",
    re.I,
)

# Both patterns are written to stay linear on a long run of whitespace (an
# author name or alias is untrusted): "\s*(?:\.\s*)?" rather than
# "\s*\.?\s*", and ROLE_SUFFIX starts a match only where a whitespace run
# starts (or at a non-space). Same matches as the plain forms.
HONORIFICS = re.compile(
    r"\b(ph\s*(?:\.\s*)?d|m\s*(?:\.\s*)?d|d\s*(?:\.\s*)?o|ed\s*(?:\.\s*)?d|j\s*(?:\.\s*)?d|"
    r"psy\s*(?:\.\s*)?d|dr|prof|professor|sir|dame|rev|md|phd|mba|lcsw|mft|rn)\b\.?",
    re.I,
)
ROLE_SUFFIX = re.compile(
    r"(?<!\s)\s*[-–—]\s*(introduction|foreword|afterword|preface|translator|"
    r"translated\s+by|editor|edited\s+by|narrator|contributor|adapted\s+by)\b.*$",
    re.I,
)

#: An Audible ASIN: ten uppercase letters or digits (ISBN-10s are digits).
#: \Z, not $, so "B000000000\n" doesn't pass. ASINs end up in file names and
#: URL paths, so anything from the network or a cache must match this first.
ASIN_RE = re.compile(r"\A[A-Z0-9]{10}\Z")


ASIN_IN_NAME = re.compile(r"_([A-Z0-9]{10}|\d{10})\.[mM]4[bB]$")


def valid_asin(value: Any, *, strip: bool = False) -> str | None:
    """``value`` if it is exactly a well-formed ASIN, otherwise None.

    Exact by default: a value that goes into a URL path or a file name must
    already be clean. ``strip=True`` trims surrounding whitespace first, for
    text read back from a tag or a sidecar, and returns the trimmed ASIN."""
    if not isinstance(value, str):
        return None
    if strip:
        value = value.strip()
    return value if ASIN_RE.fullmatch(value) else None


def strip_audible(s: str | None) -> str | None:
    """Remove 'An Audible Original[ Drama]' boilerplate. May return ''."""
    if not s:
        return s
    # One space per run first: the pattern's two \s* around an optional
    # separator take cubic time on a long run of whitespace.
    s = re.sub(r"\s+", " ", s)
    out = AUDIBLE_BOILERPLATE.sub(" ", s)
    return re.sub(r"\s+", " ", out).strip(" :–—-")


def norm(s: str | None) -> str:
    """Aggressively normalize a title/author string for fuzzy matching:
    strip accents, lowercase, drop 'unabridged', collapse punctuation."""
    s = unicodedata.normalize("NFKD", html.unescape(s or ""))
    s = "".join(c for c in s if not unicodedata.combining(c)).lower()
    s = s.replace("&", " and ")
    s = re.sub(r"\b(un)?abridged\b|\bunabr\b|\bwith ebook\b", " ", s)
    return " ".join(re.sub(r"[^a-z0-9]+", " ", s).split())


_MAX_UNESCAPE = 5


def mp4_tags(f: MP4) -> MP4Tags:
    """The file's tags, adding an empty set first if it has none. (mutagen
    declares ``tags = None`` on the base class, so a type checker sees only
    None without the cast.)"""
    if f.tags is None:
        f.add_tags()
    return cast(MP4Tags, f.tags)


#: A numeric character reference: decimal digits or ``x`` and hex digits,
#: and the optional ``;``.
_CHARREF = re.compile(r"&#(?:[xX]([0-9a-fA-F]+)|([0-9]+))(;?)")


def _defuse_charrefs(s: str) -> str:
    """Make every numeric character reference safe to decode.

    ``html.unescape`` converts the digits with ``int()``, which raises
    ValueError past 4300 decimal digits. Any reference with more than 7
    significant decimal or 6 hex digits is above U+10FFFF, which decodes to
    U+FFFD anyway, so it becomes U+FFFD here; leading zeros of a long one are
    dropped. Short references are left as they are.

    Only the decimal branch prevents an error: ``int()``'s digit limit
    doesn't apply to base 16, so ``html.unescape`` already decodes a long
    hex reference to U+FFFD. The hex branch is defensive only, and keeps
    both forms handled the same way."""

    def fix(m: re.Match[str]) -> str:
        hexdigits, decimal, semi = m.groups()
        digits = hexdigits or decimal
        if len(digits) <= 7:
            return m[0]
        significant = digits.lstrip("0")
        if len(significant) > (6 if hexdigits else 7):
            return "\ufffd"
        return f"&#{'x' if hexdigits else ''}{significant or '0'}{semi}"

    return _CHARREF.sub(fix, s)


def unescape_all(s: str) -> str:
    """``html.unescape`` until the string stops changing (bounded). Audible
    sometimes double-encodes (``&amp;amp;``), which one pass leaves as
    ``&amp;``. A numeric reference too large to decode becomes U+FFFD."""
    for _ in range(_MAX_UNESCAPE):
        decoded = html.unescape(_defuse_charrefs(s))
        if decoded == s:
            break
        s = decoded
    return s


#: Elements whose content html.parser reads as raw text (``script``,
#: ``style``) or that some Python versions treat specially (``title``,
#: ``textarea``, ``xmp``, ``iframe``, ``noembed``, ``noframes``,
#: ``noscript``, ``plaintext``, ``template``). A start tag for one would
#: swallow the rest of the summary as raw text, so these
#: tags are never treated as markup: their ``<`` is escaped and they come
#: out as text.
_RAW_TEXT = r"(?!(?i:script|style|title|textarea|xmp|iframe|noembed|noframes|noscript|plaintext|template)\b)"

#: A ``<`` that begins something html.parser will read as markup: a start
#: or end tag whose name and attributes are well formed, or a declaration.
#: Any other ``<`` is text (``x<y``, ``I <3 NY``, ``5 < 6``), and is
#: escaped before parsing so the parser can't swallow what follows it.
#: Comments are decided in :func:`_escape_stray_lt`, not here, so that an
#: unclosed ``<!--`` costs one search rather than a scan per ``<``. Every
#: branch stops at the next ``<`` or ``>``, except a quoted attribute
#: value, which stops at its closing quote; that quote closes the scan of
#: any earlier opening quote too, so the matches stay linear in total.
_MARKUP = re.compile(
    r"""<(?:
        ![^<>-][^<>]*>
      | /"""
    + _RAW_TEXT
    + r"""[A-Za-z][A-Za-z0-9-]*\s*>
      | """
    + _RAW_TEXT
    + r"""[A-Za-z][A-Za-z0-9-]*
        (?:\s+[^\s<>"'=/]+(?:\s*=\s*(?:"[^"]*"|'[^']*'|[^\s<>"'=`]+))?)*
        \s*/?>
    )""",
    re.X,
)

#: A tag encoded as text (``&lt;p&gt;``, ``&lt;/i&gt;``): what a summary that
#: was HTML-escaped once too often looks like.
_ENCODED_TAG = re.compile(r"&lt;/?[A-Za-z][A-Za-z0-9-]*(?:\s[^&]*)?/?&gt;", re.I)


def _escape_stray_lt(s: str) -> str:
    """Escape every ``<`` that doesn't begin markup (see :data:`_MARKUP`).

    A ``<!--`` is a comment only if a ``-->`` follows it; the position of
    the last ``-->`` answers that for every ``<!--`` at once, which keeps
    this linear in the length of ``s``."""
    last_close = s.rfind("-->")

    def keep(m: re.Match[str]) -> str:
        i = m.start()
        if s.startswith("<!--", i):
            return "<" if last_close >= i + 4 else "&lt;"
        return "<" if _MARKUP.match(s, i) else "&lt;"

    return re.sub("<", keep, s)


#: Block elements: their start and end tags each begin a new line of text,
#: unless the text so far already ends one.
_BLOCKS = frozenset({"p", "div", "li", "ul", "ol", "h1", "h2", "h3", "h4", "h5", "h6"})


class _TextParser(HTMLParser):
    """Collects the text of a document: data as is (entities decoded once),
    a line break for ``<br>``, and a line break at the start and end tag of
    each element in :data:`_BLOCKS` unless the text already ends a line
    there. So ``<p>a</p><p>b</p>`` and ``<li>One<br></li>`` give one break,
    as a browser shows them, and ``Intro:<ul><li>A<li>B</ul>`` breaks
    before each item even with no end tags. Whitespace-only data at the
    start of a line (source indentation between blocks) is dropped, so it
    adds no blank lines. Other tags, comments and declarations are dropped.
    No tree is built, so time is linear in the input."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        #: True when the text so far is empty or ends in a newline followed
        #: only by horizontal whitespace.
        self._line_start = True

    def _break(self) -> None:
        if not self._line_start:
            self.parts.append("\n")
            self._line_start = True

    def handle_data(self, data: str) -> None:
        if not data or (self._line_start and data.isspace()):
            return
        self.parts.append(data)
        stripped = data.rstrip()
        self._line_start = "\n" in data[len(stripped) :]

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "br":
            self.parts.append("\n")
            self._line_start = True
        elif tag in _BLOCKS:
            self._break()

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.handle_starttag(tag, attrs)

    def handle_endtag(self, tag: str) -> None:
        if tag in _BLOCKS:
            self._break()


def _parse_text(s: str) -> str:
    """One parse: the text of ``s``, with one level of entities decoded."""
    parser = _TextParser()
    parser.feed(_escape_stray_lt(_defuse_charrefs(s)))
    parser.close()
    return "".join(parser.parts)


def strip_html(s: str | None) -> str:
    """Markup to plain text, with the standard library's :mod:`html.parser`.

    The raw string is parsed first, so the parser decodes one level of
    entities as *text*: a correctly encoded ``n&lt;m`` or
    ``&lt;https://example.com&gt;`` stays text and never becomes a tag. A
    ``<`` that doesn't begin well-formed markup (``x<y``, ``I <3 NY``) is
    escaped before parsing, so it can't swallow the rest of the summary.

    Audible summaries are sometimes encoded twice. When the input holds an
    encoded tag (``&lt;p&gt;``, or ``&amp;lt;p&amp;gt;`` a level deeper),
    the decoded text is real markup and is parsed again, a bounded number
    of times. Leftover double-encoded entities in the final text
    (``&amp;amp;``) are then decoded with :func:`unescape_all`; that text
    is never parsed again, so ``a &lt; b and c &gt; d`` comes out as
    ``a < b and c > d``.

    ``<br>`` becomes a line break, and the start and end of a ``<p>``,
    ``<div>``, ``<li>``, ``<ul>``, ``<ol>`` or heading (``<h1>``-``<h6>``)
    begin a new line if the text doesn't already end one. Indentation and
    trailing spaces around line breaks are removed, and source whitespace
    between blocks adds no blank lines. Other tags are dropped and their
    text kept, and comments and declarations are dropped. Tags of
    raw-text elements (``<script>``, ``<style>``, ``<title>``, ...) are kept
    as text along with their contents, since parsing them as markup would
    drop the rest of the summary.

    Known limit: text that is shaped exactly like a tag (``<grades 3-7>``)
    is read as one and dropped. A numeric character reference above
    U+10FFFF becomes U+FFFD. Time is linear in the input's length."""
    current = s or ""
    text = _parse_text(current)
    for _ in range(_MAX_UNESCAPE):
        if not (_ENCODED_TAG.search(current) or _ENCODED_TAG.search(text)):
            break
        current = text
        text = _parse_text(current)
    # Horizontal whitespace next to a line break is indentation or trailing
    # space from the source; whitespace inside a line is left alone.
    text = "\n".join(line.strip() for line in unescape_all(text).split("\n"))
    return re.sub(r"\n{3,}", "\n\n", text).strip()


#: Stripped from path components by :func:`sanitize` and from terminal output
#: by ``ui.strip_control``: the bidi embeddings, overrides and isolates,
#: LRM/RLM/ALM, and the zero-width space, word joiner and BOM. Any of them can
#: make text display other than it reads (U+202E shows a name reversed).
INVISIBLE = frozenset(
    [chr(c) for c in range(0x202A, 0x202F)]
    + [chr(c) for c in range(0x2066, 0x206A)]
    + ["\u200e", "\u200f", "\u061c", "\u200b", "\u2060", "\ufeff"]
)


def sanitize(s: str | None, maxlen: int = 90) -> str:
    """Filesystem-safe path component: strips Audible boilerplate, swaps
    problem characters, collapses whitespace, truncates politely."""
    s = unicodedata.normalize("NFC", html.unescape(s or ""))
    s = strip_audible(s) or s
    s = s.replace("/", " & ").replace("\\", " & ")
    s = re.sub(r'[?"]', "", s)
    # Control characters (Cc: C0, DEL, C1), bidi controls that can make a
    # name display reversed (U+202E), and invisible spaces/BOM. Not every
    # format (Cf) character: ZWNJ/ZWJ are real spelling in Persian and Indic
    # scripts and in emoji sequences, and a soft hyphen is harmless.
    s = "".join(c for c in s if c not in INVISIBLE and unicodedata.category(c) != "Cc")
    # One space per run, and no more text than the cut can use, before the
    # \s*...\s* patterns below: on a long run of whitespace they are quadratic.
    # Leading characters that end up stripped below (as themselves or as the
    # " - " / "-" they become) go first, so they can't fill the cut and leave
    # no title (". " * 200 + "Title" gave "Unknown"). lstrip is linear.
    s = re.sub(r"\s+", " ", s).lstrip(" .-:*<>|")[: 4 * maxlen]
    s = re.sub(r"\s*:\s*", " - ", s)
    s = re.sub(r"[*<>|]", "-", s)
    s = re.sub(r"\s*-\s*-\s*", " - ", s)
    s = re.sub(r"(?<=\w)-\s+", " - ", s)
    s = re.sub(r"\s+", " ", s).strip(" .-")
    if len(s) > maxlen:
        s = s[:maxlen].rstrip(" ,;:-.")
    return s or "Unknown"


#: Filesystems cap one name at 255 bytes; leave room for ".part" etc.
NAME_BYTES = 240


def fit_bytes(s: str, limit: int = NAME_BYTES) -> str:
    """Trim ``s`` to at most ``limit`` UTF-8 bytes, on a character boundary.

    Callers apply it to a fully built name, so only names that would exceed
    the filesystem limit change: a 90-character Japanese title is 270 bytes,
    while every name that fit before keeps its exact old spelling (and so is
    still found on disk)."""
    raw = s.encode("utf-8")
    if len(raw) <= limit:
        return s
    return raw[:limit].decode("utf-8", errors="ignore").rstrip(" ,;:-.")


def name_parts(name: str | None) -> tuple[str, list[str]]:
    """(surname, [given tokens]) with roles, honorifics and accents removed."""
    s = html.unescape(name or "")
    s = ROLE_SUFFIX.sub("", s)
    s = unicodedata.normalize("NFKD", s)
    s = "".join(c for c in s if not unicodedata.combining(c))
    s = HONORIFICS.sub(" ", s)
    toks = [t for t in re.split(r"[^A-Za-z]+", s) if t]
    if not toks:
        return "", []
    return toks[-1].lower(), [t.lower() for t in toks[:-1]]


def _edit_le1(a: str, b: str) -> bool:
    if a == b:
        return True
    if abs(len(a) - len(b)) > 1:
        return False
    if len(a) > len(b):
        a, b = b, a
    for i in range(len(b)):
        if a == b[:i] + b[i + 1 :]:
            return True
    return len(a) == len(b) and sum(x != y for x, y in zip(a, b, strict=True)) <= 1


def same_person(n1: str, n2: str) -> bool:
    """Conservative: surname must match AND given names must be compatible —
    identical, one a pure-initial form of the other, or a one-character typo."""
    s1, g1 = name_parts(n1)
    s2, g2 = name_parts(n2)
    if not s1 or s1 != s2:
        return False
    if not g1 or not g2:
        return False
    if [x[0] for x in g1] != [x[0] for x in g2]:
        return False
    if g1 == g2:
        return True
    pure1 = all(len(x) == 1 for x in g1)
    pure2 = all(len(x) == 1 for x in g2)
    if pure1 or pure2:
        return True
    return all(_edit_le1(a, b) for a, b in zip(g1, g2, strict=True))


def human_size(n: float) -> str:
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if abs(n) < 1024 or unit == "TB":
            return f"{n:3.1f}{unit}" if unit != "B" else f"{int(n)}{unit}"
        n /= 1024
    return f"{n:.1f}TB"


def human_duration(seconds: float) -> str:
    seconds = int(seconds)
    h, rem = divmod(seconds, 3600)
    m, s = divmod(rem, 60)
    if h:
        return f"{h}h {m}m"
    if m:
        return f"{m}m {s}s"
    return f"{s}s"


# ------------------------------------------------------------ finding books


def m4b_files(root: Path, recursive: bool = False) -> list[Path]:
    """The ``.m4b`` files in ``root`` (and, with ``recursive``, its
    subfolders), sorted; every command that looks for books lists them here.

    The suffix matches in any case (``.M4B``). A name starting with a dot is
    skipped, file or folder: macOS's AppleDouble ``._Book.m4b`` companions
    are metadata, not audio, and stacks' own ``.stacks-*`` scratch folders
    hold partial downloads. Symlinked folders are not followed (no loops);
    a symlinked file is listed, even a broken one, so a caller can report it."""
    root = Path(root)
    found = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if not d.startswith(".")) if recursive else []
        found += [Path(dirpath) / f for f in filenames if not f.startswith(".") and f.lower().endswith(".m4b")]
    return sorted(found)


# ------------------------------------------------------------ release dates

#: Where an Audible item keeps its date, in the order :func:`release_date`
#: tries them. All three are the *recording's* release — when Audible
#: published this audiobook, not when the book was first published (Redwall,
#: the 1986 novel, carries a 2003 recording date). ``release_date`` comes
#: first because it is the plain calendar date; ``publication_datetime`` is a
#: UTC timestamp of the same moment and only a fallback.
RELEASE_DATE_KEYS = ("release_date", "issue_date", "publication_datetime")

_YEAR = re.compile(r"^(\d{4})(?:$|-)")
_ISO_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}")


def release_date(item: dict) -> tuple[str | None, str | None]:
    """``(year, date)`` of an Audible item's recording release, from the first
    non-empty key in :data:`RELEASE_DATE_KEYS`.

    ``year`` is four digits or None: it names folders and must never be
    anything else. ``date`` is ``YYYY-MM-DD`` when the value starts with one,
    otherwise the trimmed value as given."""
    for key in RELEASE_DATE_KEYS:
        value = item.get(key)
        if isinstance(value, int) and not isinstance(value, bool):
            value = str(value)
        if not isinstance(value, str):
            continue
        value = unescape_all(value).strip()
        if not value:
            continue
        date = value[:10] if _ISO_DATE.match(value) else value
        m = _YEAR.match(value)
        return (m.group(1) if m else None), date
    return None, None


# ------------------------------------------------------------ safe file writes
#
# Custom on purpose: the stdlib has no atomic replace-a-file helper, and the
# ``atomicwrites`` package is deprecated by its author. Neither creates the
# temp file with O_EXCL|O_NOFOLLOW under a caller-chosen name (a ``.part``
# that a resumable download can find again), which is what keeps a planted
# symlink from being written through.

#: The process umask, read once at import (``os.umask`` can only be read by
#: setting it, which is not safe once worker threads are creating files).
_UMASK = os.umask(0)
os.umask(_UMASK)


def _exclusive_tmp(path: Path, part: str | None) -> tuple[int, Path]:
    """Open a new temp file beside ``path``. ``O_EXCL`` means a symlink or
    file already sitting at the temp name is never followed or reused."""
    if part is None:
        fd, name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name[:40]}.", suffix=".tmp")
        return fd, Path(name)
    tmp = path.with_name(part)
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
    try:
        return os.open(tmp, flags, 0o600), tmp
    except FileExistsError:
        # left by an interrupted run (or planted): unlink removes the entry
        # itself, never a symlink's target; if it's back, give up.
        tmp.unlink()
        return os.open(tmp, flags, 0o600), tmp


def _keep_owner(fd: int, st: os.stat_result) -> None:
    """Best effort: give the new file the owner and group of the file it
    replaces, so stacks run as another user (root, a service account) doesn't
    take over a library's sidecars. Only root can give a file away; anyone
    else gets PermissionError for a different owner, and keeps their own."""
    if not hasattr(os, "fchown"):
        return
    try:
        os.fchown(fd, st.st_uid, st.st_gid)
    except PermissionError:
        pass


@contextmanager
def atomic_open(path: Path, *, part: str | None = None, mode: int | None = None) -> Iterator:
    """Write ``path`` atomically: yields a binary file in the same directory;
    on a clean exit it is flushed, fsynced and ``os.replace``\\ d onto ``path``.

    ``os.replace`` swaps the directory entry, so a symlink planted at ``path``
    is replaced, never written through, and a crash leaves either the old
    file or the new one, never a truncated one. ``part`` names the temp file
    (default: a random hidden name). The file gets ``mode`` if given, else
    the mode the old regular file had, else 0o666 less the umask — what a
    plain ``open()`` would have produced. Replacing a regular file also tries
    to keep its owner and group (see :func:`_keep_owner`)."""
    path = Path(path)
    fd, tmp = _exclusive_tmp(path, part)
    try:
        with os.fdopen(fd, "wb") as f:
            yield f
            f.flush()
            try:
                st = os.lstat(path)
            except OSError:
                st = None
            if st is not None and stat.S_ISREG(st.st_mode):
                if mode is None:
                    mode = stat.S_IMODE(st.st_mode)
                _keep_owner(f.fileno(), st)
            os.fchmod(f.fileno(), 0o666 & ~_UMASK if mode is None else mode)
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise


def atomic_write(path: Path, data: bytes | str) -> Path:
    """Replace ``path`` with ``data`` (str is written as UTF-8) — see
    :func:`atomic_open`."""
    if isinstance(data, str):
        data = data.encode("utf-8")
    with atomic_open(path) as f:
        f.write(data)
    return Path(path)


def write_json(path: Path, data: Any) -> Path:
    """``data`` as indented UTF-8 JSON, written with :func:`atomic_write`."""
    return atomic_write(path, json.dumps(data, indent=1, ensure_ascii=False))


def atomic_copy(src: Path, dest: Path, *, part: str | None = None) -> Path:
    """Copy ``src``'s bytes, mode and times to ``dest`` via :func:`atomic_open`.
    ``src`` is the caller's chosen input, so a symlink there is followed; it
    is ``dest`` that must never be written through one."""
    with open(src, "rb") as s:
        st = os.fstat(s.fileno())
        with atomic_open(dest, part=part, mode=stat.S_IMODE(st.st_mode)) as f:
            shutil.copyfileobj(s, f, 1024 * 1024)
            f.flush()  # before utime: a later flush would bump mtime again
            os.utime(f.fileno(), ns=(st.st_atime_ns, st.st_mtime_ns))
    return Path(dest)


#: Larger than any real sidecar (a full Audible product dump is ~50 KB).
MAX_SIDECAR_BYTES = 8 * 1024 * 1024


def read_small(path: Path, max_bytes: int = MAX_SIDECAR_BYTES) -> bytes | None:
    """A small file's bytes, or None. A symlink, a non-regular file (FIFO,
    device) or anything over ``max_bytes`` is refused rather than followed
    or read: sidecars are untrusted input."""
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(path, flags)
    except OSError:
        return None
    with open(fd, "rb") as f:
        try:
            st = os.fstat(f.fileno())
            if not stat.S_ISREG(st.st_mode) or st.st_size > max_bytes:
                return None
            raw = f.read(max_bytes + 1)
        except OSError:
            return None
    if len(raw) > max_bytes:
        return None
    return raw


def read_json(path: Path, max_bytes: int = MAX_SIDECAR_BYTES) -> Any:
    """Parse a small JSON file read with :func:`read_small`, or return None."""
    raw = read_small(path, max_bytes)
    if raw is None:
        return None
    try:
        return json.loads(raw.decode("utf-8"))
    except ValueError:
        return None


# ------------------------------------------------------------ https only


def https_client(error: Callable[[str], BaseException], **kw: Any) -> httpx.Client:
    """An ``httpx.Client`` that follows redirects but refuses every request
    that isn't https before it is sent. httpx runs request hooks for each
    hop, so a redirect to ``http://`` is stopped too, and a signed URL or a
    cookie never goes out in cleartext. The refusal is ``error(message)``,
    so each caller keeps its own exception type; the message names only the
    host, never the URL (Audible's are signed, bearer-style links). ``kw``
    goes to ``httpx.Client`` (timeout, headers, cookies, a test transport)."""

    def require_https(request: httpx.Request) -> None:
        if request.url.scheme != "https":
            raise error(f"refusing a non-https URL (host {request.url.host or '?'})")

    return httpx.Client(follow_redirects=True, event_hooks={"request": [require_https]}, **kw)
