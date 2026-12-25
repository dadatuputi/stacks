"""Audiobookshelf-compatible sidecar metadata.

Audiobookshelf treats a book folder's ``metadata.json`` as its ``absMetadata``
source, which sits *last* in ABS's default metadata precedence
(``folderStructure, audioMetatags, nfoFile, txtFiles, opfFile, absMetadata``)
and therefore wins over everything else. ABS also type-checks each key and
silently drops mismatches — a ``stringArray`` key holding objects validates
down to ``[]``, which is not "ignored" but "authoritatively empty".

So a raw Audible product dump written as ``metadata.json`` actively erases
authors and series in ABS. This module keeps the book's Audible product
fields (under the ABS-invisible name ``audible.json``, see :data:`RAW_KEYS`)
and additionally emits a real ABS ``metadata.json`` built from them.

Only the keys in ``ABS_KEYS`` are ever written, in the types ABS expects:

    string       title, subtitle, publishedYear, publishedDate, publisher,
                 description, isbn, asin, language
    stringArray  authors, narrators, series, genres, tags
    boolean      explicit, abridged
    array        chapters  ({start, end, title}, seconds)

References: ``server/utils/generators/abmetadataGenerator.js``,
``server/utils/parsers/parseSeriesString.js``.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .utils import (
    RELEASE_DATE_KEYS,
    atomic_write,
    read_json,
    read_small,
    release_date,
    strip_html,
    unescape_all,
    valid_asin,
    write_json,
)

#: The book's Audible product record — deliberately *not* ``metadata.json``,
#: so ABS ignores it entirely.
RAW_FILENAME = "audible.json"
#: The ABS-schema sidecar.
ABS_FILENAME = "metadata.json"
#: sha256 of the exact ``metadata.json`` bytes stacks last wrote, in
#: ``sha256sum`` format. Hidden, so Audiobookshelf's scanner skips it.
DIGEST_FILENAME = ".stacks-metadata.sha256"

#: Why :func:`write_sidecars` kept an existing ``metadata.json``.
KEPT_REASON = "differs from what stacks last wrote (edited in Audiobookshelf?) — kept; use --force to replace"

ABS_KEYS = (
    "title",
    "subtitle",
    "authors",
    "narrators",
    "series",
    "genres",
    "tags",
    "publishedYear",
    "publishedDate",
    "publisher",
    "description",
    "isbn",
    "asin",
    "language",
    "explicit",
    "abridged",
    "chapters",
)

#: ABS parses a series sequence with ``/ #([^#\s]+)$/`` — the sequence is the
#: trailing token, introduced by a space and ``#``, with no whitespace and no
#: further ``#``. Anything else gets swallowed into the series *name*, so we
#: drop such a sequence rather than mis-name the series.
_SAFE_SEQUENCE = re.compile(r"^[^#\s]+$")

#: Explicit, because "not unabridged" is not the same as "abridged".
_ABRIDGED_BY_FORMAT = {"abridged": True, "unabridged": False, "original_recording": False}

_SUMMARY_KEYS = ("publisher_summary", "merchandising_summary", "extended_product_description")

#: The only keys of a library item that go into ``audible.json``: product
#: metadata, and exactly what :func:`build_metadata` and the ASIN readers in
#: ``organizer`` use. A library item also carries the account's own data
#: (``order_details``, ``price``, ``customer_rights``, ``listening_status``,
#: ``provided_review``, ``percent_complete``...), and Audiobookshelf serves a
#: book folder to every user of the server, so anything not listed here stays
#: in the private library cache.
RAW_KEYS = (
    "asin",
    "title",
    "subtitle",
    "authors",
    "narrators",
    "series",
    "publisher_name",
    *_SUMMARY_KEYS,
    *RELEASE_DATE_KEYS,
    "isbn",
    "language",
    "is_adult_product",
    "format_type",
    "category_ladders",
)


def product_record(item: dict) -> dict:
    """``item`` cut down to :data:`RAW_KEYS`: what ``audible.json`` holds."""
    return {k: item[k] for k in RAW_KEYS if k in item}


def _text(value: Any) -> str | None:
    """Unescaped, trimmed string — or None for anything that isn't one.
    Numbers are coerced (ABS coerces them too, but do it here so the file
    is honest about its own types). A float that isn't finite (NaN, inf)
    is None, not ``"nan"``."""
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, float) and not math.isfinite(value):
        return None
    if isinstance(value, (int, float)):
        value = str(value)
    if not isinstance(value, str):
        return None
    return unescape_all(value).strip() or None


def _bool(value: Any) -> bool | None:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        s = value.strip().lower()
        if s in ("true", "yes", "1"):
            return True
        if s in ("false", "no", "0"):
            return False
    return None


def names(entries: Any) -> list[str]:
    """``[{'name': 'Brian Jacques', 'asin': ...}, ...]`` -> ``['Brian Jacques']``.
    Flat strings are accepted too. Order-preserving dedupe. The one reader
    of an item's ``authors`` and ``narrators``: anything that isn't a list,
    and entries with no usable name, give nothing."""
    out: list[str] = []
    for e in entries if isinstance(entries, list) else []:
        raw = e.get("name") if isinstance(e, dict) else e
        name = _text(raw) if isinstance(raw, str) else None
        if name and name not in out:
            out.append(name)
    return out


def series(item: dict) -> list[tuple[str, str]]:
    """``(title, sequence)`` for each series ``item`` is in, in order and
    deduped, ``sequence`` being ``""`` when there is none. The one reader of
    an item's ``series``: a plain string is a title, and entries with no
    title (or a ``series`` that isn't a list) give nothing."""
    out: list[tuple[str, str]] = []
    entries = item.get("series")
    for s in entries if isinstance(entries, list) else []:
        if isinstance(s, str):
            title, seq = _text(s), None
        elif isinstance(s, dict):
            title, seq = _text(s.get("title")), _text(s.get("sequence"))
        else:
            continue
        if title and (title, seq or "") not in out:
            out.append((title, seq or ""))
    return out


def series_labels(item: dict) -> list[str]:
    """``"Redwall #2"`` for each series, or just ``"Redwall"`` when the
    sequence is missing or one ABS would misread (see :data:`_SAFE_SEQUENCE`)."""
    out: list[str] = []
    for title, seq in series(item):
        label = f"{title} #{seq}" if seq and _SAFE_SEQUENCE.match(seq) else title
        if label not in out:
            out.append(label)
    return out


def _language(item: dict) -> str | None:
    """Audible ships ``"english"``; ABS displays what it is given."""
    lang = _text(item.get("language"))
    if not lang:
        return None
    return " ".join(w[:1].upper() + w[1:] for w in lang.split())


def _genres_and_tags(item: dict) -> tuple[list[str], list[str]]:
    """Flatten ``category_ladders[].ladder[].name`` in order, deduped: the
    first (broadest) category is the genre, the rest become tags."""
    found: list[str] = []
    for ladder in item.get("category_ladders") or []:
        rungs = ladder.get("ladder") if isinstance(ladder, dict) else None
        for rung in rungs or []:
            name = _text(rung.get("name") if isinstance(rung, dict) else rung)
            if name and name not in found:
                found.append(name)
    if not found:
        return [], []
    return found[:1], found[1:]


def _description(item: dict) -> str | None:
    for key in _SUMMARY_KEYS:
        raw = item.get(key)
        if isinstance(raw, str) and raw.strip():
            # strip_html also handles Audible's double-encoded summaries
            return strip_html(raw) or None
    return None


def _abridged(item: dict) -> bool | None:
    """Map ``format_type`` explicitly — deliberately *not*
    ``fmt != "unabridged"``. Audible files lecture series, talks and
    audio-first works (The Great Courses, author lectures) as
    ``original_recording``, and those are not abridgements: in a 261-book
    sample the split was 238 unabridged / 18 original_recording / 4 abridged,
    so the naive comparison mislabels ~7% of a library. An unrecognized value
    is left null rather than guessed at."""
    fmt = _text(item.get("format_type"))
    return _ABRIDGED_BY_FORMAT.get(fmt.lower()) if fmt else None


def _seconds(chapter: dict, *keys: str) -> float | None:
    for key in keys:
        v = chapter.get(key)
        if isinstance(v, bool) or v is None:
            continue
        if isinstance(v, (int, float)):
            return float(v) / 1000 if key.endswith("_ms") else float(v)
    return None


def chapters_from_audible(payload: Any) -> list[dict]:
    """Turn Audible's chapter payload into ABS ``{start, end, title}`` dicts
    (seconds). Accepts the ``content_metadata`` dict returned by
    ``api.fetch_chapters``, a bare ``chapter_info`` dict, or a chapter list.
    Nested sub-chapters are flattened. Returns [] on anything unexpected —
    validation happens in :func:`clean_chapters`."""
    if isinstance(payload, dict):
        chapters = (payload.get("chapter_info") or payload).get("chapters")
    else:
        chapters = payload
    if not isinstance(chapters, list):
        return []

    flat: list[dict] = []

    def walk(entries: list) -> None:
        for ch in entries:
            if not isinstance(ch, dict):
                continue
            start = _seconds(ch, "start_offset_ms", "start_ms", "start_offset_sec", "start")
            length = _seconds(ch, "length_ms", "length_offset_ms", "length_sec", "length")
            end = _seconds(ch, "end_offset_ms", "end_ms", "end")
            if end is None and start is not None and length is not None:
                end = start + length
            title = _text(ch.get("title") or ch.get("chapter_title"))
            if start is not None and end is not None and title:
                # round to ms: the source values are integer milliseconds, and
                # float division would otherwise leave 54.977999999999994
                flat.append({"start": round(start, 3), "end": round(end, 3), "title": title})
            walk(ch.get("chapters") or [])

    walk(chapters)
    flat.sort(key=lambda c: c["start"])
    return flat


def clean_chapters(chapters: Any) -> list[dict] | None:
    """All-or-nothing validation: ABS rejects the *entire* chapters array if
    any single entry is malformed, so return None rather than ship one."""
    if not isinstance(chapters, list) or not chapters:
        return None
    out: list[dict] = []
    for ch in chapters:
        if not isinstance(ch, dict):
            return None
        start, end = ch.get("start"), ch.get("end")
        title = ch.get("title")
        if isinstance(start, bool) or isinstance(end, bool):
            return None
        if not isinstance(start, (int, float)) or not isinstance(end, (int, float)):
            return None
        if not isinstance(title, str) or not title.strip():
            return None
        if start < 0 or end <= start:
            return None
        out.append({"start": float(start), "end": float(end), "title": title.strip()})
    out.sort(key=lambda c: c["start"])
    return out


def _full_metadata(item: dict, chapters: Any = None) -> dict:
    """:func:`build_metadata` before empty values are dropped — the shape
    stacks wrote up to 2026-12, kept so such a file is still recognised as
    stacks' own (see :func:`_ours`)."""
    # publishedYear/publishedDate are the *recording's* release date (see
    # utils.release_date): honest for an audiobook library, but not the
    # work's publication year and must not be presented as one.
    year, date = release_date(item)
    genres, tags = _genres_and_tags(item)
    meta: dict[str, Any] = {
        "title": _text(item.get("title")),
        "subtitle": _text(item.get("subtitle")),
        "authors": names(item.get("authors")),
        "narrators": names(item.get("narrators")),
        "series": series_labels(item),
        "genres": genres,
        "tags": tags,
        "publishedYear": year,
        "publishedDate": date,
        "publisher": _text(item.get("publisher_name")),
        "description": _description(item),
        "isbn": _text(item.get("isbn")),
        "asin": _text(item.get("asin")),
        "language": _language(item),
        "explicit": _bool(item.get("is_adult_product")),
        "abridged": _abridged(item),
    }
    cleaned = (
        clean_chapters(chapters if isinstance(chapters, list) else chapters_from_audible(chapters))
        if chapters
        else None
    )
    if cleaned:
        meta["chapters"] = cleaned
    return meta


def build_metadata(item: dict, chapters: Any = None) -> dict:
    """Map an Audible library/product ``item`` onto the ABS book schema.

    Every value is already in the type ABS expects, so nothing gets silently
    validated away. A key with no value (None or an empty list) is left out
    rather than written: ABS skips a null, but it *applies* an empty
    ``narrators`` or ``series`` array (``AbsMetadataFileScanner`` skips empty
    arrays only for authors, genres, tags and chapters), which would blank the
    narrators ABS read from the audio tags. ``chapters`` is optional — omitted
    when absent or invalid, so ABS uses the chapters embedded in the ``.m4b``."""
    return {k: v for k, v in _full_metadata(item, chapters).items() if v is not None and v != []}


def _legacy_dump(meta: dict) -> bool:
    """A raw Audible product dump written as ``metadata.json`` by stacks
    <= 0.1.0 — the file that blanked authors and series in ABS."""
    authors = meta.get("authors")
    return "product_images" in meta or (isinstance(authors, list) and any(isinstance(a, dict) for a in authors))


def _digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _recorded_digest(book_dir: Path) -> str | None:
    """The digest :func:`write_sidecars` recorded, or None if there is none
    (a folder written before digests existed) or it is malformed."""
    raw = read_small(book_dir / DIGEST_FILENAME, 4096)
    try:
        token = raw.decode("ascii").split()[0].lower() if raw else ""
    except (UnicodeDecodeError, IndexError):
        return None
    return token if re.fullmatch(r"[0-9a-f]{64}", token) else None


def _stacks_shaped(meta: dict, asin: str | None) -> bool:
    """Whether a ``metadata.json`` with no recorded digest looks like an
    older stacks' output for this book: the same ASIN, only ABS-schema keys,
    each in the type stacks writes. A file Audiobookshelf saved ("store
    metadata with item", ``LibraryItem.saveMetadataFile``) always carries a
    ``chapters`` array, which stacks has never written, so that one is still
    kept."""
    if not asin or valid_asin(meta.get("asin")) != asin or "chapters" in meta:
        return False
    if not set(meta) <= set(ABS_KEYS):
        return False
    for key, value in meta.items():
        if key in ("authors", "narrators", "series", "genres", "tags"):
            if not (isinstance(value, list) and all(isinstance(v, str) for v in value)):
                return False
        elif key in ("explicit", "abridged"):
            if value is not None and not isinstance(value, bool):
                return False
        elif value is not None and not isinstance(value, str):
            return False
    return True


def _ours(book_dir: Path, raw_bytes: bytes | None, old_raw: Any, asin: str | None) -> bool:
    """Whether an existing ``metadata.json`` (its bytes ``raw_bytes``) is
    stacks' own, unedited output.

    The record is the digest stacks wrote beside it. Fallbacks, so a change
    to :func:`build_metadata` never freezes an older stacks' file as
    "edited": a legacy raw dump; exactly what stacks builds from the
    ``audible.json`` beside it (today's shape or the pre-2026-12 one with
    empty keys); and, only where no digest was ever recorded, a file shaped
    like stacks' output for the same ASIN (see :func:`_stacks_shaped`)."""
    if raw_bytes is None:
        return False
    recorded = _recorded_digest(book_dir)
    if recorded is not None and recorded == _digest(raw_bytes):
        return True
    try:
        meta = json.loads(raw_bytes.decode("utf-8"))
    except ValueError:
        return False
    if not isinstance(meta, dict):
        return False
    if _legacy_dump(meta):
        return True
    if isinstance(old_raw, dict) and meta in (build_metadata(old_raw), _full_metadata(old_raw)):
        return True
    return recorded is None and _stacks_shaped(meta, asin)


@dataclass
class Sidecars:
    """What :func:`write_sidecars` did. ``metadata`` is None when an existing
    ``metadata.json`` was kept (``kept`` says why)."""

    raw: Path
    metadata: Path | None
    kept: str = ""


def write_sidecars(book_dir: Path, item: dict, chapters: Any = None, force: bool = False) -> Sidecars:
    """Write ``audible.json`` (the product record) and ``metadata.json`` (ABS
    schema).

    ``audible.json`` is stacks' own file and is always rewritten, with only
    the product fields in :data:`RAW_KEYS`: an older one that still holds the
    whole library item, account data included, is replaced on the next run.
    ``metadata.json`` is shared with Audiobookshelf, which writes it too when
    "store metadata with item" is on, and with anyone who edits it by hand —
    so an existing one is replaced only when it is stacks' own unedited work
    (see :func:`_ours`): that still migrates a folder from stacks <= 0.1.0,
    whose ``metadata.json`` was the raw dump that blanked authors/series in
    ABS. Anything else — edited, written by ABS, unparseable, a symlink — is
    kept unless ``force``. A sha256 of what was written goes to
    ``DIGEST_FILENAME``, which is how the next run knows the file is ours.

    All three files are written atomically, never through a planted symlink."""
    book_dir = Path(book_dir)
    raw_path, meta_path = book_dir / RAW_FILENAME, book_dir / ABS_FILENAME
    kept = ""
    if not force and (meta_path.exists() or meta_path.is_symlink()):
        # read before audible.json is rewritten: "unedited" means "equal to
        # what stacks built from the audible.json that was there"
        if not _ours(book_dir, read_small(meta_path), read_json(raw_path), valid_asin(item.get("asin"))):
            kept = KEPT_REASON
    raw = write_json(raw_path, product_record(item))
    if kept:
        return Sidecars(raw, None, kept)
    data = json.dumps(build_metadata(item, chapters), indent=1, ensure_ascii=False).encode("utf-8")
    meta = atomic_write(meta_path, data)
    atomic_write(book_dir / DIGEST_FILENAME, f"{_digest(data)}  {ABS_FILENAME}\n")
    return Sidecars(raw, meta)
