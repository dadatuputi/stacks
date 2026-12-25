"""Shared visual language: theme, banner, panels, tables, and progress bars.

Everything "snazzy" about the CLI lives here so the rest of the codebase can
stay boring and testable.
"""

from __future__ import annotations

import random
import sys
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from pathlib import Path

import pyfiglet
from rich.console import Console
from rich.markup import escape
from rich.panel import Panel
from rich.progress import (
    BarColumn,
    DownloadColumn,
    Progress,
    SpinnerColumn,
    TextColumn,
    TimeRemainingColumn,
    TransferSpeedColumn,
)
from rich.table import Table
from rich.text import Text
from rich.theme import Theme
from rich.traceback import Traceback

from . import config
from .doctor import worst_status
from .utils import INVISIBLE

THEME = {
    "accent": "bold #7dd3fc",
    "accent2": "bold #c084fc",
    "success": "bold #4ade80",
    "warn": "bold #fbbf24",
    "danger": "bold #f87171",
    "dim": "grey58",
    "title": "bold #f0abfc",
}

console = Console(theme=Theme(THEME), highlight=False)

# C0 and C1 control characters, and DEL, minus tab and newline. Rich drops only
# a few of these itself (BEL, BS, VT, FF, CR); ESC and CSI would otherwise
# reach the terminal and let a crafted title or file name clear the screen,
# move the cursor or rewrite earlier output. Plus the same bidi and
# zero-width characters sanitize() keeps out of file names, which would let
# a title display other than it reads.
_CONTROL = dict.fromkeys(
    [*(c for c in [*range(0x20), *range(0x7F, 0xA0)] if c not in (0x09, 0x0A)), *map(ord, INVISIBLE)]
)


def strip_control(s) -> str:
    """``str(s)`` without terminal control characters or invisible bidi and
    zero-width characters, for text Rich prints literally (``markup=False``,
    ``Text``, progress labels)."""
    return str(s).translate(_CONTROL)


def plain(s) -> str:
    """Make an untrusted value safe to put inside a Rich markup string:
    control characters removed and ``[`` escaped, so a title like ``[/i]``
    neither breaks the markup nor styles the output. Apply it to anything
    that came from outside: metadata, file names, paths, error text, ffmpeg
    output."""
    return escape(strip_control(s))


def literal(s, style: str = "") -> Text:
    """An untrusted value as a ``Text`` that prints exactly as it is, minus
    control characters. Use it for table cells and other places where the
    value stands alone: ``plain`` doubles a trailing backslash (so that a
    closing tag after it stays a tag), which shows when nothing follows."""
    return Text(strip_control(s), style=style)


def detail_line(name, why, style: str = "") -> Text:
    """An indented ``name: why`` line for lists of skipped or failed items."""
    return Text.assemble("    ", literal(name), ": ", literal(why), style=style)


_BANNER_GRADIENT = ["#7dd3fc", "#a5b4fc", "#c084fc", "#e879f9", "#f0abfc"]


def banner(subtitle: str = "your Audible library, downloaded · decrypted · tagged · shelved") -> None:
    art = pyfiglet.figlet_format("stacks", font="slant")
    lines = [ln for ln in art.splitlines() if ln.strip()]
    n = max(len(lines) - 1, 1)
    for i, line in enumerate(lines):
        color = _BANNER_GRADIENT[int(i / n * (len(_BANNER_GRADIENT) - 1))]
        console.print(Text(line, style=f"bold {color}"))
    console.print(f"  [dim]{subtitle}[/dim]\n")


def print_traceback() -> None:
    """Like ``console.print_exception()`` for the exception being handled,
    but never with locals (they can hold passwords and tokens) and with
    control characters removed from exception messages, which may quote a
    title, a path or ffmpeg's output."""
    trace = Traceback.extract(*sys.exc_info(), show_locals=False)
    for stack in trace.stacks:
        stack.exc_value = strip_control(stack.exc_value)
        if getattr(stack, "notes", None):
            stack.notes = [strip_control(n) for n in stack.notes]
    console.print(Traceback(trace))


def panel(body: str, title: str | Text | None = None, style: str = THEME["accent"]) -> None:
    console.print(Panel.fit(body, title=title, border_style=style, padding=(1, 2)))


def error(message: str) -> None:
    console.print(f"[danger]✗ {message}[/danger]")


def success(message: str) -> None:
    console.print(f"[success]✓ {message}[/success]")


def info(message: str) -> None:
    # [none] closes after the message, as error/success's tags do, so a
    # trailing backslash escaped by plain() renders as one backslash
    console.print(f"[accent]›[/accent] [none]{message}[/none]")


def warn(message: str) -> None:
    console.print(f"[warn]![/warn] [none]{message}[/none]")


def make_table(title: str, columns: Iterable[str]) -> Table:
    table = Table(title=title, title_style="title", header_style="accent", border_style="dim")
    for c in columns:
        table.add_column(c)
    return table


def download_progress() -> Progress:
    """A multi-task progress display suited to N concurrent file downloads."""
    return Progress(
        SpinnerColumn(style="accent"),
        # markup off: the label is a book title, which may contain "[...]"
        TextColumn("{task.fields[label]}", justify="left", markup=False, style="bold"),
        BarColumn(bar_width=28, complete_style="accent2", finished_style="success"),
        TextColumn("[progress.percentage]{task.percentage:>3.0f}%"),
        DownloadColumn(),
        TransferSpeedColumn(),
        TimeRemainingColumn(),
        console=console,
        transient=False,
    )


def step_progress() -> Progress:
    """A simple indeterminate/step progress bar for non-download work
    (tagging, moving files, probing audio, ...)."""
    return Progress(
        SpinnerColumn(style="accent"),
        TextColumn("[bold]{task.description}"),
        BarColumn(bar_width=28, complete_style="accent2", finished_style="success"),
        TextColumn("{task.completed}/{task.total}"),
        console=console,
        transient=False,
    )


@contextmanager
def ticking(task: str, total: int) -> Iterator[Callable[[], None]]:
    """A :func:`step_progress` bar with one task of ``total`` steps; yields
    the function that advances it one step."""
    with step_progress() as p:
        t = p.add_task(task, total=total)
        yield lambda: p.advance(t)


# ------------------------------------------------- shared result renderers
#
# One renderer per operation in ops.py, used by both the CLI and the menu, so
# the two print the same thing. Exit codes stay with the CLI.


def _names(names, limit: int = 5) -> str:
    """``a, b, c`` (escaped) for the first ``limit`` names, then ``(+N more)``."""
    names = [str(n) for n in names]
    shown = ", ".join(plain(n) for n in names[:limit])
    return shown + (f" (+{len(names) - limit} more)" if len(names) > limit else "")


def _shown_path(p: Path, root: Path | None, width: int | None = 50) -> str:
    """``p`` relative to ``root`` (its name when that fails), cut from the
    left to ``width`` characters (if given) so the file name stays visible."""
    try:
        shown = p.relative_to(root).as_posix() if root is not None else p.name
    except ValueError:
        shown = p.name
    return shown if width is None or len(shown) <= width else "…" + shown[-(width - 1) :]


def render_enrich(result, dry_run: bool, root: Path | None = None) -> None:
    """``root`` is the folder enriched: files are shown relative to it, since
    books in an organized library often share a file name."""
    table = make_table("Enrichment plan" if dry_run else "Enrichment results", ["File", "Match", "Changes"])
    for r in result.rows:
        shown = _shown_path(r.file, root)
        if r.skipped:
            table.add_row(literal(shown), "[warn]skipped[/warn]", literal(r.how[:40]))
            continue
        if r.item is None:
            table.add_row(literal(shown), "[danger]no match[/danger]", literal(r.how[:40]))
            continue
        if r.error is not None:
            changed = literal(f"failed: {r.error[:50]}", style="danger")
        else:
            changed = literal(", ".join(r.changes)[:60] or "-")
        table.add_row(literal(shown), literal(r.how, style="success"), changed)
    console.print(table)
    total = len(result.rows) - len(result.skipped)
    (success if result.matched == total else warn)(f"{result.matched}/{total} matched")
    if result.failed:
        warn(f"{len(result.failed)} file(s) couldn't be tagged (read-only? disk full?)")
    if result.unmatched:
        warn(f"{len(result.unmatched)} unmatched:")
        for r in result.unmatched:
            console.print(detail_line(_shown_path(r.file, root, width=None), r.how))
    if result.skipped:
        warn(f"{len(result.skipped)} skipped:")
        for r in result.skipped:
            console.print(detail_line(_shown_path(r.file, root, width=None), r.how))


def render_unmatched_files(unmatched, hint: str) -> None:
    """Files with no ASIN match, before an organize or a metadata run."""
    if unmatched:
        warn(f"{len(unmatched)} file(s) have no ASIN match ({hint}): {_names(p.name for p in unmatched)}")


def render_skipped_files(skipped: list[tuple[Path, str]], root: Path | None) -> None:
    """Files an organize left in place (symlinks), each with its reason."""
    if skipped:
        warn(f"{len(skipped)} skipped:")
        for path, why in skipped:
            console.print(detail_line(_shown_path(path, root, width=None), why))


def render_ignored_aliases(ignored: list[str]) -> None:
    """Entries of the author alias file that aren't a name mapped to a name."""
    if ignored:
        warn(f"ignored {len(ignored)} author alias(es) that don't map a name to a name: {_names(ignored)}")


def render_organize_plan(entries) -> None:
    table = make_table("Organize plan", ["Destination", "Source file"])
    for e in sorted(entries, key=lambda e: str(e.dir)):
        table.add_row(literal(f"{e.dir}/{e.m4b_name}"), literal(e.src.name[:50]))
    console.print(table)


def render_organize(result, out_root) -> None:
    """Skipped books, kept sidecars and a missing cover/PDF are warnings; a
    book that couldn't be placed or a sidecar that couldn't be written is a
    failure, so the summary line is an error then."""
    for line in result.problems:
        warn(plain(line))
    (error if result.failures else success)(f"organized {result.organized} book(s) into {plain(out_root)}")


def render_metadata(result, root, kept_hint: str, enrich_hint: str) -> None:
    if result.kept:
        warn(
            f"{len(result.kept)} metadata.json file(s) differ from what stacks last wrote (edited in Audiobookshelf?) "
            f"— kept; {kept_hint}: {_names(result.kept)}"
        )
    for folder, reason in result.failed:
        warn(f"couldn't write sidecars in {plain(folder)}: {plain(reason)}")
    if result.mixed:
        warn(
            f"skipped {len(result.mixed)} folder(s) that hold, or may hold, more than one book: a folder with "
            f"several books' .m4b files, or the folder you gave when it has subfolders or an unmatched .m4b "
            f"(a book folder with only an Extras/ subfolder is skipped too, as a precaution; organize the books, "
            f"or give each book's own folder): {_names(result.mixed)}"
        )
    render_unmatched_files(result.unmatched, enrich_hint)
    if not result.targets:
        error(f"no matching .m4b files under {plain(root)}")
        return
    (error if result.failed else success)(f"wrote metadata.json + audible.json for {result.written} book(s)")


def render_pdfs(result) -> None:
    where = f"{result.fetched}/{result.tried} PDFs in {plain(result.out_dir)}"
    if result.failed:
        error(f"{where}; {len(result.failed)} failed:")
        for title, reason in result.failed:
            console.print(detail_line(title, reason, style="dim"))
    else:
        success(where)


def render_audit(result, path) -> None:
    s = result.summary
    panel(
        f"[bold]{s['n']}[/bold] files, [danger]{len(s['errors'])}[/danger] unreadable\n"
        f"chapters present: [bold]{s['with_chapters']}/{s['total_files']}[/bold] "
        f"([bold]{s['fully_titled_chapters']}[/bold] fully titled)\n"
        f"cover art: [bold]{s['covers']}/{s['total_files']}[/bold]",
        title=Text.assemble("Audit — ", literal(path)),
    )
    table = make_table("Tag coverage", ["Tag", "Coverage"])
    for label, n in s["tag_coverage"].items():
        style = "success" if n == s["total_files"] else ("warn" if n else "danger")
        table.add_row(literal(label), f"[{style}]{n}/{s['total_files']}[/{style}]")
    console.print(table)
    if s["errors"]:
        warn(f"{len(s['errors'])} unreadable file(s):")
        for name, why in s["errors"][:20]:
            console.print(detail_line(name, why, style="dim"))
    if s["no_chapters"]:
        warn(f"{len(s['no_chapters'])} file(s) with no chapters:")
        for f in s["no_chapters"][:20]:
            console.print(Text.assemble("    ", literal(f), style="dim"))


def render_imported(path, profile: str) -> None:
    """Report an ``auth import``, and that the source file was left in place:
    it is a second copy of a long-lived login (refresh token and device
    key), often unencrypted."""
    success(f"imported {plain(path)} into profile '{plain(profile)}'")
    warn(
        f"the original file {plain(path)} still exists and holds the same Audible login "
        "(refresh token and device key); delete it if nothing else uses it"
    )


def render_auth_status(status: dict) -> None:
    table = make_table("Account", ["Field", "Value"])
    for k, v in status.items():
        table.add_row(literal(k), literal(v))
    console.print(table)


_DOCTOR_STATUS = {
    "ok": ("success", "✓"),
    "warn": ("warn", "!"),
    "fail": ("danger", "✗"),
    "skip": ("dim", "·"),
}


def render_doctor(checks) -> str:
    """Print a doctor report and return the overall status. Shared by the CLI
    command and the interactive menu."""
    table = make_table("Preflight checks", ["", "Check", "Result"])
    for c in checks:
        style, icon = _DOCTOR_STATUS.get(c.status, ("dim", "·"))
        # details carry ffmpeg output, paths and error text
        table.add_row(f"[{style}]{icon}[/{style}]", literal(c.name), literal(c.detail))
        if c.hint and c.status in ("warn", "fail"):
            table.add_row("", "", Text.assemble("↳ ", literal(c.hint), style="dim"))
    console.print(table)

    overall = worst_status(checks)
    if overall == "ok":
        success("all systems go — ready to download")
    elif overall == "warn":
        warn("usable, but some things could bite you — see the hints above")
    else:
        error("not ready — resolve the failing checks above before downloading")
    return overall


def render_migration(m) -> None:
    """Report the move out of ``~/.stacks`` (a ``config.Migration``)."""
    if m.error:
        warn(
            f"couldn't move {plain(m.legacy)} to {plain(m.config)}: {plain(m.error)}. "
            f"stacks is using {plain(m.legacy)} for this run"
        )
        return
    if not m.moved:
        for w in m.warnings:
            warn(plain(w))
        return
    info("stacks moved its files to the standard folders:")
    console.print(Text.assemble("  ", literal(m.legacy), " → ", literal(m.config)))
    if m.cache_moved and not config.same_folder(m.config / "cache", m.cache):
        # On Windows <config>\cache is the cache folder <config>\Cache: nothing moved.
        console.print(Text.assemble("  ", literal(m.config / "cache"), " → ", literal(m.cache)))
    for w in m.warnings:
        warn(plain(w))
    info(plain(config.older_stacks_note(m.legacy, m.config, login_moved=m.login_moved)))


_TAGLINES = [
    "shelving your books, one ASIN at a time",
    "no more mystery-meat filenames",
    "chapters, covers, and copyright pages included",
    "narrator credits are people too",
    "the library sorts itself now",
]


def random_tagline() -> str:
    return random.choice(_TAGLINES)  # noqa: S311 - a cosmetic pick, not a secret
