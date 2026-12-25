"""Match local .m4b files that didn't come from `stacks download` (ripped
elsewhere, downloaded by another tool, etc.) back to your Audible library.

Matching order: ASIN tag -> ASIN in filename -> normalized title
(+duration when the title alone is ambiguous; a unique title hit whose
runtime clearly disagrees is rejected) -> title tokens/prefix with
duration agreement as a last resort. Every fallback beyond an exact ASIN or
unambiguous title is guarded by runtime agreement, because word-bag/prefix
matching alone is not safe.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path

from mutagen.mp4 import MP4

from .utils import ASIN_IN_NAME, FF, norm, valid_asin

DUR_TOLERANCE_MIN = 3.0
#: A unique title hit is still rejected when the runtimes disagree by more
#: than this fraction (or DUR_TOLERANCE_MIN, whichever is larger): a 2 h
#: dramatization and a 21 h unabridged reading share a title, not a book.
DUR_TOLERANCE_FRAC = 0.05


def runtimes_agree(library_min, file_min: float) -> bool:
    """True when a library runtime is within max(DUR_TOLERANCE_MIN,
    DUR_TOLERANCE_FRAC of the longer runtime) of the file's. A library
    runtime that is missing, zero or not a number never agrees."""
    if isinstance(library_min, bool) or not isinstance(library_min, (int, float)) or library_min <= 0:
        return False
    tolerance = max(DUR_TOLERANCE_MIN, DUR_TOLERANCE_FRAC * max(library_min, file_min))
    return abs(library_min - file_min) <= tolerance


@dataclass
class MatchResult:
    item: dict | None
    how: str  # method name, or a human-readable reason for failure


def title_variants(item: dict) -> set[str]:
    from .utils import strip_audible

    t = (item.get("title") or "").strip()
    sub = (item.get("subtitle") or "").strip()
    out = {t}
    if sub:
        out |= {f"{t}: {sub}", f"{t} - {sub}", f"{t} {sub}"}
    for v in list(out):
        s = strip_audible(v)
        if s:
            out.add(s)
    return {v for v in out if v}


def build_index(items: list[dict]) -> tuple[dict, dict]:
    by_asin = {i["asin"]: i for i in items}
    by_title: defaultdict[str, list[dict]] = defaultdict(list)
    for i in items:
        for v in title_variants(i):
            k = norm(v)
            if k and i not in by_title[k]:
                by_title[k].append(i)
    return by_asin, by_title


def existing_asin(tags) -> str | None:
    """The ASIN in a file's freeform ASIN tag, if it holds a valid one. The
    one reader of that tag: ``organizer.tag_asin`` opens the file and calls
    this."""
    v = (tags or {}).get(f"----:{FF}:ASIN")
    if not v:
        return None
    raw = v[0]
    try:
        text = raw.decode() if isinstance(raw, (bytes, bytearray)) else str(raw)
    except UnicodeDecodeError:
        return None
    return valid_asin(text, strip=True)


def match(path: Path, tags, minutes: float | None, by_asin: dict, by_title: dict) -> MatchResult:
    if a := existing_asin(tags):
        if a in by_asin:
            return MatchResult(by_asin[a], "asin-tag")
        # The file says which book it is (another account, region or
        # edition): a title guess would overwrite that, as for the filename.
        return MatchResult(None, f"ASIN tag {a} not in library (run `stacks library sync` if you bought it recently)")

    if m := ASIN_IN_NAME.search(path.name):
        if m.group(1) in by_asin:
            return MatchResult(by_asin[m.group(1)], "asin-filename")
        return MatchResult(None, f"filename ASIN {m.group(1)} not in library")

    title = (tags or {}).get("\xa9nam", [""])[0]
    hits = by_title.get(norm(title), [])
    if not hits:
        return MatchResult(None, f"no title match for {title!r}")
    if len(hits) == 1:
        rt = hits[0].get("runtime_length_min")
        if minutes is not None and isinstance(rt, (int, float)) and rt > 0:
            if not runtimes_agree(rt, minutes):
                # runtimes first: the enrich tables cut this reason at 40 chars
                return MatchResult(
                    None, f"runtime {minutes:.0f} min vs library {rt:.0f} min (title matches {hits[0]['asin']})"
                )
        return MatchResult(hits[0], "title")

    if minutes is not None:
        close = [h for h in hits if runtimes_agree(h.get("runtime_length_min"), minutes)]
        if len(close) == 1:
            return MatchResult(close[0], "title+duration")
    return MatchResult(None, f"ambiguous ({len(hits)} candidates: {', '.join(h['asin'] for h in hits)})")


def match_tokens(title: str, minutes: float | None, by_title: dict) -> MatchResult:
    ft = set(norm(title).split())
    if len(ft) < 4 or minutes is None:
        return MatchResult(None, "no token candidate")
    cands = []
    for k, group in by_title.items():
        lt = set(k.split())
        if len(lt) < 4 or not (lt <= ft or ft <= lt):
            continue
        for it in group:
            rt = it.get("runtime_length_min")
            if rt and abs(rt - minutes) <= DUR_TOLERANCE_MIN and it not in cands:
                cands.append(it)
    if len(cands) == 1:
        return MatchResult(cands[0], "title-tokens+duration")
    if cands:
        return MatchResult(None, f"ambiguous tokens ({len(cands)}: {', '.join(c['asin'] for c in cands)})")
    return MatchResult(None, "no token candidate")


def match_prefix(title: str, minutes: float | None, by_title: dict) -> MatchResult:
    nt = norm(title)
    if len(nt) < 8 or minutes is None:
        return MatchResult(None, "no prefix candidate")
    cands = []
    for k, group in by_title.items():
        if len(k) < 8 or not (nt.startswith(k) or k.startswith(nt)):
            continue
        for it in group:
            rt = it.get("runtime_length_min")
            if rt and abs(rt - minutes) <= DUR_TOLERANCE_MIN and it not in cands:
                cands.append(it)
    if len(cands) == 1:
        return MatchResult(cands[0], "title-prefix+duration")
    if cands:
        return MatchResult(None, f"ambiguous prefix ({len(cands)}: {', '.join(c['asin'] for c in cands)})")
    return MatchResult(None, "no prefix candidate")


def duration_minutes(f: MP4) -> float | None:
    """The file's runtime from mutagen's parse of the mvhd/mdhd atoms, or None
    when the container doesn't state one."""
    length = getattr(f.info, "length", None)
    return length / 60.0 if isinstance(length, (int, float)) and length > 0 else None


def match_file(path: Path, by_asin: dict, by_title: dict) -> MatchResult:
    try:
        f = MP4(path)
    except Exception as e:  # noqa: BLE001
        return MatchResult(None, f"unreadable: {e}")

    tags = f.tags
    minutes = duration_minutes(f)
    result = match(path, tags, minutes, by_asin, by_title)
    # An ASIN in the tag or the file name says which book this is; when
    # ``match`` refused it, a looser title guess must not override that.
    if result.item is None and not existing_asin(tags) and not ASIN_IN_NAME.search(path.name):
        title = tags.get("\xa9nam", [""])[0] if tags is not None else ""
        for fallback in (match_prefix, match_tokens):
            fb = fallback(title, minutes, by_title)
            if fb.item is not None:
                return fb
            if fb.how.startswith("ambiguous"):
                result = fb  # more useful than the title miss it replaces
    return result
