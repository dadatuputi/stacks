"""Stamp full Audible metadata + cover art onto an .m4b file.

Ported from a script that stamped 262 real files cleanly (title, author,
narrator, series, genres, dates, descriptions, ASIN/SKU/publisher as
freeform iTunes atoms, and upgraded cover art) — see README for the full
list of tags written.
"""

from __future__ import annotations

import math
import os
import re
import stat
from dataclasses import dataclass
from io import BytesIO
from pathlib import Path
from typing import BinaryIO

import httpx
from mutagen.mp4 import MP4, MP4Cover, MP4FreeForm
from PIL import Image

from . import absmeta
from .absmeta import names
from .api import BROWSER_UA
from .utils import FF, https_client, mp4_tags, release_date, strip_audible, strip_html

#: Largest cover we will download. Audible's 2400 px JPEGs are well under
#: 2 MB; anything near this is not a cover.
COVER_MAX_BYTES = 20 * 1024 * 1024

#: The freeform atom stacks used to write Audible's average rating into.
#: Players can read a tag named RATING as the user's own star rating, so the
#: value now lives in AUDIBLE_RATING and the old atom is removed on restamp.
_LEGACY_RATING = f"----:{FF}:RATING"
#: Account data older versions wrote; see :func:`stamp`.
_PURCHASE_DATE = f"----:{FF}:PURCHASE_DATE"


@dataclass
class TagOptions:
    force: bool = False
    covers: bool = True
    force_covers: bool = False
    cover_size: int = 2400
    dry_run: bool = False


def _freeform(tags, key: str, value, overwrite: bool = True) -> bool:
    """Set a freeform iTunes atom; return True when the stored value changed.
    With ``overwrite`` False an atom that already holds a value is kept."""
    if value in (None, "", []):
        return False
    atom = f"----:{FF}:{key}"
    if atom in tags and not overwrite:
        return False
    data = str(value).encode("utf-8")
    if [bytes(v) for v in tags.get(atom, [])] == [data]:
        return False
    tags[atom] = [MP4FreeForm(data)]
    return True


#: Cover formats an MP4 ``covr`` atom can declare, by Pillow format name.
_COVER_FORMATS = {"JPEG": MP4Cover.FORMAT_JPEG, "PNG": MP4Cover.FORMAT_PNG}
#: Pillow's JPEG opener names a JPEG that carries a CIPA multi-picture
#: (MPF) segment "MPO". Its first image is an ordinary baseline JPEG, which
#: is all a player decodes, so it is stored as one.
_PILLOW_ALIASES = {"MPO": "JPEG"}


def _image_info(data: bytes) -> tuple[int, int, int] | None:
    """``(width, height, MP4Cover format)`` of a JPEG (MPO included) or PNG,
    or None.

    Pillow reads only the header here; no pixels are decoded. Its default
    ``Image.MAX_IMAGE_PIXELS`` guard stays on, so a header claiming an
    absurd size is refused rather than reported."""
    try:
        with Image.open(BytesIO(data), formats=list(_COVER_FORMATS)) as img:
            width, height = img.size
            fmt = _PILLOW_ALIASES.get(img.format or "", img.format)
    except (OSError, ValueError, SyntaxError, Image.DecompressionBombError):
        return None
    if fmt not in _COVER_FORMATS:
        return None
    return width, height, _COVER_FORMATS[fmt]


def _cover_candidates(item: dict, want: int) -> list[str]:
    imgs = item.get("product_images") or {}
    if not imgs:
        return []
    sizes = sorted((int(k) for k in imgs if str(k).isdigit()), reverse=True)
    if not sizes:
        return []

    urls, biggest = [], imgs[str(sizes[0])]
    if want > sizes[0] and re.search(r"_SL\d+_", biggest):
        urls.append(re.sub(r"_SL\d+_", f"_SL{want}_", biggest))
    urls += [imgs[str(s)] for s in sizes]
    seen, out = set(), []
    for u in urls:
        if u not in seen:
            seen.add(u)
            out.append(u)
    return out


def _cover_client(timeout: float = 30, transport: httpx.BaseTransport | None = None) -> httpx.Client:
    # a refused URL is an httpx error, which _best_cover skips like any other
    return https_client(
        httpx.UnsupportedProtocol,
        headers={"User-Agent": BROWSER_UA, "Accept-Encoding": "identity"},
        timeout=timeout,
        transport=transport,
    )


def _fetch(client: httpx.Client, url: str) -> bytes:
    """GET an https cover URL, refusing anything over COVER_MAX_BYTES."""
    with client.stream("GET", url) as r:
        r.raise_for_status()
        declared = r.headers.get("content-length", "")
        if declared.isdigit() and int(declared) > COVER_MAX_BYTES:
            raise ValueError(f"cover too large ({declared} bytes)")
        buf = bytearray()
        for chunk in r.iter_bytes():
            buf += chunk
            if len(buf) > COVER_MAX_BYTES:
                raise ValueError("cover too large")
        return bytes(buf)


def _best_cover(item: dict, want: int) -> tuple[bytes, tuple[int, int, int]] | None:
    best = None
    with _cover_client() as client:
        for url in _cover_candidates(item, want):
            try:
                data = _fetch(client, url)
            except (httpx.HTTPError, httpx.InvalidURL, ValueError, TypeError):
                continue
            info = _image_info(data)
            if info is None:
                continue
            if best is None or info[0] > best[1][0]:
                best = (data, info)
            if info[0] >= want:
                break
    return best


def _seq(series: dict) -> str:
    seq = series.get("sequence")
    return seq.strip() if isinstance(seq, str) else ""


def _pick_series(item: dict) -> dict:
    series = [{"title": title, "sequence": seq} for title, seq in absmeta.series(item)]
    seq = [s for s in series if _seq(s)]
    if seq:
        return seq[0]
    pub = item.get("publication_name")
    for s in series:
        if s.get("title") == pub:
            return s
    return series[0] if series else {}


def _series_name(series: dict) -> str | None:
    name = series.get("title")
    return name.strip() or None if isinstance(name, str) else None


def _grouping(series: dict) -> str | None:
    """``"Redwall #2"``, or just ``"Redwall"`` without a sequence."""
    name = _series_name(series)
    if not name:
        return None
    seq = _seq(series)
    return f"{name} #{seq}" if seq else name


def _series_number(series: dict) -> int | None:
    """The sequence as an integer that fits trkn's and ©mvi's 16 bits, or
    None for "1.5", "inf", "-2", "70000" and the like (the grouping atom
    still carries the textual sequence)."""
    seq = _seq(series)
    if not (seq.isascii() and seq.isdigit()):
        return None
    n = int(seq)
    return n if 0 < n <= 0xFFFF else None


def _genres(item: dict) -> list[str]:
    out = []
    for lad in item.get("category_ladders") or []:
        if not isinstance(lad, dict):
            continue
        steps = [
            n["name"]
            for n in lad.get("ladder") or []
            if isinstance(n, dict) and isinstance(n.get("name"), str) and n["name"]
        ]
        if steps:
            out.append(" / ".join(steps))
    return out


def _is_stacks_rating(values) -> bool:
    """True when a legacy freeform RATING looks like the Audible average
    rating stacks wrote (one number from 0 to 5), not a user's own value."""
    if len(values) != 1:
        return False
    try:
        rating = float(bytes(values[0]).decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return False
    return 0 <= rating <= 5


_STACKS_GROUPING = re.compile(r".+ #\S+$")


def _legacy_number(part: str | None) -> int | None:
    """The trkn number stacks used to write for SERIES-PART ``part``: before
    the series atoms were validated it stored ``int(float(sequence))``, so
    "1.5" became 1 and "0.5" became 0. None when ``part`` is not a finite
    number."""
    try:
        n = float(part) if part else None
    except ValueError:
        return None
    return int(n) if n is not None and math.isfinite(n) else None


def _stacks_series(t, force: bool):
    """Return ``ours(key)``: may a series atom (or anything else ``stamp``
    drops) be removed from these tags?

    Why a heuristic instead of always owning the series atoms: stacks cannot
    tell its own old values from a user's hand edits, and deleting a grouping
    or movement someone set by hand (a reading order, a custom shelf) would
    destroy work stacks has no way to restore. So it only removes what looks
    exactly like its own output, and ``--force`` removes the rest.

    With ``force`` everything may go. Without it a series atom goes only when
    it holds what stacks would have written, judged from the tags as they
    were before this stamp: a grouping in the ``Name #N`` form or equal to
    the SERIES atom, a ©mvn equal to SERIES, and a trkn (n, 0) or ©mvi n
    whose n is SERIES-PART (or the trkn older stacks wrote for a fractional
    SERIES-PART, see :func:`_legacy_number`). A SERIES/SERIES-PART pair counts as stacks' own
    when the grouping or ©mvn repeats it. Keys that are not series atoms are
    always removable (their callers decide)."""

    def text(key):
        v = t.get(key)
        if not v:
            return None
        raw = v[0]
        return (
            bytes(raw).decode("utf-8", "replace") if isinstance(raw, (bytes, bytearray, MP4FreeForm)) else str(raw)
        ).strip()

    name, part, grp = text(f"----:{FF}:SERIES"), text(f"----:{FF}:SERIES-PART"), text("\xa9grp")
    number = int(part) if part and part.isascii() and part.isdigit() else None
    pair = name is not None and (grp in (name, f"{name} #{part}" if part else name) or text("\xa9mvn") == name)

    def ours(key: str) -> bool:
        if force:
            return True
        if key == "\xa9grp":
            return bool(grp and (_STACKS_GROUPING.fullmatch(grp) or grp == name))
        if key == "\xa9mvn":
            return name is not None and text(key) == name
        if key == "\xa9mvi":
            return number is not None and t.get(key) == [number]
        if key == "trkn":
            legacy = _legacy_number(part)
            return any(n is not None and t.get(key) == [(n, 0)] for n in (number, legacy))
        if key in (f"----:{FF}:SERIES", f"----:{FF}:SERIES-PART"):
            return pair
        return True

    return ours


def _open_regular(path: Path, *, writable: bool, same_as: os.stat_result | None = None) -> BinaryIO:
    """Open ``path`` without following a symlink and only if it is a regular
    file, so the file checked is the file read or written.

    O_NOFOLLOW refuses a link where the platform has it. Windows has none,
    so there the open file is also compared with ``lstat`` of the name: a
    link's own entry is never the same file as its target. ``same_as``
    makes the open fail unless it is still the file opened earlier."""
    if os.path.islink(path):
        raise ValueError(f"{path.name} is a symlink, not followed")
    flags = (os.O_RDWR if writable else os.O_RDONLY) | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
    fd = os.open(path, flags)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or not os.path.samestat(st, os.lstat(path)):
            raise ValueError(f"{path.name} is not a regular file, not followed")
        if same_as is not None and not os.path.samestat(st, same_as):
            raise ValueError(f"{path.name} was replaced while it was being tagged, not written")
        return os.fdopen(fd, "r+b" if writable else "rb")
    except BaseException:
        os.close(fd)
        raise


def stamp(path: Path, item: dict, opts: TagOptions) -> list[str]:
    """Write every tag we can derive from `item` onto the .m4b at `path`.
    Returns a list of human-readable change descriptions.

    Without ``opts.force`` only missing tags are filled in, so a user's hand
    edits survive a re-run. The exceptions are the tags stacks owns and must
    migrate: the ASIN (organize keys on it, so a stale one must be
    corrected), the album, the grouping and the series atoms (trkn, ©mvn,
    ©mvi, SERIES, SERIES-PART), plus removal of the legacy RATING and PURCHASE_DATE atoms.

    The album is the title that ends up in the file: the kept ©nam when a
    hand-edited title survives, the library title otherwise. So a library
    retitle without ``--force`` changes neither, and the two never disagree.

    When the book is no longer in a series, the series atoms are removed
    only if stacks wrote them (see :func:`_stacks_series`); a grouping or
    movement the user set by hand is kept unless ``opts.force``.

    A symlink or non-regular file is refused, not followed. The file is read
    and saved through file objects opened by :func:`_open_regular`, and the
    save goes only to the file that was read, so a link swapped in while the
    cover downloads is not written through."""
    with _open_regular(path, writable=False) as fh:
        read_from = os.fstat(fh.fileno())
        f = MP4(fh)
    t = mp4_tags(f)

    authors = names(item.get("authors"))
    narrators = names(item.get("narrators"))
    series = _pick_series(item)
    summary = strip_html(item.get("publisher_summary"))
    changed: list[str] = []
    # Decide before stamping: only a file stacks stamped before carries both.
    legacy_rating = f"----:{FF}:ASIN" in t and _LEGACY_RATING in t and _is_stacks_rating(t[_LEGACY_RATING])
    ours = _stacks_series(t, opts.force)
    stamped_before = f"----:{FF}:ASIN" in t

    def setif(key, value, label=None, owned=False):
        if value in (None, "", []):
            return
        if key in t and not (opts.force or owned):
            return
        if t.get(key) != value:
            t[key] = value
            changed.append(label or key)

    def ff(key, value, owned=False):
        if _freeform(t, key, value, overwrite=opts.force or owned):
            changed.append(key.lower())

    def drop(key, label):
        if key in t and ours(key):
            del t[key]
            changed.append(f"-{label}")

    title = item.get("title") or item["asin"]
    clean_title = strip_audible(title) or title
    clean_sub = strip_audible(item.get("subtitle") or "")
    setif("\xa9nam", [clean_title], "title")
    if clean_sub:
        ff("SUBTITLE", clean_sub)
    elif opts.force:
        drop(f"----:{FF}:SUBTITLE", "subtitle")
    setif("\xa9ART", ["; ".join(authors)] if authors else None, "author")
    setif("aART", [authors[0]] if authors else None, "albumartist")
    # Album is the book's own title, never the series name: players (Rockbox,
    # iPods, most car stereos) group by album, so a series-name album merged
    # every book of a series into one "album". The series goes in the
    # grouping atom as "Name #N", the form Audiobookshelf writes and reads.
    setif("\xa9alb", [(t.get("\xa9nam") or [""])[0] or clean_title], "album", owned=True)
    if grouping := _grouping(series):
        setif("\xa9grp", [grouping], "grouping", owned=True)
    else:
        drop("\xa9grp", "grouping")  # the book is no longer in a series
    setif("\xa9wrt", ["; ".join(narrators)] if narrators else None, "narrator")
    setif("\xa9gen", [_genres(item)[0]] if _genres(item) else ["Audiobook"], "genre")
    setif("stik", [2], "mediakind")
    setif("pgap", True, "gapless")

    # utils.release_date: the same date the metadata.json sidecar carries.
    if date := release_date(item)[1]:
        setif("\xa9day", [date], "date")

    if summary:
        setif("desc", [summary[:255]], "desc")
        setif("ldes", [summary], "ldes")
    if merch := strip_html(item.get("merchandising_summary")):
        setif("\xa9cmt", [merch[:255]], "comment")
    if cr := item.get("copyright"):
        setif("cprt", [cr], "copyright")

    # A book that left its series (or lost its number) must not keep the old
    # series atoms: players and Audiobookshelf read them too, not just grouping.
    # ©mvn/©mvi are Apple's standard series (movement) name and number.
    number, name = _series_number(series), _series_name(series)
    if number is None:
        drop("trkn", "tracknum")
    else:
        setif("trkn", [(number, 0)], "tracknum", owned=True)
    if number is None or name is None:
        drop("\xa9mvn", "movement")
        drop("\xa9mvi", "movement-number")
    else:
        setif("\xa9mvn", [name], "movement", owned=True)
        setif("\xa9mvi", [number], "movement-number", owned=True)

    ff("ASIN", item["asin"], owned=True)
    ff("NARRATOR", "; ".join(narrators))
    ff("PUBLISHER", item.get("publisher_name"))
    for key, value in (("SERIES", name), ("SERIES-PART", _seq(series))):
        if value:
            ff(key, value, owned=True)
        else:
            drop(f"----:{FF}:{key}", key.lower())
    ff("LANGUAGE", item.get("language"))
    ff("RUNTIME_MIN", item.get("runtime_length_min"))
    ff("FORMAT", item.get("format_type"))
    # The SKU is the catalog's id for this edition, the same for every buyer:
    # product data, like the ASIN.
    ff("SKU", item.get("sku"))
    ff("GENRES", " | ".join(_genres(item)))
    # Older versions wrote the account's purchase date, which Audiobookshelf
    # shows to every user of the library: remove it from files stacks stamped.
    if stamped_before and _PURCHASE_DATE in t:
        del t[_PURCHASE_DATE]
        changed.append("-purchase-date")
    if legacy_rating:
        drop(_LEGACY_RATING, "rating")
    if r := (item.get("rating") or {}).get("overall_distribution", {}):
        ff("AUDIBLE_RATING", r.get("display_average_rating"))
    if reviews := item.get("editorial_reviews"):
        ff("EDITORIAL_REVIEW", strip_html(reviews[0])[:2000])
    want_cover = opts.covers and (opts.force or opts.force_covers or "covr" not in t)
    if want_cover:
        existing = _image_info(bytes(t["covr"][0])) if "covr" in t else None
        got = _best_cover(item, opts.cover_size)
        if got is None:
            changed.append("cover-UNAVAILABLE")
        else:
            data, (w, h, fmt) = got
            # only --force-covers may swap in a cover that isn't larger;
            # --force is for text tags and must not downgrade custom art
            if existing and w <= existing[0] and not opts.force_covers:
                changed.append(f"cover-kept({existing[0]}px, offered {w}px)")
            else:
                # fmt is what Pillow read from the bytes, not the server's
                # Content-Type
                t["covr"] = [MP4Cover(data, imageformat=fmt)]
                was = f" was {existing[0]}px" if existing else ""
                changed.append(f"cover({w}x{h}, {len(data) // 1024}kB{was})")

    if changed and not opts.dry_run:
        with _open_regular(path, writable=True, same_as=read_from) as fh:
            f.save(fh)
    return changed
