"""The `stacks` command-line entry point.

Run with no subcommand for the interactive menu; every capability is also
available as a scriptable flag-driven subcommand for use in cron jobs,
Makefiles, or your own automation.
"""

from __future__ import annotations

import importlib.metadata
import json
import os
import re
from pathlib import Path
from typing import List, Optional

import typer
from rich.text import Text

from . import __version__, api, audit as audit_mod, auth as auth_mod, catalog, doctor as doctor_mod, matcher, organizer, tagger
from .config import HomeDirError, Quality, Settings, auth_file, pdf_cache_dir
from .session import open_session
from .ui import (console, detail_line, error, info, literal, make_table, panel, plain, print_traceback, render_doctor, step_progress,
                 strip_control, success, warn)
from .utils import norm

# Typer's own traceback printer is off: it would print the exception text as
# is, and that text can quote a book title, a path or ffmpeg's output. main()
# prints unexpected errors instead, sanitized. show_locals stays off as well:
# a traceback must never print a password or token held in a local variable.
app = typer.Typer(add_completion=False, no_args_is_help=False, pretty_exceptions_enable=False,
                  pretty_exceptions_show_locals=False,
                  help="Download, decrypt, tag, and organize your Audible library.")
auth_app = typer.Typer(help="Manage your saved Audible login.")
library_app = typer.Typer(help="Browse/refresh your cached library.")
app.add_typer(auth_app, name="auth")
app.add_typer(library_app, name="library")

_profile_option = typer.Option("default", "--profile", help="Named auth profile, for multiple Audible accounts.")

# An existing folder to read from. Typer/Click check it before the command runs.
_DIR = dict(exists=True, file_okay=False)

# What an ASIN looks like: Audible's own "B0" + 8, or an ISBN-10 for older
# titles. Anything else on the command line is a search term.
_ASIN_SHAPE = re.compile(r"B0[A-Z0-9]{8}|\d{9}[\dX]", re.IGNORECASE)


def _version_callback(value: bool) -> None:
    if not value:
        return
    try:
        version = importlib.metadata.version("stacks-cli")
    except importlib.metadata.PackageNotFoundError:  # running from a source tree
        version = __version__
    typer.echo(f"stacks {version}")
    raise typer.Exit()


@app.callback(invoke_without_command=True)
def root(
    ctx: typer.Context,
    profile: str = _profile_option,
    version: Optional[bool] = typer.Option(None, "--version", callback=_version_callback, is_eager=True,
                                           help="Show the version and exit."),
):
    ctx.obj = {"profile": profile}
    from . import config as _config

    try:
        _config.set_profile(profile)
    except ValueError as e:
        raise typer.BadParameter(str(e), param_hint="--profile") from e
    if ctx.invoked_subcommand is None:
        from . import interactive

        interactive.run(profile=profile)
        raise typer.Exit()


# --------------------------------------------------------------------- auth


@auth_app.command("login")
def auth_login(ctx: typer.Context, locale: Optional[str] = typer.Option(None, help="us, uk, de, fr, ca, au, in, it, es, jp, br")):
    profile = ctx.obj["profile"]
    try:
        auth_mod.login(profile, locale=locale)
    except auth_mod.AuthError as e:
        error(plain(e))
        raise typer.Exit(1)


@auth_app.command("import")
def auth_import(
    ctx: typer.Context,
    path: Path = typer.Argument(..., exists=True, dir_okay=False,
                                help="Existing audible-format auth file (e.g. auth.txt from audible-cli or another audible-package script)."),
    encrypt: bool = typer.Option(True, help="Password-protect the copy stacks saves."),
):
    """Adopt an existing Audible auth file instead of logging in again."""
    profile = ctx.obj["profile"]
    try:
        dest_password = auth_mod.choose_file_password("Choose a password to protect the imported auth file: ") if encrypt else None
        auth_mod.import_file(path, profile, dest_password=dest_password)
    except auth_mod.AuthError as e:
        error(plain(e))
        raise typer.Exit(1)
    success(f"imported {plain(path)} into profile '{profile}'")


@auth_app.command("status")
def auth_status(ctx: typer.Context):
    s = auth_mod.status(ctx.obj["profile"])
    table = make_table("Account", ["Field", "Value"])
    for k, v in s.items():
        table.add_row(literal(k), literal(v))
    console.print(table)


@auth_app.command("logout")
def auth_logout(
    ctx: typer.Context,
    keep_device: bool = typer.Option(False, "--keep-device", help="Only delete the local file; leave the device registered with Amazon."),
):
    profile = ctx.obj["profile"]
    removed, note = auth_mod.logout(profile, deregister=not keep_device)
    if removed:
        success(plain(note))
    elif auth_file(profile).exists():
        # The login was kept (deregistration failed, or the file couldn't be
        # opened): the sign-out did not happen, so scripts must see a failure.
        warn(plain(note))
        raise typer.Exit(1)
    else:
        info(plain(note))


@auth_app.command("deregister-all")
def auth_deregister_all(ctx: typer.Context):
    """Deregister EVERY device on the account (including the Audible app on your
    phone) to clear a pile-up of stale registrations causing API 403s."""
    if not typer.confirm("This signs out ALL your Audible devices, everywhere. Continue?"):
        raise typer.Exit()
    try:
        note = auth_mod.deregister_all(ctx.obj["profile"])
    except auth_mod.AuthError as e:
        error(plain(e))
        raise typer.Exit(1)
    success(plain(note))


# ------------------------------------------------------------------ library


@library_app.command("sync")
def library_sync(ctx: typer.Context):
    with open_session(ctx.obj["profile"]) as (auth, client):
        with console.status("Fetching your Audible library...", spinner="dots12"):
            items = api.fetch_library(client, refresh=True)
    success(f"cached {len(items)} titles")


@library_app.command("list")
def library_list(ctx: typer.Context, search: str = typer.Option("", "--search", "-s"), limit: int = typer.Option(50, min=0)):
    items = catalog.load_cached_items()
    if not items:
        warn("no cached library — run `stacks library sync` first")
        raise typer.Exit(1)
    matches = catalog.search_items(items, search)
    table = make_table(f"Library ({len(matches)} match{'es' if len(matches) != 1 else ''})", ["Author", "Title", "Series", "Year", "Runtime", "ASIN"])
    for item in matches[:limit]:
        table.add_row(*map(literal, catalog.table_row(item)))
    console.print(table)
    if len(matches) > limit:
        info(f"... and {len(matches) - limit} more (raise --limit to see them)")


# ------------------------------------------------------------------ download


@app.command()
def download(
    ctx: typer.Context,
    query: List[str] = typer.Argument(None, help="ASINs or search terms. Omit for the interactive picker."),
    all_: bool = typer.Option(False, "--all", help="Download your entire library."),
    out: Optional[Path] = typer.Option(None, "--out", "-o", show_default="settings.json, else ~/Audiobooks"),
    quality: Optional[Quality] = typer.Option(None, case_sensitive=False, show_default="settings.json, else high"),
    workers: Optional[int] = typer.Option(None, "--workers", "-w", show_default="settings.json, else 4"),
    enrich: Optional[bool] = typer.Option(None, help="Stamp metadata + cover art after downloading.", show_default="settings.json, else on"),
    organize: Optional[bool] = typer.Option(None, help="Move into Author/Title folders after downloading.", show_default="settings.json, else off"),
    pdfs: Optional[bool] = typer.Option(None, help="Fetch companion PDFs where available.", show_default="settings.json, else on"),
    redownload: bool = typer.Option(False, "--redownload", help="Download again even books already on disk, replacing the file in the download folder."),
    library: List[Path] = typer.Option(
        [], "--library", "-L",
        help="Another folder to check for books already on disk (repeatable). The download folder is always checked.",
    ),
):
    """Download one, many, or all audiobooks in your library.

    Books already on disk are skipped: anything under the download folder or a
    --library folder whose ASIN matches (from audible.json, the file's ASIN tag,
    or its filename), so books moved into Author/Title folders aren't fetched
    twice."""
    settings = Settings.load()
    for w in settings.warnings:
        warn(plain(w))
    # unset flags fall back to settings.json, as the README documents
    quality = quality.value if quality else settings.quality
    workers = workers or settings.workers
    enrich = settings.auto_enrich if enrich is None else enrich
    organize = settings.auto_organize if organize is None else organize
    pdfs = settings.fetch_pdfs if pdfs is None else pdfs
    items = catalog.load_cached_items()
    if not items:
        with open_session(ctx.obj["profile"]) as (_, client):
            with console.status("First run — fetching your library...", spinner="dots12"):
                items = api.fetch_library(client)

    unmatched: list[str] = []  # ASINs and search terms that named no single book
    if all_:
        picked = items
    elif query:
        by_asin = {i["asin"]: i for i in items}
        picked = []
        for q in query:
            n_before = len(picked)
            asin = q.upper()  # ASINs are upper-case; b00abc... is the same book
            if asin in by_asin:
                picked.append(by_asin[asin])
            elif _ASIN_SHAPE.fullmatch(q):
                warn(f"{plain(asin)} isn't in your cached library — if you bought it recently, "
                     "run `stacks library sync` and try again")
            else:
                hits = catalog.search_items(items, q)
                if not hits:
                    warn(f"no match for {plain(repr(q))}")
                elif len(hits) > 1 and sum(norm(h.get("title", "")) == norm(q) for h in hits) != 1:
                    warn(f"{plain(repr(q))} matched {len(hits)} titles and no single exact one — be more specific or pass an ASIN:")
                    for h in hits[:8]:
                        console.print(Text.assemble("    ", literal(h["asin"]), "  ", literal(catalog.label_for(h))))
                else:
                    picked.append(hits[0])
            if len(picked) == n_before:
                unmatched.append(q)
        # the same book named twice (ASIN + search) would race two workers on one file
        picked = list({i["asin"]: i for i in picked}.values())
    else:
        from . import interactive

        picked = interactive.pick_books(items)

    if not picked:
        warn("nothing to download")
        raise typer.Exit(1)

    dest = (out or Path(settings.download_dir)).expanduser()
    dest.mkdir(parents=True, exist_ok=True)
    panel(f"[bold]{len(picked)}[/bold] book(s) → [bold]{plain(dest)}[/bold]  (quality={quality}, workers={workers})", title="Downloading")

    with open_session(ctx.obj["profile"]) as (auth, client):
        from . import interactive

        run = interactive.run_downloads(
            auth, client, picked, dest, quality, workers, enrich, organize, pdfs,
            skip_existing=not redownload, library_roots=[p.expanduser() for p in library],
        )
    if unmatched:
        warn(f"nothing downloaded for {len(unmatched)} of the ASINs/search terms you gave (no single match): "
             + ", ".join(plain(repr(q)) for q in unmatched))
    if unmatched or not run.ok:
        raise typer.Exit(1)


# -------------------------------------------------------------------- enrich


@app.command()
def enrich(
    path: Path = typer.Argument(..., **_DIR, help="Folder of .m4b files to match + tag."),
    dry_run: bool = typer.Option(False, "--dry-run"),
    force: bool = typer.Option(False, help=(
        "Overwrite tags that already have a value, and remove series tags you set by hand when the book "
        "has left its series. Without it only missing tags are filled in, "
        "except the ASIN, album, grouping and series tags, which always follow your library.")),
    covers: bool = typer.Option(True, help="Fetch/upgrade cover art."),
    force_covers: bool = typer.Option(False, help="Replace existing covers even if not smaller."),
    cover_size: int = typer.Option(2400, min=100, max=4000, help="Cover width to ask Audible for, in pixels."),
):
    """Match local .m4b files to your Audible library and stamp full metadata."""
    items = catalog.load_cached_items()
    if not items:
        error("no cached library — run `stacks library sync` first")
        raise typer.Exit(1)
    by_asin, by_title = matcher.build_index(items)
    files = sorted(path.glob("*.m4b"))
    if not files:
        warn(f"no .m4b files in {plain(path)}")
        raise typer.Exit(1)

    opts = tagger.TagOptions(force=force, covers=covers, force_covers=force_covers, cover_size=cover_size, dry_run=dry_run)
    failed: list = []
    matched, unmatched = 0, []
    table = make_table("Enrichment plan" if dry_run else "Enrichment results", ["File", "Match", "Changes"])
    with step_progress("Matching + tagging") as p:
        t = p.add_task("enrich", total=len(files))
        for f in files:
            result = matcher.match_file(f, by_asin, by_title)
            if result.item is None:
                unmatched.append((f, result.how))
                table.add_row(literal(f.name[:50]), "no match", literal(result.how[:40]))
            else:
                matched += 1
                try:
                    changed = ", ".join(tagger.stamp(f, result.item, opts))[:60] or "-"
                except Exception as e:  # noqa: BLE001 — one bad file mustn't stop the run
                    failed.append(f)
                    changed = f"failed: {str(e)[:50]}"
                table.add_row(literal(f.name[:50]), literal(result.how), literal(changed))
            p.advance(t)
    console.print(table)
    (success if matched == len(files) else warn)(f"{matched}/{len(files)} matched")
    if failed:
        warn(f"{len(failed)} file(s) couldn't be tagged (read-only? disk full?)")
    if unmatched:
        warn(f"{len(unmatched)} unmatched:")
        for f, why in unmatched:
            console.print(detail_line(f.name, why))
    if failed:
        raise typer.Exit(1)


# ------------------------------------------------------------------ organize


@app.command()
def organize(
    path: Path = typer.Argument(..., **_DIR, help="Folder of already-tagged .m4b files."),
    out: Optional[Path] = typer.Option(None, "--out", "-o", show_default="PATH/Library",
                                       help="Library root to build. Created if missing."),
    aliases_file: Optional[Path] = typer.Option(None, "--aliases"),
    suggest_aliases: bool = typer.Option(False, help="Just write author_aliases.suggested.json and exit."),
    apply_: bool = typer.Option(False, "--apply", help="Actually move/copy files. Without this, only a plan is printed."),
    copy: bool = typer.Option(False, help="Copy instead of move."),
    cover_file: bool = typer.Option(True, help="Extract a cover.jpg/png alongside each book."),
    force: bool = typer.Option(False, "--force", help="Replace a metadata.json that differs from what stacks last wrote."),
):
    """Lay out .m4b files as Author/Author - Title/, resolving collisions."""
    out = out or path / "Library"
    items = catalog.load_cached_items()
    if not items:
        error("no cached library — run `stacks library sync` first")
        raise typer.Exit(1)

    if suggest_aliases:
        suggested = organizer.suggest_aliases(items)
        dest = path / "author_aliases.suggested.json"
        organizer.write_suggested_aliases(dest, suggested)
        success(f"wrote {len(suggested)} proposed merges to {plain(dest)}")
        return

    by_asin = {i["asin"]: i for i in items}
    aliases = organizer.load_aliases(aliases_file or (path / "author_aliases.json"))

    files, unmatched = {}, []
    for p in sorted(path.glob("*.m4b")):
        asin = organizer.file_asin(p)
        if asin and asin in by_asin:
            files[p] = asin
        else:
            unmatched.append(p)
    if unmatched:
        warn(f"{len(unmatched)} file(s) have no ASIN match (run `stacks enrich` first): " + ", ".join(plain(p.name) for p in unmatched[:5]))
    if not files:
        error("nothing to organize")
        raise typer.Exit(1)

    entries = organizer.plan(by_asin, files, aliases)
    table = make_table("Organize plan", ["Destination", "Source file"])
    for e in sorted(entries, key=lambda e: str(e.dir)):
        table.add_row(literal(f"{e.dir}/{e.m4b_name}"), literal(e.src.name[:50]))
    console.print(table)

    if not apply_:
        info("dry run — pass --apply to actually move files")
        return
    log = organizer.apply_plan(entries, out, pdf_cache_dir(), write_cover=cover_file, copy=copy, force=force)
    for line in organizer.problems(log):
        warn(plain(line))
    success(f"organized {len(entries) - organizer.skipped_count(log)} book(s) into {plain(out)}")
    if organizer.failures(log):
        raise typer.Exit(1)


# ------------------------------------------------------------------ metadata


@app.command()
def metadata(
    path: Path = typer.Argument(..., **_DIR, help="An organized library, or any folder tree containing .m4b files."),
    force: bool = typer.Option(False, "--force", help="Replace a metadata.json that differs from what stacks last wrote."),
):
    """Write Audiobookshelf sidecars next to every .m4b in a folder tree.

    Each book folder gets a `metadata.json` in Audiobookshelf's schema plus the
    book's Audible product fields as `audible.json`. `stacks organize` already does this;
    run this command to refresh a library in place — in particular to repair
    one organized by stacks <= 0.1.0, which wrote the raw Audible dump *as*
    `metadata.json`, where Audiobookshelf read it as authoritative and blanked
    every book's author and series.
    """
    items = catalog.load_cached_items()
    if not items:
        error("no cached library — run `stacks library sync` first")
        raise typer.Exit(1)
    by_asin = {i["asin"]: i for i in items}

    targets, unmatched, mixed = organizer.sidecar_targets(path, by_asin)
    written, kept, failed = organizer.write_metadata(targets, force=force)
    if kept:
        warn(f"{len(kept)} metadata.json file(s) differ from what stacks last wrote (edited in Audiobookshelf?) — kept; "
             "use --force to replace: " + ", ".join(plain(f) for f in kept[:5]))
    for folder, reason in failed:
        warn(f"couldn't write sidecars in {plain(folder)}: {plain(reason)}")

    if mixed:
        warn(f"skipped {len(mixed)} folder(s) holding more than one book (organize them first): "
             + ", ".join(plain(f) for f in mixed[:5]))
    if unmatched:
        warn(f"{len(unmatched)} file(s) have no ASIN match (run `stacks enrich` first): " + ", ".join(plain(p.name) for p in unmatched[:5]))
    if not targets:
        error(f"no matching .m4b files under {plain(path)}")
        raise typer.Exit(1)
    success(f"wrote metadata.json + audible.json for {written} book(s)")
    if failed:
        raise typer.Exit(1)


# ---------------------------------------------------------------------- pdfs


@app.command()
def pdfs(ctx: typer.Context, out: Optional[Path] = typer.Option(None, "--out", "-o", help="Defaults to the stacks cache dir.")):
    """Fetch companion PDFs for every title in your library that has one."""
    items = catalog.load_cached_items()
    if not items:
        error("no cached library — run `stacks library sync` first")
        raise typer.Exit(1)
    have_pdf = [i for i in items if i.get("pdf_url")]
    if not have_pdf:
        info("no titles have a companion PDF")
        return
    out = out or pdf_cache_dir()
    out.mkdir(parents=True, exist_ok=True)

    with open_session(ctx.obj["profile"]) as (auth, client):
        ok, fail = 0, []
        with step_progress("Fetching companion PDFs") as p:
            t = p.add_task("pdf", total=len(have_pdf))
            for item in have_pdf:
                got, reason = api.fetch_companion_pdf(auth, item, out / f"{item['asin']}.pdf")
                ok += int(got)
                if not got:
                    fail.append((item.get("title", item["asin"]), reason))
                p.advance(t)
    if fail:
        error(f"{ok}/{len(have_pdf)} PDFs in {plain(out)}; {len(fail)} failed:")
        for title, reason in fail:
            console.print(detail_line(title, reason, style="dim"))
        raise typer.Exit(1)
    success(f"{ok}/{len(have_pdf)} PDFs in {plain(out)}")


# --------------------------------------------------------------------- audit


@app.command()
def audit(
    path: Path = typer.Argument(..., **_DIR, help="Folder of .m4b files to check."),
    json_out: Optional[Path] = typer.Option(None, "--json"),
):
    """Report chapter/cover/tag health for a folder of .m4b files. Read-only."""
    with console.status(f"Probing .m4b files in {plain(path)}...", spinner="dots12"):
        rows = audit_mod.audit_dir(path)
    if not rows:
        warn("no .m4b files found")
        raise typer.Exit(1)
    s = audit_mod.summarize(rows)

    panel(
        f"[bold]{s['n']}[/bold] files, [danger]{len(s['errors'])}[/danger] unreadable\n"
        f"chapters present: [bold]{s['with_chapters']}/{s['total_files']}[/bold] "
        f"([bold]{s['fully_titled_chapters']}[/bold] fully titled)\n"
        f"cover art: [bold]{s['covers']}/{s['total_files']}[/bold]",
        title=Text.assemble("Audit — ", literal(path)),
    )
    table = make_table("Tag coverage", ["Tag", "Coverage"])
    for label, n in s["tag_coverage"].items():
        table.add_row(literal(label), f"{n}/{s['total_files']}")
    console.print(table)
    for name, why in s["errors"][:20]:
        warn(f"unreadable: {plain(name)} — {plain(why)}")

    if json_out:
        json_out.write_text(json.dumps(rows, indent=1, ensure_ascii=False))
        success(f"wrote {plain(json_out)}")


# -------------------------------------------------------------------- doctor


@app.command()
def doctor(
    ctx: typer.Context,
    online: bool = typer.Option(False, "--online", help="Also make a live Audible API call to confirm your auth token still works."),
):
    """Check that ffmpeg, your login, and the environment can actually download + decrypt."""
    checks = doctor_mod.run_checks(ctx.obj["profile"], online=online)
    overall = render_doctor(checks)
    if overall == "fail":
        raise typer.Exit(1)


def main() -> None:
    try:
        app(standalone_mode=True)
    except (auth_mod.AuthError, HomeDirError) as e:
        # e.g. a mistyped auth-file password inside open_session: a message,
        # not a traceback
        error(plain(e))
        raise SystemExit(1)
    except Exception as e:  # noqa: BLE001 — a bug or an unforeseen failure
        # one line, with the message's control characters removed and its
        # newlines folded; the traceback only on request
        error(f"unexpected error: {plain(type(e).__name__)}: {plain(' '.join(strip_control(e).split()))}")
        if os.environ.get("STACKS_DEBUG"):
            print_traceback()
        else:
            info("run again with STACKS_DEBUG=1 to see the traceback")
        raise SystemExit(1)


if __name__ == "__main__":
    main()
