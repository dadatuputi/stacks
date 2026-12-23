"""Lay .m4b files out as <Author>/<Author> - <Title>/ and resolve
author-name collisions and same-book-different-edition collisions.

Disambiguation ladder when author+title collide: base -> +(Narrator) ->
+(Year) -> +[ASIN]. Only as much suffix as needed to make the path unique.
"""

from __future__ import annotations

import json
import os
import shutil
from collections import Counter, defaultdict
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

from mutagen.mp4 import MP4

from . import absmeta
from .utils import ASIN_IN_NAME, NAME_BYTES, fit_bytes, sanitize, same_person

FF = "com.apple.iTunes"


def suggest_aliases(items: list[dict]) -> dict:
    """Group author-name spelling variants into clusters and propose a
    canonical spelling for each. Conservative by design — review the
    output; under-merging is safer than merging two real people."""
    names = Counter()
    for it in items:
        for a in it.get("authors") or []:
            names[a["name"]] += 1

    clusters: list[list[str]] = []
    for name in sorted(names, key=lambda n: (-names[n], n)):
        for c in clusters:
            if any(same_person(name, m) for m in c):
                c.append(name)
                break
        else:
            clusters.append([name])

    from .utils import HONORIFICS, ROLE_SUFFIX, name_parts

    def canon_rank(n: str):
        has_role = bool(ROLE_SUFFIX.search(n))
        has_hon = bool(HONORIFICS.search(n))
        _, given = name_parts(n)
        full_words = sum(1 for g in given if len(g) > 1)
        return (has_role, has_hon, -full_words, -names[n], n)

    out = {}
    for c in clusters:
        if len(c) < 2:
            continue
        canon = min(c, key=canon_rank)
        for n in c:
            if n != canon:
                out[n] = canon
    return out


def load_aliases(path: Path) -> dict:
    if path.exists():
        return json.loads(path.read_text())
    return {}


def file_asin(path: Path) -> Optional[str]:
    try:
        t = MP4(path).tags or {}
    except Exception:  # noqa: BLE001
        t = {}
    v = t.get(f"----:{FF}:ASIN")
    if v:
        raw = v[0]
        return (raw.decode() if isinstance(raw, (bytes, bytearray)) else str(raw)).strip()
    if m := ASIN_IN_NAME.search(path.name):
        return m.group(1)
    return None


def asins_on_disk(roots) -> dict[str, Path]:
    """Map ASIN -> .m4b for every book already under ``roots`` (searched
    recursively), so a download can skip books that were since organized
    into ``Author/Title/`` folders under another name.

    A book folder's ``audible.json`` sidecar is read first (cheap, and present
    for anything ``stacks organize`` laid out); otherwise the file's ASIN tag,
    then an ASIN in its filename. Unreadable files are ignored."""
    found: dict[str, Path] = {}
    seen_dirs: dict[Path, Optional[str]] = {}
    for root in roots:
        root = Path(root)
        if not root.is_dir():
            continue
        for m4b in sorted(root.rglob("*.m4b")):
            if any(part.startswith(".") for part in m4b.relative_to(root).parts):
                continue  # AppleDouble ._ files, and stacks' own .stacks-* scratch dirs
            folder = m4b.parent
            if folder not in seen_dirs:
                seen_dirs[folder] = _sidecar_asin(folder / "audible.json") if _only_book_in(folder) else None
            asin = seen_dirs[folder] or file_asin(m4b)
            if asin and asin not in found:
                found[asin] = m4b
    return found


def _sidecar_asin(path: Path) -> Optional[str]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    asin = data.get("asin") if isinstance(data, dict) else None
    return asin.strip() if isinstance(asin, str) and asin.strip() else None


def _only_book_in(folder: Path) -> bool:
    """A sidecar names one book, so trust it only for a one-.m4b folder."""
    return sum(1 for p in folder.glob("*.m4b") if not p.name.startswith(".")) == 1


def sidecar_targets(root: Path, by_asin: dict) -> tuple[list[tuple[Path, dict]], list[Path], list[Path]]:
    """Which folders under ``root`` can take Audiobookshelf sidecars.

    Returns ``(targets, unmatched, mixed)``: ``(folder, item)`` pairs for
    folders whose .m4b files are all one known book; .m4b files with no ASIN
    match; and folders holding several different books, where one folder-wide
    ``metadata.json`` would describe only whichever book was written last."""
    by_folder: dict[Path, set] = defaultdict(set)
    unmatched: list[Path] = []
    for m4b in sorted(Path(root).rglob("*.m4b")):
        if any(part.startswith(".") for part in m4b.relative_to(root).parts):
            continue
        asin = file_asin(m4b)
        if asin and asin in by_asin:
            by_folder[m4b.parent].add(asin)
        else:
            unmatched.append(m4b)
    targets = [(f, by_asin[next(iter(a))]) for f, a in sorted(by_folder.items()) if len(a) == 1]
    mixed = [f for f, a in sorted(by_folder.items()) if len(a) > 1]
    return targets, unmatched, mixed


@dataclass
class PlanEntry:
    src: Path
    asin: str
    item: dict
    author: str
    title: str
    narrators: list[str]
    year: str
    base: str
    book: str = ""
    why: str = ""

    @property
    def dir(self) -> Path:
        return Path(self.author) / self.book

    @property
    def m4b_name(self) -> str:
        return f"{self.book}.m4b"

    @property
    def pdf_name(self) -> str:
        return f"{self.book}.pdf"


#: Room left in a book name for its ".m4b.part" while being placed.
_BOOK_BYTES = NAME_BYTES - len(".m4b.part")


def book_name(base: str, suffix: str = "") -> str:
    """``base + suffix``, trimming only ``base`` when the whole would pass the
    filesystem's byte limit, so a disambiguating suffix (narrator, year,
    ``[ASIN]``) always survives and two editions never trim to one name."""
    return fit_bytes(base, _BOOK_BYTES - len(suffix.encode("utf-8"))) + suffix


def plan(by_asin: dict, files: dict[Path, str], aliases: dict) -> list[PlanEntry]:
    entries: list[PlanEntry] = []
    for p, asin in files.items():
        it = by_asin[asin]
        raw_authors = [a["name"] for a in it.get("authors") or []]
        authors = [aliases.get(a, a) for a in raw_authors]
        author = sanitize(authors[0] if authors else "Unknown Author", 60)
        title = sanitize(it.get("title") or asin, 90)
        narrators = [n["name"] for n in it.get("narrators") or []]
        year = ((it.get("publication_datetime") or it.get("issue_date") or it.get("release_date") or "")[:4])
        entries.append(PlanEntry(src=p, asin=asin, item=it, author=author, title=title, narrators=narrators, year=year, base=f"{author} - {title}"))

    groups: dict[tuple, list[PlanEntry]] = defaultdict(list)
    for e in entries:
        groups[(e.author, e.base)].append(e)

    for (author, base), grp in groups.items():
        if len(grp) == 1:
            grp[0].book, grp[0].why = book_name(base), ""
            continue
        for level in ("narrator", "year", "asin"):
            names = []
            for e in grp:
                if level == "narrator":
                    n = "; ".join(e.narrators[:2])
                    suffix = f" ({sanitize(n, 50)})" if n else ""
                elif level == "year":
                    suffix = f" ({e.year})" if e.year else ""
                else:
                    suffix = f" [{e.asin}]"
                names.append(book_name(base, suffix))
            if len(set(names)) == len(grp) and all(n != book_name(base) for n in names):
                for e, n in zip(grp, names):
                    e.book, e.why = n, level
                break
        else:
            for e in grp:
                e.book, e.why = book_name(base, f" [{e.asin}]"), "asin (fallback)"

    return entries


def extract_cover(m4b_path: Path, dest_no_ext: Path) -> Optional[Path]:
    try:
        t = MP4(m4b_path).tags or {}
    except Exception:  # noqa: BLE001
        return None
    if "covr" not in t:
        return None
    art = t["covr"][0]
    ext = ".png" if getattr(art, "imageformat", None) == 14 else ".jpg"
    out = dest_no_ext.with_suffix(ext)
    out.write_bytes(bytes(art))
    return out


def _place(src: Path, dest: Path, copy: bool) -> None:
    """Copy or move ``src`` to ``dest`` via a ``.part`` sibling and an atomic
    rename. A cross-drive move is copy-then-delete, so writing straight to
    ``dest`` would leave a truncated book there after an interruption, and
    every later organize would skip it as already in place."""
    if not copy:
        try:
            os.rename(src, dest)  # same drive: already atomic, no .part step
            return
        except OSError:
            pass  # cross-drive (EXDEV) or similar: copy via .part below
    part = dest.with_name(dest.name + ".part")
    shutil.copy2(str(src), str(part))
    os.replace(part, dest)
    if not copy:
        src.unlink()


def apply_plan(entries: list[PlanEntry], out_root: Path, pdf_dir: Optional[Path], write_cover: bool, copy: bool) -> list[str]:
    log: list[str] = []
    for e in entries:
        d = out_root / e.dir
        dest = d / e.m4b_name
        held = (file_asin(dest) if dest.exists() else None) or _sidecar_asin(d / "audible.json")
        if held not in (None, e.asin):
            # The folder already holds a *different* edition (the plan only
            # sees this batch): fall to the ASIN rung rather than overwrite
            # that book's sidecars with this one's metadata.
            e.book, e.why = book_name(e.base, f" [{e.asin}]"), "asin (folder taken)"
            d = out_root / e.dir
            dest = d / e.m4b_name
        d.mkdir(parents=True, exist_ok=True)
        if dest.exists():
            # Still refresh the sidecars: this is what migrates a folder laid
            # out by an older stacks, whose metadata.json was a raw Audible
            # dump that Audiobookshelf read as authoritative (and empty).
            absmeta.write_sidecars(d, e.item)
            log.append(f"SKIP (exists, metadata refreshed): {dest}")
            continue
        _place(e.src, dest, copy)

        if pdf_dir:
            pdf = pdf_dir / f"{e.asin}.pdf"
            if pdf.exists():
                shutil.copy2(str(pdf), str(d / e.pdf_name))

        if write_cover:
            extract_cover(dest, d / "cover")

        # metadata.json in the Audiobookshelf schema + the raw product dump
        # alongside it as audible.json (a name ABS ignores).
        absmeta.write_sidecars(d, e.item)
        log.append(f"{e.dir}/{e.m4b_name}")
    return log
