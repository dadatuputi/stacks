"""Stamp full Audible metadata + cover art onto an .m4b file.

Ported from a script that stamped 262 real files cleanly (title, author,
narrator, series, genres, dates, descriptions, ASIN/SKU/publisher as
freeform iTunes atoms, and upgraded cover art) — see README for the full
list of tags written.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

import httpx
from mutagen.mp4 import MP4, MP4Cover, MP4FreeForm

from .api import BROWSER_UA
from .utils import strip_audible, strip_html

FF = "com.apple.iTunes"

#: Largest cover we will download. Audible's 2400 px JPEGs are well under
#: 2 MB; anything near this is not a cover.
COVER_MAX_BYTES = 20 * 1024 * 1024



@dataclass
class TagOptions:
    force: bool = False
    covers: bool = True
    force_covers: bool = False
    cover_size: int = 2400
    dry_run: bool = False


def _freeform(tags, key: str, value) -> bool:
    """Set a freeform iTunes atom; return True when the stored value changed."""
    if value in (None, "", []):
        return False
    atom = f"----:{FF}:{key}"
    data = str(value).encode("utf-8")
    if [bytes(v) for v in tags.get(atom, [])] == [data]:
        return False
    tags[atom] = [MP4FreeForm(data)]
    return True


def _image_size(data: bytes) -> Optional[tuple[int, int]]:
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return (int.from_bytes(data[16:20], "big"), int.from_bytes(data[20:24], "big"))
    if data[:2] == b"\xff\xd8":
        i = 2
        while i < len(data) - 9:
            if data[i] != 0xFF:
                i += 1
                continue
            m = data[i + 1]
            if m == 0xFF:
                i += 1
                continue
            if m in (0x01, 0xD8, 0xD9) or 0xD0 <= m <= 0xD7:
                i += 2
                continue
            seglen = int.from_bytes(data[i + 2 : i + 4], "big")
            if 0xC0 <= m <= 0xCF and m not in (0xC4, 0xC8, 0xCC):
                return (int.from_bytes(data[i + 7 : i + 9], "big"), int.from_bytes(data[i + 5 : i + 7], "big"))
            i += 2 + seglen
    return None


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


def _https_only(request: httpx.Request) -> None:
    # httpx runs request hooks for every hop, so this covers redirects too.
    if request.url.scheme != "https":
        raise httpx.UnsupportedProtocol(f"refusing non-https cover URL {request.url}", request=request)


def _cover_client(timeout: float = 30, transport: Optional[httpx.BaseTransport] = None) -> httpx.Client:
    return httpx.Client(
        headers={"User-Agent": BROWSER_UA, "Accept-Encoding": "identity"},
        follow_redirects=True, timeout=timeout, event_hooks={"request": [_https_only]},
        transport=transport,
    )


def _fetch(client: httpx.Client, url: str) -> tuple[bytes, str]:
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
        return bytes(buf), r.headers.get("content-type", "").split(";")[0].strip().lower()


def _best_cover(item: dict, want: int):
    best = None
    with _cover_client() as client:
        for url in _cover_candidates(item, want):
            try:
                data, ctype = _fetch(client, url)
            except (httpx.HTTPError, httpx.InvalidURL, ValueError, TypeError):
                continue
            dims = _image_size(data)
            if dims is None:
                continue
            if best is None or dims[0] > best[2][0]:
                best = (data, ctype, dims)
            if dims[0] >= want:
                break
    return best


def _pick_series(item: dict) -> dict:
    series = item.get("series") or []
    seq = [s for s in series if (s.get("sequence") or "").strip()]
    if seq:
        return seq[0]
    pub = item.get("publication_name")
    for s in series:
        if s.get("title") == pub:
            return s
    return series[0] if series else {}


def _grouping(series: dict) -> Optional[str]:
    """``"Redwall #2"``, or just ``"Redwall"`` without a sequence."""
    name = (series.get("title") or "").strip()
    if not name:
        return None
    seq = (series.get("sequence") or "").strip()
    return f"{name} #{seq}" if seq else name


def _genres(item: dict) -> list[str]:
    out = []
    for lad in item.get("category_ladders") or []:
        names = [n["name"] for n in lad.get("ladder") or []]
        if names:
            out.append(" / ".join(names))
    return out


def stamp(path: Path, item: dict, opts: TagOptions) -> list[str]:
    """Write every tag we can derive from `item` onto the .m4b at `path`.
    Returns a list of human-readable change descriptions."""
    f = MP4(path)
    if f.tags is None:
        f.add_tags()
    t = f.tags

    authors = [a["name"] for a in item.get("authors") or []]
    narrators = [n["name"] for n in item.get("narrators") or []]
    series = _pick_series(item)
    summary = strip_html(item.get("publisher_summary"))
    changed: list[str] = []

    def setif(key, value, label=None):
        if value in (None, "", []):
            return
        if opts.force or key not in t or t.get(key) != value:
            t[key] = value
            changed.append(label or key)

    clean_title = strip_audible(item["title"]) or item["title"]
    clean_sub = strip_audible(item.get("subtitle") or "")
    setif("\xa9nam", [clean_title], "title")
    def ff(key, value):
        if _freeform(t, key, value):
            changed.append(key.lower())

    def drop(key, label):
        if key in t:
            del t[key]
            changed.append(f"-{label}")

    if clean_sub:
        ff("SUBTITLE", clean_sub)
    else:
        drop(f"----:{FF}:SUBTITLE", "subtitle")
    setif("\xa9ART", ["; ".join(authors)], "author")
    setif("aART", [authors[0]] if authors else None, "albumartist")
    # Album is the book's own title, never the series name: players (Rockbox,
    # iPods, most car stereos) group by album, so a series-name album merged
    # every book of a series into one "album". The series goes in the
    # grouping atom as "Name #N", the form Audiobookshelf writes and reads.
    setif("\xa9alb", [clean_title], "album")
    if grouping := _grouping(series):
        setif("\xa9grp", [grouping], "grouping")
    elif "\xa9grp" in t:
        del t["\xa9grp"]  # the book is no longer in a series
        changed.append("grouping")
    setif("\xa9wrt", ["; ".join(narrators)] if narrators else None, "narrator")
    setif("\xa9gen", [_genres(item)[0]] if _genres(item) else ["Audiobook"], "genre")
    setif("stik", [2], "mediakind")
    if t.get("pgap") is not True:
        t["pgap"] = True
        changed.append("gapless")

    if d := (item.get("publication_datetime") or item.get("issue_date") or item.get("release_date")):
        setif("\xa9day", [d[:10]], "date")

    if summary:
        setif("desc", [summary[:255]], "desc")
        setif("ldes", [summary], "ldes")
    if merch := strip_html(item.get("merchandising_summary")):
        setif("\xa9cmt", [merch[:255]], "comment")
    if cr := item.get("copyright"):
        setif("cprt", [cr], "copyright")

    # A book that left its series (or lost its number) must not keep the old
    # series atoms: players and Audiobookshelf read them too, not just grouping.
    try:
        val = [(int(float((series.get("sequence") or "").strip())), 0)]
    except ValueError:
        val = None
    if val is None:
        drop("trkn", "tracknum")
    elif opts.force or t.get("trkn") != val:
        t["trkn"] = val
        changed.append("tracknum")

    ff("ASIN", item["asin"])
    ff("NARRATOR", "; ".join(narrators))
    ff("PUBLISHER", item.get("publisher_name"))
    for key, value in (("SERIES", series.get("title")), ("SERIES-PART", (series.get("sequence") or "").strip())):
        if value:
            ff(key, value)
        else:
            drop(f"----:{FF}:{key}", key.lower())
    ff("LANGUAGE", item.get("language"))
    ff("RUNTIME_MIN", item.get("runtime_length_min"))
    ff("FORMAT", item.get("format_type"))
    ff("SKU", item.get("sku"))
    ff("GENRES", " | ".join(_genres(item)))
    ff("PURCHASE_DATE", (item.get("purchase_date") or "")[:10])
    if r := (item.get("rating") or {}).get("overall_distribution", {}):
        ff("RATING", r.get("display_average_rating"))
    if reviews := item.get("editorial_reviews"):
        ff("EDITORIAL_REVIEW", strip_html(reviews[0])[:2000])

    want_cover = opts.covers and (opts.force or opts.force_covers or "covr" not in t)
    if want_cover:
        existing = _image_size(bytes(t["covr"][0])) if "covr" in t else None
        got = _best_cover(item, opts.cover_size)
        if got is None:
            changed.append("cover-UNAVAILABLE")
        else:
            data, ctype, (w, h) = got
            # only --force-covers may swap in a cover that isn't larger;
            # --force is for text tags and must not downgrade custom art
            if existing and w <= existing[0] and not opts.force_covers:
                changed.append(f"cover-kept({existing[0]}px, offered {w}px)")
            else:
                # by the bytes, not the server's Content-Type: _image_size
                # accepted only PNG or JPEG
                fmt = MP4Cover.FORMAT_PNG if data[:8] == b"\x89PNG\r\n\x1a\n" else MP4Cover.FORMAT_JPEG
                t["covr"] = [MP4Cover(data, imageformat=fmt)]
                was = f" was {existing[0]}px" if existing else ""
                changed.append(f"cover({w}x{h}, {len(data)//1024}kB{was})")

    if changed and not opts.dry_run:
        f.save()
    return changed
