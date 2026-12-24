"""Shared visual language: theme, banner, panels, tables, and progress bars.

Everything "snazzy" about the CLI lives here so the rest of the codebase can
stay boring and testable.
"""

from __future__ import annotations

import random
import sys
from typing import Iterable, Optional, Union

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

from .doctor import worst_status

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
# move the cursor or rewrite earlier output.
_CONTROL = dict.fromkeys(c for c in [*range(0x20), *range(0x7F, 0xA0)] if c not in (0x09, 0x0A))


def strip_control(s) -> str:
    """``str(s)`` without terminal control characters, for text Rich prints
    literally (``markup=False``, ``Text``, progress labels)."""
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
    lines = [l for l in art.splitlines() if l.strip()]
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


def panel(body: str, title: Optional[Union[str, Text]] = None, style: str = THEME["accent"]) -> None:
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


def step_progress(description: str) -> Progress:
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


_TAGLINES = [
    "shelving your books, one ASIN at a time",
    "no more mystery-meat filenames",
    "chapters, covers, and copyright pages included",
    "narrator credits are people too",
    "the library sorts itself now",
]


def random_tagline() -> str:
    return random.choice(_TAGLINES)
