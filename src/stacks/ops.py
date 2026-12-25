"""The operations behind both front ends.

``cli.py`` and ``interactive.py`` each gather inputs their own way (flags or
prompts) and print the result with the shared renderers in ``ui.py``; the
work itself, and the decision of what counts as a failure, happens once,
here. Each function returns a result object rather than printing, so the
two front ends can't drift apart again.

Nothing here prompts, prints or exits.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from . import api, audit as audit_mod, matcher, organizer, tagger

#: Called once per item processed, to advance a progress bar.
Tick = Callable[[], None] | None


def _tick(on_item: Tick) -> None:
    if on_item:
        on_item()


# ---------------------------------------------------------------- enrich


@dataclass
class EnrichRow:
    """One file of an enrich run. ``item`` is None when it matched no book;
    ``how`` is then the reason. ``error`` is set when tagging failed;
    ``skipped`` when the file wasn't looked at (a symlink)."""

    file: Path
    how: str
    item: dict | None = None
    changes: list[str] = field(default_factory=list)
    error: str | None = None
    skipped: bool = False


@dataclass
class EnrichResult:
    rows: list[EnrichRow] = field(default_factory=list)

    @property
    def matched(self) -> int:
        return sum(r.item is not None for r in self.rows)

    @property
    def unmatched(self) -> list[EnrichRow]:
        return [r for r in self.rows if r.item is None and not r.skipped]

    @property
    def skipped(self) -> list[EnrichRow]:
        return [r for r in self.rows if r.skipped]

    @property
    def failed(self) -> list[EnrichRow]:
        return [r for r in self.rows if r.error is not None]


#: Why enrich and organize leave a symlinked .m4b alone.
SYMLINK = "symlink, not followed"


def enrich(files: list[Path], items: list[dict], opts: tagger.TagOptions, on_item: Tick = None) -> EnrichResult:
    """Match each file to a library item and stamp its tags. One file that
    can't be tagged (read-only, disk full) doesn't stop the run.

    A symlinked file is skipped, not followed: enrich writes in place, and a
    link in a shared library folder could point at any file the user can
    write, inside the folder or not. ``utils.m4b_files`` still lists links,
    since the read-only callers and organize's on-disk checks want them."""
    by_asin, by_title = matcher.build_index(items)
    result = EnrichResult()
    for f in files:
        if f.is_symlink():
            result.rows.append(
                EnrichRow(
                    file=f, how=f"{SYMLINK}: run enrich on the folder holding the file it points to", skipped=True
                )
            )
            _tick(on_item)
            continue
        match = matcher.match_file(f, by_asin, by_title)
        row = EnrichRow(file=f, how=match.how, item=match.item)
        if match.item is not None:
            try:
                row.changes = tagger.stamp(f, match.item, opts)
            except Exception as e:  # noqa: BLE001 — one bad file mustn't stop the run
                row.error = str(e)
        result.rows.append(row)
        _tick(on_item)
    return result


# --------------------------------------------------------------- organize


@dataclass
class OrganizePlan:
    entries: list[organizer.PlanEntry]
    #: files whose ASIN (tag or filename) is missing or not in the library
    unmatched: list[Path]
    #: symlinked files, left in place with their reason (as enrich does)
    skipped: list[tuple[Path, str]] = field(default_factory=list)


def plan_organize(files: list[Path], items: list[dict], aliases: dict) -> OrganizePlan:
    """Plan where each matched file goes. A symlinked file is skipped, not
    followed: moving the link would leave a relative one dangling in the
    library, and the book reported as organized would have no audio."""
    by_asin = {i["asin"]: i for i in items}
    matched, unmatched, skipped = {}, [], []
    for p in files:
        if p.is_symlink():
            skipped.append((p, f"{SYMLINK}: organize the folder holding the file it points to"))
            continue
        asin = organizer.file_asin(p)
        if asin and asin in by_asin:
            matched[p] = asin
        else:
            unmatched.append(p)
    return OrganizePlan(organizer.plan(by_asin, matched, aliases) if matched else [], unmatched, skipped)


@dataclass
class OrganizeResult:
    """:func:`organizer.apply_plan`'s log, read the way both front ends need it."""

    entries: list[organizer.PlanEntry]
    log: list[str]

    @property
    def problems(self) -> list[str]:
        return organizer.problems(self.log)

    @property
    def failures(self) -> list[str]:
        return organizer.failures(self.log)

    @property
    def organized(self) -> int:
        return len(self.entries) - organizer.skipped_count(self.log)


def apply_organize(
    entries: list[organizer.PlanEntry],
    out_root: Path,
    pdf_dir: Path | None,
    *,
    write_cover: bool = True,
    copy: bool = False,
    force: bool = False,
    replace: bool = False,
) -> OrganizeResult:
    log = organizer.apply_plan(
        entries, out_root, pdf_dir, write_cover=write_cover, copy=copy, force=force, replace=replace
    )
    return OrganizeResult(entries, log)


# --------------------------------------------------------------- metadata


@dataclass
class MetadataResult:
    targets: list[tuple[Path, dict]]
    unmatched: list[Path]
    mixed: list[Path]
    written: int = 0
    kept: list[Path] = field(default_factory=list)
    failed: list[tuple[Path, str]] = field(default_factory=list)


def write_metadata(root: Path, items: list[dict], force: bool = False) -> MetadataResult:
    """Write Audiobookshelf sidecars into every one-book folder under ``root``."""
    targets, unmatched, mixed = organizer.sidecar_targets(root, {i["asin"]: i for i in items})
    written, kept, failed = organizer.write_metadata(targets, force=force)
    return MetadataResult(targets, unmatched, mixed, written, kept, failed)


# ------------------------------------------------------------------ pdfs


@dataclass
class PdfResult:
    out_dir: Path
    fetched: int = 0
    #: books with no companion PDF at all
    none: int = 0
    failed: list[tuple[str, str]] = field(default_factory=list)  # (title, reason)

    @property
    def tried(self) -> int:
        return self.fetched + len(self.failed)


def fetch_pdfs(auth: Any, items: list[dict], out_dir: Path, on_item: Tick = None) -> PdfResult:
    """Fetch the companion PDF of each item that has one into
    ``out_dir/<ASIN>.pdf``."""
    out_dir.mkdir(parents=True, exist_ok=True)
    result = PdfResult(out_dir)
    for item in items:
        if not item.get("pdf_url"):
            result.none += 1
        else:
            got, reason = api.fetch_companion_pdf(auth, item, out_dir / f"{item['asin']}.pdf")
            if got:
                result.fetched += 1
            else:
                result.failed.append((item.get("title", item["asin"]), reason))
        _tick(on_item)
    return result


# ----------------------------------------------------------------- audit


@dataclass
class AuditResult:
    rows: list[dict]
    summary: dict


def audit(directory: Path) -> AuditResult:
    """A read-only report on every ``.m4b`` under ``directory``."""
    rows = audit_mod.audit_dir(directory)
    return AuditResult(rows, audit_mod.summarize(rows))
