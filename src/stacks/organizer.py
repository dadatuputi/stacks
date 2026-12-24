"""Lay .m4b files out as <Author>/<Author> - <Title>/ and resolve
author-name collisions and same-book-different-edition collisions.

Disambiguation ladder when author+title collide: base -> +(Narrator) ->
+(Year) -> +[ASIN]. Only as much suffix as needed to make the path unique.
"""

from __future__ import annotations

import json
import os
from collections import Counter, defaultdict
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

from mutagen.mp4 import MP4

from . import absmeta
from .matcher import existing_asin
from .utils import (
    ASIN_IN_NAME, NAME_BYTES, atomic_copy, atomic_write, fit_bytes, read_json,
    release_date, sanitize, same_person, valid_asin, write_json,
)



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


def write_suggested_aliases(path: Path, suggested: dict) -> Path:
    """Write :func:`suggest_aliases`' output for review, atomically."""
    return write_json(path, suggested)


def tag_asin(path: Path) -> Optional[str]:
    """The ASIN in the file's own freeform ASIN tag, if it is a valid one."""
    try:
        tags = MP4(path).tags
    except Exception:  # noqa: BLE001
        return None
    return existing_asin(tags)


def name_asin(path: Path) -> Optional[str]:
    """An ASIN embedded in a stacks download's ``..._<ASIN>.m4b`` filename."""
    m = ASIN_IN_NAME.search(path.name)
    return m.group(1) if m else None


def file_asin(path: Path) -> Optional[str]:
    """ASIN from the file's tag, else from its filename."""
    return tag_asin(path) or name_asin(path)


def asins_on_disk(roots) -> dict[str, Path]:
    """Map ASIN -> .m4b for every book already under ``roots`` (searched
    recursively), so a download can skip books that were since organized
    into ``Author/Title/`` folders under another name.

    The file's own ASIN tag wins; then its book folder's ``audible.json``
    sidecar (present for anything ``stacks organize`` laid out, trusted only
    in a one-book folder); then an ASIN in its filename. A sidecar describes
    the folder, not the file — a file swapped in by hand keeps its own tag —
    so it never overrides the tag. Invalid values and unreadable files are
    ignored."""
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
            asin = tag_asin(m4b) or seen_dirs[folder] or name_asin(m4b)
            if asin and asin not in found:
                found[asin] = m4b
    return found


def _sidecar_asin(path: Path) -> Optional[str]:
    data = read_json(path)
    return valid_asin(data.get("asin"), strip=True) if isinstance(data, dict) else None


def _only_book_in(folder: Path) -> bool:
    """A sidecar names one book, so trust it only for a one-.m4b folder."""
    return sum(1 for p in folder.glob("*.m4b") if not p.name.startswith(".")) == 1


def sidecar_targets(root: Path, by_asin: dict) -> tuple[list[tuple[Path, dict]], list[Path], list[Path]]:
    """Which folders under ``root`` can take Audiobookshelf sidecars.

    Returns ``(targets, unmatched, mixed)``: ``(folder, item)`` pairs for
    folders whose .m4b files are all one known book; .m4b files with no ASIN
    match; and folders holding several different books, where one folder-wide
    ``metadata.json`` would describe only whichever book was written last.
    ``root`` itself is never a target: a sidecar there would sit at the top
    of the library, where Audiobookshelf reads it for no one book, so loose
    books in it are reported with the mixed folders however many there are."""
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
    top = Path(root)
    targets = [(f, by_asin[next(iter(a))]) for f, a in sorted(by_folder.items()) if len(a) == 1 and f != top]
    mixed = [f for f, a in sorted(by_folder.items()) if len(a) > 1 or f == top]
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
        if not valid_asin(asin) or asin not in by_asin:
            continue  # an ASIN names the [ASIN] folder rung: never let junk in
        it = by_asin[asin]
        raw_authors = [a["name"] for a in it.get("authors") or []]
        authors = [aliases.get(a, a) for a in raw_authors]
        author = sanitize(authors[0] if authors else "Unknown Author", 60)
        title = sanitize(it.get("title") or asin, 90)
        narrators = [n["name"] for n in it.get("narrators") or []]
        year = release_date(it)[0] or ""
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
    return atomic_write(dest_no_ext.with_suffix(ext), bytes(art))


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
    # the .part is created exclusively (never through a planted symlink),
    # fsynced, then renamed over dest
    atomic_copy(src, dest, part=dest.name + ".part")
    if not copy:
        src.unlink()


def _held(d: Path, dest: Path) -> tuple[bool, Optional[str]]:
    """``(occupied, asin)`` for a destination folder: whether it already holds
    a book (the .m4b, or a sidecar naming one), and that book's ASIN if
    known — from the file's tag or name, else the folder's ``audible.json``,
    else its ``metadata.json``. That last one matters for a folder laid out
    by stacks before 2026-08-27: no ``audible.json``, a raw-dump
    ``metadata.json``, and often an .m4b with neither tag nor ``_ASIN`` name.
    Both that dump and the ABS schema carry ``asin``."""
    occupied = os.path.lexists(dest)
    asin = ((file_asin(dest) if occupied else None) or _sidecar_asin(d / absmeta.RAW_FILENAME)
            or _sidecar_asin(d / absmeta.ABS_FILENAME))
    return occupied or asin is not None, asin


#: :func:`apply_plan` log prefixes the CLI and the menu show as warnings.
SKIPPED = "SKIP (destination holds another book): "
KEPT = "KEPT "
#: An extra the book was placed without (its companion PDF, cover.jpg).
WARNED = "WARN "
#: Failures of the run. A book that couldn't be placed at all gets
#: ``UNPLACED``, which starts with ``FAILED`` so it counts as one.
FAILED = "ERROR "
UNPLACED = FAILED + "(not organized) "


def _os_error(e: OSError) -> str:
    return e.strerror or type(e).__name__


def _sidecars(d: Path, item: dict, force: bool, log: list[str]) -> str:
    """Write one folder's sidecars, and say how it went: ``"refreshed"``,
    ``"kept"`` (an existing metadata.json stacks didn't write was left
    alone) or ``"failed"``. A filesystem error (read-only share, full disk,
    permissions) is logged and the run goes on to the next book."""
    try:
        result = absmeta.write_sidecars(d, item, force=force)
    except OSError as e:
        log.append(f"{FAILED}{d}: couldn't write metadata.json/audible.json ({_os_error(e)})")
        return "failed"
    if result.metadata is None:
        log.append(f"{KEPT}{d / absmeta.ABS_FILENAME}: {result.kept}")
        return "kept"
    return "refreshed"


def problems(log: list[str]) -> list[str]:
    """The :func:`apply_plan` log lines worth a warning: books skipped or not
    placed, sidecars kept or not written, extras that couldn't be written."""
    return [line for line in log if line.startswith((SKIPPED, KEPT, WARNED, FAILED))]


def failures(log: list[str]) -> list[str]:
    """The :func:`apply_plan` log lines that are real failures (a book that
    couldn't be placed, sidecars that couldn't be written), as opposed to
    books skipped, sidecars kept or a missing cover/PDF."""
    return [line for line in log if line.startswith(FAILED)]


def skipped_count(log: list[str]) -> int:
    """Books :func:`apply_plan` left where they were (not organized)."""
    return sum(line.startswith((SKIPPED, UNPLACED)) for line in log)


def _same_file(a: Path, b: Path) -> bool:
    try:
        return os.path.samefile(a, b)
    except OSError:
        return False


def apply_plan(entries: list[PlanEntry], out_root: Path, pdf_dir: Optional[Path], write_cover: bool, copy: bool,
               force: bool = False, replace: bool = False) -> list[str]:
    """Place each planned book and write its sidecars. ``force`` replaces a
    ``metadata.json`` that stacks did not write (see
    :func:`absmeta.write_sidecars`). ``replace`` puts the source over a copy
    of the same book already in place (``download --redownload``), instead
    of leaving the source where it was.

    A filesystem error for one book is logged and the run goes on, so the
    log of books already moved is never lost: a book that couldn't be placed
    is an ``UNPLACED`` failure, a PDF or cover that couldn't be written a
    ``WARNED`` line."""
    log: list[str] = []
    for e in entries:
        try:
            _apply_one(e, out_root, pdf_dir, write_cover, copy, force, replace, log)
        except OSError as err:
            log.append(f"{UNPLACED}{out_root / e.dir / e.m4b_name}: couldn't {'copy' if copy else 'move'} "
                       f"{e.src.name} there ({_os_error(err)})")
    return log


def _apply_one(e: PlanEntry, out_root: Path, pdf_dir: Optional[Path], write_cover: bool, copy: bool,
               force: bool, replace: bool, log: list[str]) -> None:
    d = out_root / e.dir
    dest = d / e.m4b_name
    occupied, held = _held(d, dest)
    if occupied and held != e.asin:
        # The folder already holds a *different* edition (the plan only
        # sees this batch), or a book that can't be identified: fall to
        # the ASIN rung rather than put this book's sidecars beside it.
        e.book, e.why = book_name(e.base, f" [{e.asin}]"), "asin (folder taken)"
        d = out_root / e.dir
        dest = d / e.m4b_name
        occupied, held = _held(d, dest)
        if occupied and held != e.asin:
            log.append(f"{SKIPPED}{dest}")
            return
    d.mkdir(parents=True, exist_ok=True)
    replaced = False
    if os.path.lexists(dest):
        if not replace or _same_file(e.src, dest):
            # The same book, already in place. Still refresh the sidecars:
            # this is what migrates a folder laid out by an older stacks,
            # whose metadata.json was a raw Audible dump that Audiobookshelf
            # read as authoritative (and empty).
            how = _sidecars(d, e.item, force, log)
            log.append(f"SKIP (exists, metadata {how}): {dest}")
            return
        replaced = True  # _place renames over it: the old copy is there until the new one is
    _place(e.src, dest, copy)

    if pdf_dir:
        pdf = pdf_dir / f"{e.asin}.pdf"
        if pdf.is_file():
            try:
                atomic_copy(pdf, d / e.pdf_name)
            except OSError as err:
                log.append(f"{WARNED}{d / e.pdf_name}: couldn't copy the companion PDF ({_os_error(err)})")

    if write_cover:
        try:
            extract_cover(dest, d / "cover")
        except OSError as err:
            log.append(f"{WARNED}{d}: couldn't write the cover image ({_os_error(err)})")

    # metadata.json in the Audiobookshelf schema + the raw product dump
    # alongside it as audible.json (a name ABS ignores).
    _sidecars(d, e.item, force, log)
    log.append(f"{e.dir}/{e.m4b_name}" + (" (replaced the copy already there)" if replaced else ""))


def write_metadata(targets: list[tuple[Path, dict]],
                   force: bool = False) -> tuple[int, list[Path], list[tuple[Path, str]]]:
    """Write sidecars for :func:`sidecar_targets`' ``(folder, item)`` pairs.
    Returns ``(written, kept, failed)``: how many folders got sidecars, the
    ``metadata.json`` files left alone because stacks didn't write them
    (``force`` replaces those too), and ``(folder, reason)`` for each folder
    whose sidecars couldn't be written — one bad folder doesn't stop the run."""
    kept: list[Path] = []
    failed: list[tuple[Path, str]] = []
    for folder, item in targets:
        try:
            result = absmeta.write_sidecars(folder, item, force=force)
        except OSError as e:
            failed.append((folder, _os_error(e)))
            continue
        if result.metadata is None:
            kept.append(folder / absmeta.ABS_FILENAME)
    return len(targets) - len(failed), kept, failed
