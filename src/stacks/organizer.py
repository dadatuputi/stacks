"""Lay .m4b files out as <Author>/<Author> - <Title>/ and resolve
author-name collisions and same-book-different-edition collisions.

Disambiguation ladder when author+title collide: base -> +(Narrator) ->
+(Year) -> +[ASIN]. Only as much suffix as needed to make the path unique.
"""

from __future__ import annotations

import os
from collections import Counter, defaultdict
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from mutagen.mp4 import MP4, MP4Cover

from . import absmeta
from .matcher import existing_asin
from .utils import (
    ASIN_IN_NAME,
    NAME_BYTES,
    atomic_copy,
    atomic_write,
    fit_bytes,
    m4b_files,
    read_json,
    release_date,
    same_person,
    sanitize,
    valid_asin,
)


def suggest_aliases(items: list[dict]) -> dict:
    """Group author-name spelling variants into clusters and propose a
    canonical spelling for each. Conservative by design — review the
    output; under-merging is safer than merging two real people."""
    counts: Counter[str] = Counter()
    for it in items:
        for a in absmeta.names(it.get("authors")):
            counts[a] += 1

    clusters: list[list[str]] = []
    for name in sorted(counts, key=lambda n: (-counts[n], n)):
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
        return (has_role, has_hon, -full_words, -counts[n], n)

    out = {}
    for c in clusters:
        if len(c) < 2:
            continue
        canon = min(c, key=canon_rank)
        for n in c:
            if n != canon:
                out[n] = canon
    return out


class AliasFileError(ValueError):
    """``author_aliases.json`` exists but isn't a readable JSON object."""


def load_aliases(path: Path) -> tuple[dict[str, str], list[str]]:
    """``(aliases, ignored)``: the ``"spelling": "canonical name"`` pairs in
    the alias file at ``path``, and the keys of entries that aren't a pair of
    non-blank strings, which are left out. No file means no aliases. The file
    may sit in a shared or synced download folder, so it is read like a
    sidecar (:func:`utils.read_json`: no symlink, size-capped); one that
    can't be read or isn't a JSON object raises :class:`AliasFileError`."""
    if not os.path.lexists(path):
        return {}, []
    data = read_json(path)
    if not isinstance(data, dict):
        raise AliasFileError(
            f"{path}: not a JSON object of author names (invalid JSON, not UTF-8, too large, or a symlink)"
        )
    aliases = {k: v for k, v in data.items() if isinstance(v, str) and k.strip() and v.strip()}
    return aliases, [k for k in data if k not in aliases]


def tag_asin(path: Path) -> str | None:
    """The ASIN in the file's own freeform ASIN tag, if it is a valid one."""
    try:
        tags = MP4(path).tags
    except Exception:  # noqa: BLE001
        return None
    return existing_asin(tags)


def name_asin(path: Path) -> str | None:
    """An ASIN embedded in a stacks download's ``..._<ASIN>.m4b`` filename."""
    m = ASIN_IN_NAME.search(path.name)
    return m.group(1) if m else None


def file_asin(path: Path) -> str | None:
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
    seen_dirs: dict[Path, str | None] = {}
    for root in map(Path, roots):
        if not root.is_dir():
            continue
        for m4b in m4b_files(root, recursive=True):
            folder = m4b.parent
            if folder not in seen_dirs:
                seen_dirs[folder] = _sidecar_asin(folder / "audible.json") if _only_book_in(folder) else None
            asin = tag_asin(m4b) or seen_dirs[folder] or name_asin(m4b)
            if asin and asin not in found:
                found[asin] = m4b
    return found


def _sidecar_asin(path: Path) -> str | None:
    data = read_json(path)
    return valid_asin(data.get("asin"), strip=True) if isinstance(data, dict) else None


def _only_book_in(folder: Path) -> bool:
    """A sidecar names one book, so trust it only for a one-.m4b folder."""
    return len(m4b_files(folder)) == 1


def sidecar_targets(root: Path, by_asin: dict) -> tuple[list[tuple[Path, dict]], list[Path], list[Path]]:
    """Which folders under ``root`` can take Audiobookshelf sidecars.

    Returns ``(targets, unmatched, mixed)``: ``(folder, item)`` pairs for
    folders whose .m4b files are all one known book; .m4b files with no ASIN
    match; and folders holding several different books, where one folder-wide
    ``metadata.json`` would describe only whichever book was written last.
    ``root`` itself is a target only when it is a single book's folder, as
    for ``stacks metadata Author/Book``: no subfolder at all (a book folder
    with an ``Extras/`` folder is skipped too, as a precaution) and no loose
    .m4b that doesn't match. A library root never is: a sidecar there would
    sit at the top of the library, where Audiobookshelf reads it for no one
    book, so loose books in it are reported with the mixed folders however
    many there are."""
    by_folder: dict[Path, set] = defaultdict(set)
    unmatched: list[Path] = []
    top = Path(root)
    files = m4b_files(root, recursive=True)
    for m4b in files:
        asin = file_asin(m4b)
        if asin and asin in by_asin:
            by_folder[m4b.parent].add(asin)
        else:
            unmatched.append(m4b)
    # the top is one book's folder only with no subfolder (an Extras/ one
    # too, as a precaution) and no loose .m4b that isn't that book
    top_mixed = (
        any(m4b.parent != top for m4b in files) or _has_subfolders(top) or any(m4b.parent == top for m4b in unmatched)
    )
    targets = [
        (f, by_asin[next(iter(a))])
        for f, a in sorted(by_folder.items())
        if len(a) == 1 and not (f == top and top_mixed)
    ]
    mixed = [f for f, a in sorted(by_folder.items()) if len(a) > 1 or (f == top and top_mixed)]
    return targets, unmatched, mixed


def _has_subfolders(folder: Path) -> bool:
    """Whether ``folder`` has a subfolder not named with a leading dot: books
    there that aren't .m4b (an mp3 folder) still make it a library root."""
    try:
        return any(not p.name.startswith(".") and p.is_dir() for p in folder.iterdir())
    except OSError:
        return False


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
        authors = [aliases.get(a, a) for a in absmeta.names(it.get("authors"))]
        author = sanitize(authors[0] if authors else "Unknown Author", 60)
        title = sanitize(it.get("title") or asin, 90)
        narrators = absmeta.names(it.get("narrators"))
        year = release_date(it)[0] or ""
        entries.append(
            PlanEntry(
                src=p,
                asin=asin,
                item=it,
                author=author,
                title=title,
                narrators=narrators,
                year=year,
                base=f"{author} - {title}",
            )
        )

    groups: dict[tuple, list[PlanEntry]] = defaultdict(list)
    for e in entries:
        groups[(e.author, e.base)].append(e)

    for (_author, base), grp in groups.items():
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
                for e, n in zip(grp, names, strict=True):
                    e.book, e.why = n, level
                break
        else:
            for e in grp:
                e.book, e.why = book_name(base, f" [{e.asin}]"), "asin (fallback)"

    return entries


def extract_cover(m4b_path: Path, dest_no_ext: Path) -> Path | None:
    try:
        t: Mapping[str, Any] = MP4(m4b_path).tags or {}
    except Exception:  # noqa: BLE001
        return None
    if "covr" not in t:
        return None
    art = t["covr"][0]
    ext = ".png" if getattr(art, "imageformat", None) == MP4Cover.FORMAT_PNG else ".jpg"
    return atomic_write(dest_no_ext.with_suffix(ext), bytes(art))


def _place(src: Path, dest: Path, copy: bool) -> str | None:
    """Copy or move ``src`` to ``dest`` via a ``.part`` sibling and an atomic
    rename. A cross-drive move is copy-then-delete, so writing straight to
    ``dest`` would leave a truncated book there after an interruption, and
    every later organize would skip it as already in place.

    Returns why the original couldn't be removed after a cross-drive move
    (the book is in place all the same), else None."""
    if not copy:
        try:
            os.rename(src, dest)  # same drive: already atomic, no .part step
            return None
        except OSError:
            pass  # cross-drive (EXDEV) or similar: copy via .part below
    # the .part is created exclusively (never through a planted symlink),
    # fsynced, then renamed over dest
    atomic_copy(src, dest, part=dest.name + ".part")
    if not copy:
        try:
            src.unlink()
        except OSError as e:
            return _os_error(e)
    return None


def _taken(d: Path, dest: Path, asin: str) -> bool:
    """Whether destination folder ``d`` already holds a book other than
    ``asin``, so ``dest`` must not be written there.

    Any .m4b in ``d`` other than ``dest`` must carry ``asin`` (tag or name),
    the rule :func:`_only_this_book_in` applies: Audiobookshelf reads every
    audio file in a folder as one book, so a renamed or unidentifiable file
    beside it would merge the two. ``dest`` itself is identified by its tag or
    name, else the folder's ``audible.json``, else its ``metadata.json``. That
    last one matters for a folder laid out by stacks before 2026-08-27: no
    ``audible.json``, a raw-dump ``metadata.json``, and often an .m4b with
    neither tag nor ``_ASIN`` name. Both that dump and the ABS schema carry
    ``asin``."""
    if any(file_asin(m4b) != asin for m4b in m4b_files(d) if m4b != dest):
        return True
    occupied = os.path.lexists(dest)
    held = (
        (file_asin(dest) if occupied else None)
        or _sidecar_asin(d / absmeta.RAW_FILENAME)
        or _sidecar_asin(d / absmeta.ABS_FILENAME)
    )
    return (occupied or held is not None) and held != asin


def _stray(d: Path, dest: Path, asin: str) -> bool:
    """Whether folder ``d`` already holds ``asin``'s book under another file
    name: ``dest`` isn't there, the folder's sidecars name ``asin`` (and no
    other book), and every .m4b in it has no ASIN of its own. Placing the
    book in its ``[ASIN]`` folder instead would make Audiobookshelf show it
    twice. A file with another ASIN means another book, so :func:`_taken`
    still applies. ``--redownload`` (``replace``) into such a folder skips
    too: a file with no ASIN is never a copy :func:`organized_copies` finds,
    so there is nothing it may replace."""
    others = [m4b for m4b in m4b_files(d) if m4b != dest]
    sidecars = {_sidecar_asin(d / name) for name in (absmeta.RAW_FILENAME, absmeta.ABS_FILENAME)} - {None}
    return (
        bool(others)
        and not os.path.lexists(dest)
        and sidecars == {asin}
        and all(file_asin(m4b) is None for m4b in others)
    )


#: :func:`apply_plan` log prefixes the CLI and the menu show as warnings.
SKIPPED = "SKIP (destination holds another book): "
#: A folder that holds this book already, under another file name (see :func:`_stray`).
STRAY = "SKIP (book already there under another name): "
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
    return [line for line in log if line.startswith((SKIPPED, STRAY, KEPT, WARNED, FAILED))]


def failures(log: list[str]) -> list[str]:
    """The :func:`apply_plan` log lines that are real failures (a book that
    couldn't be placed, sidecars that couldn't be written), as opposed to
    books skipped, sidecars kept or a missing cover/PDF."""
    return [line for line in log if line.startswith(FAILED)]


def skipped_count(log: list[str]) -> int:
    """Books :func:`apply_plan` left where they were (not organized)."""
    return sum(line.startswith((SKIPPED, STRAY, UNPLACED)) for line in log)


def _same_file(a: Path, b: Path) -> bool:
    try:
        return os.path.samefile(a, b)
    except OSError:
        return False


def organized_copies(out_root: Path, asins, exclude=()) -> dict[str, list[Path]]:
    """ASIN -> every .m4b already filed in a book folder under ``out_root``
    (anywhere below the top: a narrator, year or ``[ASIN]`` folder counts),
    for the books in ``asins``. Only the file's own ASIN (tag, else name)
    counts, never a sidecar: these are the copies ``replace`` may overwrite.
    Files that are one of ``exclude`` (the batch's own new downloads, which
    may sit inside the out tree) are never a copy.

    The tag is read for every file: it outranks the name, so a renamed file
    whose name carries this ASIN may be another book, and a file named for
    another ASIN may be this one."""
    wanted = set(asins)
    top = Path(out_root)
    found: dict[str, list[Path]] = {}
    if not wanted or not top.is_dir():
        return found
    exclude = [Path(x) for x in exclude]
    for m4b in m4b_files(top, recursive=True):
        if m4b.parent == top or m4b.is_symlink():
            continue
        asin = file_asin(m4b)
        if asin is not None and asin in wanted and not any(_same_file(m4b, x) for x in exclude):
            found.setdefault(asin, []).append(m4b)
    return found


def _only_this_book_in(folder: Path, asin: str) -> bool:
    """``folder`` is ``asin``'s alone, so a replace may rewrite its sidecars
    and cover: every .m4b in it carries ``asin``, its sidecars name no other
    book (another book there may not be an .m4b), and it has no subfolders
    (the rule :func:`sidecar_targets` applies to the folder it is given)."""
    return (
        all(file_asin(m4b) == asin for m4b in m4b_files(folder))
        and all(_sidecar_asin(folder / name) in (None, asin) for name in (absmeta.RAW_FILENAME, absmeta.ABS_FILENAME))
        and not _has_subfolders(folder)
    )


def apply_plan(
    entries: list[PlanEntry],
    out_root: Path,
    pdf_dir: Path | None,
    write_cover: bool,
    copy: bool,
    force: bool = False,
    replace: bool = False,
) -> list[str]:
    """Place each planned book and write its sidecars. ``force`` replaces a
    ``metadata.json`` that stacks did not write (see
    :func:`absmeta.write_sidecars`). ``replace`` puts the source over a copy
    of the same book already in place (``download --redownload``), instead
    of leaving the source where it was. The copy replaced is the one filed
    anywhere under ``out_root`` whose own ASIN tag (or name) is this book's
    (see :func:`organized_copies`); a sidecar alone never allows it. It is
    replaced only when it is the one such copy that sits in a folder of its
    own (no other book's .m4b or sidecars in it, and no subfolder: another
    book's sidecars and cover would be overwritten); otherwise the copies are
    left, the source stays where it is, and a ``WARNED`` line says why.

    A filesystem error for one book is logged and the run goes on, so the
    log of books already moved is never lost: a book that couldn't be placed
    is an ``UNPLACED`` failure, a PDF or cover that couldn't be written a
    ``WARNED`` line."""
    log: list[str] = []
    copies = organized_copies(out_root, {e.asin for e in entries}, exclude=[e.src for e in entries]) if replace else {}
    for e in entries:
        try:
            _apply_one(e, out_root, pdf_dir, write_cover, copy, force, replace, copies.get(e.asin, []), log)
        except OSError as err:
            log.append(
                f"{UNPLACED}{out_root / e.dir / e.m4b_name}: couldn't {'copy' if copy else 'move'} "
                f"{e.src.name} there ({_os_error(err)})"
            )
    return log


def _rel(p: Path, root: Path) -> str:
    try:
        return p.relative_to(root).as_posix()
    except ValueError:
        return str(p)


def _old_copy(e: PlanEntry, out_root: Path, copies: list[Path], log: list[str]) -> tuple[Path | None, bool]:
    """``(copy, found)``: the one organized copy of ``e``'s book that may be
    replaced, if any, and whether any copy was found at all. Each copy that
    can't be replaced is logged as a ``WARNED`` line."""
    if not copies:
        return None, False
    eligible = []
    for c in copies:
        if _only_this_book_in(c.parent, e.asin):
            eligible.append(c)
        else:
            log.append(
                f"{WARNED}old copy at {_rel(c, out_root)} shares a folder with other books; not replaced "
                f"(the new download stays at {e.src})"
            )
    if len(eligible) == 1:
        return eligible[0], True
    if eligible:
        log.append(
            f"{WARNED}{len(eligible)} copies of {e.asin} are filed; not replaced: "
            + ", ".join(_rel(c, out_root) for c in eligible)
            + f" (the new download stays at {e.src})"
        )
    return None, True


#: What a book folder stacks laid out holds besides the .m4b.
_LEFTOVERS = {absmeta.ABS_FILENAME, absmeta.RAW_FILENAME, absmeta.DIGEST_FILENAME, "cover.jpg", "cover.png"}


def _sidecars_only(folder: Path, asin: str) -> bool:
    """``folder`` holds nothing but stacks' sidecars (and cover) for ``asin``:
    a book folder whose .m4b just moved out, as when a newer stacks names
    the book's folder differently. Reported, never deleted."""
    try:
        names = {p.name for p in folder.iterdir()}
    except OSError:
        return False
    return (
        absmeta.RAW_FILENAME in names
        and names <= _LEFTOVERS
        and _sidecar_asin(folder / absmeta.RAW_FILENAME) == asin
        and not any((folder / n).is_symlink() or (folder / n).is_dir() for n in names)
    )


def _apply_one(
    e: PlanEntry,
    out_root: Path,
    pdf_dir: Path | None,
    write_cover: bool,
    copy: bool,
    force: bool,
    replace: bool,
    copies: list[Path],
    log: list[str],
) -> None:
    """Place one book. With ``replace``, ``copies`` are the copies of this
    book already filed under ``out_root`` (see :func:`organized_copies`):
    the fresh file goes over the one that may be replaced (see
    :func:`_old_copy`), wherever it is, rather than beside it. If copies
    exist but none may be replaced, the fresh file stays where it is."""
    old_copy, found = _old_copy(e, out_root, copies, log) if replace else (None, False)
    if found and old_copy is None:
        return
    replaced = old_copy is not None
    if old_copy is not None:
        d, dest = old_copy.parent, old_copy
    else:
        d = out_root / e.dir
        dest = d / e.m4b_name
        if _taken(d, dest, e.asin) and not _stray(d, dest, e.asin):
            # The folder already holds a *different* edition (the plan only
            # sees this batch), or a book that can't be identified: fall to
            # the ASIN rung rather than put this book's sidecars beside it.
            e.book, e.why = book_name(e.base, f" [{e.asin}]"), "asin (folder taken)"
            d = out_root / e.dir
            dest = d / e.m4b_name
            if _taken(d, dest, e.asin) and not _stray(d, dest, e.asin):
                log.append(f"{SKIPPED}{dest}")
                return
        if _stray(d, dest, e.asin):
            log.append(f"{STRAY}{d}: its sidecars name {e.asin} and its .m4b has no ASIN; {e.src} not placed")
            return
        d.mkdir(parents=True, exist_ok=True)
        if os.path.lexists(dest):
            # The same book, already in place. Still refresh the sidecars:
            # this is what migrates a folder laid out by an older stacks,
            # whose metadata.json was a raw Audible dump that Audiobookshelf
            # read as authoritative (and empty).
            how = _sidecars(d, e.item, force, log)
            log.append(f"SKIP (exists, metadata {how}): {dest}")
            if replace and not _same_file(e.src, dest):
                # only a sidecar says the file there is this book: never
                # overwrite on that alone
                log.append(
                    f"{WARNED}{dest}: not replaced: couldn't confirm the file there is this book "
                    f"({e.asin}); the new download stays at {e.src}"
                )
            return
    # _place renames over an old copy: it's there until the new one is
    left = _place(e.src, dest, copy)
    if left:
        log.append(f"{WARNED}{e.src}: placed at {dest}, but the original couldn't be removed ({left})")
    elif not copy and _sidecars_only(e.src.parent, e.asin) and not _same_file(e.src.parent, d):
        log.append(
            f"{WARNED}{e.src.parent}: now holds only stacks' sidecars for {e.asin} "
            f"(the book moved to {e.dir}); delete the folder if you don't need it"
        )

    if pdf_dir:
        pdf = pdf_dir / f"{e.asin}.pdf"
        if pdf.is_file():
            target = dest.with_suffix(".pdf")
            try:
                atomic_copy(pdf, target)
            except OSError as err:
                log.append(f"{WARNED}{target}: couldn't copy the companion PDF ({_os_error(err)})")

    if write_cover:
        try:
            extract_cover(dest, d / "cover")
        except OSError as err:
            log.append(f"{WARNED}{d}: couldn't write the cover image ({_os_error(err)})")

    # metadata.json in the Audiobookshelf schema + the raw product dump
    # alongside it as audible.json (a name ABS ignores).
    _sidecars(d, e.item, force, log)
    where = dest.relative_to(out_root).as_posix() if replaced else f"{e.dir}/{e.m4b_name}"
    log.append(where + (" (replaced the copy already there)" if replaced else ""))


def write_metadata(
    targets: list[tuple[Path, dict]], force: bool = False
) -> tuple[int, list[Path], list[tuple[Path, str]]]:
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
