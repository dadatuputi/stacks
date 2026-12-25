"""The `stacks` command-line entry point.

Run with no subcommand for the interactive menu; every capability is also
available as a scriptable flag-driven subcommand for use in cron jobs,
Makefiles, or your own automation.
"""

from __future__ import annotations

import json
import os
import re
from enum import StrEnum
from pathlib import Path
from typing import Any

import typer
from rich.text import Text

from . import __version__, api, auth as auth_mod, catalog, doctor as doctor_mod, downloader, ops, organizer, tagger
from .config import MAX_WORKERS, HomeDirError, Quality, Settings, auth_file, pdf_cache_dir
from .session import open_session
from .ui import (
    console,
    error,
    info,
    literal,
    make_table,
    panel,
    plain,
    print_traceback,
    render_audit,
    render_auth_status,
    render_doctor,
    render_enrich,
    render_ignored_aliases,
    render_imported,
    render_metadata,
    render_migration,
    render_organize,
    render_organize_plan,
    render_pdfs,
    render_skipped_files,
    render_unmatched_files,
    strip_control,
    success,
    ticking,
    warn,
)
from .utils import m4b_files, norm, redact_customer_id, write_json

# Typer's own traceback printer is off: it would print the exception text as
# is, and that text can quote a book title, a path or ffmpeg's output. main()
# prints unexpected errors instead, sanitized. show_locals stays off as well:
# a traceback must never print a password or token held in a local variable.
app = typer.Typer(
    add_completion=False,
    no_args_is_help=False,
    pretty_exceptions_enable=False,
    pretty_exceptions_show_locals=False,
    help="Download, decrypt, tag, and organize your Audible library.",
)
auth_app = typer.Typer(help="Manage your saved Audible login.")
library_app = typer.Typer(help="Browse/refresh your cached library.")
app.add_typer(auth_app, name="auth")
app.add_typer(library_app, name="library")

_profile_option = typer.Option("default", "--profile", help="Named auth profile, for multiple Audible accounts.")

# An existing folder to read from. Typer/Click check it before the command runs.
_DIR: dict[str, Any] = dict(exists=True, file_okay=False)

# What an ASIN looks like: Audible's own "B0" + 8, or an ISBN-10 for older
# titles. Anything else on the command line is a search term.
_ASIN_SHAPE = re.compile(r"B0[A-Z0-9]{8}|\d{9}[\dX]", re.IGNORECASE)


def _version_callback(value: bool) -> None:
    if not value:
        return
    typer.echo(f"stacks {__version__}")
    raise typer.Exit()


@app.callback(invoke_without_command=True)
def root(
    ctx: typer.Context,
    profile: str = _profile_option,
    version: bool | None = typer.Option(
        None, "--version", callback=_version_callback, is_eager=True, help="Show the version and exit."
    ),
):
    ctx.obj = {"profile": profile}
    from . import config as _config

    moved = _config.migrate()
    try:
        _config.set_profile(profile)
    except ValueError as e:
        if moved:
            render_migration(moved)
        raise typer.BadParameter(str(e), param_hint="--profile") from e
    if ctx.invoked_subcommand is None:
        from . import interactive

        # The menu clears the screen first; it shows the report after its banner.
        interactive.run(profile=profile, migration=moved)
        raise typer.Exit()
    if moved:
        render_migration(moved)


# --------------------------------------------------------------------- auth


@auth_app.command("login")
def auth_login(
    ctx: typer.Context, locale: str | None = typer.Option(None, help="us, uk, de, fr, ca, au, in, it, es, jp, br")
):
    profile = ctx.obj["profile"]
    try:
        auth_mod.login(profile, locale=locale)
    except auth_mod.AuthError as e:
        error(plain(e))
        raise typer.Exit(1) from None


@auth_app.command("import")
def auth_import(
    ctx: typer.Context,
    path: Path = typer.Argument(
        ...,
        exists=True,
        dir_okay=False,
        help="Existing audible-format auth file (e.g. auth.txt from audible-cli or another audible-package script).",
    ),
    encrypt: bool = typer.Option(True, help="Password-protect the copy stacks saves."),
    use_keyring: bool = typer.Option(
        False, "--keyring", help="Also save that password in the system keyring, so stacks doesn't ask each run."
    ),
):
    """Adopt an existing Audible auth file instead of logging in again."""
    profile = ctx.obj["profile"]
    if use_keyring and not encrypt:
        error("--keyring keeps the file's password, so it needs --encrypt")
        raise typer.Exit(1)
    try:
        dest_password = (
            auth_mod.choose_file_password("Choose a password to protect the imported auth file: ") if encrypt else None
        )
        auth_mod.import_file(path, profile, dest_password=dest_password)
    except auth_mod.AuthError as e:
        error(plain(e))
        raise typer.Exit(1) from None
    render_imported(path, profile)
    if not auth_mod.offer_keyring(profile, dest_password, lambda _q: use_keyring) and use_keyring:
        raise typer.Exit(1)  # the file is imported, but not what --keyring asked for


class KeyringState(StrEnum):
    on = "on"
    off = "off"


@auth_app.command("keyring")
def auth_keyring(ctx: typer.Context, state: KeyringState = typer.Argument(..., help="on or off")):
    """Keep the auth-file password in the system keyring (on), or delete it from there (off)."""
    profile = ctx.obj["profile"]
    if state is KeyringState.off:
        result = auth_mod.keyring_forget(profile, always=True)
        if result is True:
            success(f"deleted the password for '{plain(profile)}' from the system keyring")
        elif result is False:
            info("no password was stored in the system keyring for this profile")
        else:
            error(f"the password for '{plain(profile)}': {auth_mod.keyring_forget_failed(result)}")
            raise typer.Exit(1)
        return
    try:
        success(plain(auth_mod.enable_keyring(profile)))
    except auth_mod.AuthError as e:
        error(plain(e))
        raise typer.Exit(1) from None


@auth_app.command("status")
def auth_status(ctx: typer.Context):
    """Show the saved login. Exits 1 when it exists but can't be opened."""
    status = auth_mod.status(ctx.obj["profile"])
    render_auth_status(status)
    if status.get("locked"):
        raise typer.Exit(1)


@auth_app.command("logout")
def auth_logout(
    ctx: typer.Context,
    keep_device: bool = typer.Option(
        False, "--keep-device", help="Only delete the local file; leave the device registered with Amazon."
    ),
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
        raise typer.Exit(1) from None
    success(plain(note))


# ------------------------------------------------------------------ library


@library_app.command("sync")
def library_sync(ctx: typer.Context):
    with open_session(ctx.obj["profile"]) as (_auth, client):
        with console.status("Fetching your Audible library...", spinner="dots12"):
            items = api.fetch_library(client, refresh=True, warn_cb=lambda m: warn(plain(m)))
    success(f"cached {len(items)} titles")


@library_app.command("list")
def library_list(
    ctx: typer.Context, search: str = typer.Option("", "--search", "-s"), limit: int = typer.Option(50, min=0)
):
    items = catalog.load_cached_items()
    if not items:
        warn("no cached library — run `stacks library sync` first")
        raise typer.Exit(1)
    matches = catalog.search_items(items, search)
    table = make_table(
        f"Library ({len(matches)} match{'es' if len(matches) != 1 else ''})",
        ["Author", "Title", "Series", "Year", "Runtime", "ASIN"],
    )
    for item in matches[:limit]:
        table.add_row(*map(literal, catalog.table_row(item)))
    console.print(table)
    if len(matches) > limit:
        info(f"... and {len(matches) - limit} more (raise --limit to see them)")


# ------------------------------------------------------------------ download


@app.command()
def download(
    ctx: typer.Context,
    query: list[str] = typer.Argument(None, help="ASINs or search terms. Omit for the interactive picker."),
    all_: bool = typer.Option(False, "--all", help="Download your entire library."),
    out: Path | None = typer.Option(None, "--out", "-o", show_default="settings.json, else ~/Audiobooks"),
    quality: Quality | None = typer.Option(None, case_sensitive=False, show_default="settings.json, else high"),
    workers: int | None = typer.Option(
        None,
        "--workers",
        "-w",
        min=1,
        max=MAX_WORKERS,
        help=f"Concurrent downloads, 1 to {MAX_WORKERS}.",
        show_default="settings.json, else 4",
    ),
    enrich: bool | None = typer.Option(
        None, help="Stamp metadata + cover art after downloading.", show_default="settings.json, else on"
    ),
    organize: bool | None = typer.Option(
        None, help="Move into Author/Title folders after downloading.", show_default="settings.json, else off"
    ),
    pdfs: bool | None = typer.Option(
        None, help="Fetch companion PDFs where available.", show_default="settings.json, else on"
    ),
    redownload: bool = typer.Option(
        False,
        "--redownload",
        help="Download again even books already on disk, replacing the file in the download folder "
        "(and, with --organize, its organized copy there, wherever it was filed, "
        "if that file's ASIN tag or name is the book's; a copy that shares its folder "
        "with another book, or a book filed more than once, is left alone with a WARN line).",
    ),
    library: list[Path] = typer.Option(
        [],
        "--library",
        "-L",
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
    quality_value = quality.value if quality else settings.quality
    workers = settings.workers if workers is None else workers
    enrich = settings.auto_enrich if enrich is None else enrich
    organize = settings.auto_organize if organize is None else organize
    pdfs = settings.fetch_pdfs if pdfs is None else pdfs
    items = catalog.load_cached_items()
    if not items:
        with open_session(ctx.obj["profile"]) as (_, client):
            with console.status("First run — fetching your library...", spinner="dots12"):
                items = api.fetch_library(client, warn_cb=lambda m: warn(plain(m)))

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
                warn(
                    f"{plain(asin)} isn't in your cached library — if you bought it recently, "
                    "run `stacks library sync` and try again"
                )
            else:
                hits = catalog.search_items(items, q)
                if not hits:
                    warn(f"no match for {plain(repr(q))}")
                elif len(hits) > 1 and sum(norm(h.get("title", "")) == norm(q) for h in hits) != 1:
                    warn(
                        f"{plain(repr(q))} matched {len(hits)} titles and no single exact one — be more specific or pass an ASIN:"
                    )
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
    panel(
        f"[bold]{len(picked)}[/bold] book(s) → [bold]{plain(dest)}[/bold]  (quality={quality_value}, workers={workers})",
        title="Downloading",
    )

    with open_session(ctx.obj["profile"]) as (auth, client):
        from . import interactive

        run = interactive.run_downloads(
            auth,
            client,
            picked,
            dest,
            quality_value,
            workers,
            enrich,
            organize,
            pdfs,
            skip_existing=not redownload,
            library_roots=[p.expanduser() for p in library],
        )
    if unmatched:
        warn(
            f"nothing downloaded for {len(unmatched)} of the ASINs/search terms you gave (no single match): "
            + ", ".join(plain(repr(q)) for q in unmatched)
        )
    if unmatched or not run.ok:
        raise typer.Exit(1)


# -------------------------------------------------------------------- enrich


@app.command()
def enrich(
    path: Path = typer.Argument(..., **_DIR, help="Folder of .m4b files to match + tag, subfolders included."),
    dry_run: bool = typer.Option(False, "--dry-run"),
    force: bool = typer.Option(
        False,
        help=(
            "Overwrite tags that already have a value, and remove series tags you set by hand when the book "
            "has left its series. Without it only missing tags are filled in, "
            "except the ASIN, album, grouping and series tags, which always follow your library."
        ),
    ),
    covers: bool = typer.Option(True, help="Fetch/upgrade cover art."),
    force_covers: bool = typer.Option(False, help="Replace existing covers even if not smaller."),
    cover_size: int = typer.Option(2400, min=100, max=4000, help="Cover width to ask Audible for, in pixels."),
):
    """Match local .m4b files to your Audible library and stamp full metadata.

    Files are edited in place, and growing the tags can move the audio within
    the file: back up books you have no other copy of first."""
    items = catalog.load_cached_items()
    if not items:
        error("no cached library — run `stacks library sync` first")
        raise typer.Exit(1)
    files = m4b_files(path, recursive=True)
    if not files:
        warn(f"no .m4b files in {plain(path)}")
        raise typer.Exit(1)

    opts = tagger.TagOptions(
        force=force, covers=covers, force_covers=force_covers, cover_size=cover_size, dry_run=dry_run
    )
    with ticking("enrich", len(files)) as tick:
        result = ops.enrich(files, items, opts, on_item=tick)
    render_enrich(result, dry_run, root=path)
    if result.failed:
        raise typer.Exit(1)


# ------------------------------------------------------------------ organize


@app.command()
def organize(
    path: Path = typer.Argument(..., **_DIR, help="Folder of already-tagged .m4b files."),
    out: Path | None = typer.Option(
        None, "--out", "-o", show_default="PATH/Library", help="Library root to build. Created if missing."
    ),
    aliases_file: Path | None = typer.Option(None, "--aliases"),
    suggest_aliases: bool = typer.Option(False, help="Just write author_aliases.suggested.json and exit."),
    apply_: bool = typer.Option(
        False, "--apply", help="Actually move/copy files. Without this, only a plan is printed."
    ),
    copy: bool = typer.Option(False, help="Copy instead of move."),
    cover_file: bool = typer.Option(True, help="Extract a cover.jpg/png alongside each book."),
    force: bool = typer.Option(
        False, "--force", help="Replace a metadata.json that differs from what stacks last wrote."
    ),
    pdf_dir: Path | None = typer.Option(
        None,
        "--pdfs",
        show_default="the stacks cache dir",
        help="Where `stacks pdfs` saved the companion PDFs (its --out), to place each beside its book.",
    ),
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
        write_json(dest, suggested)
        success(f"wrote {len(suggested)} proposed merges to {plain(dest)}")
        return

    try:
        aliases, ignored = organizer.load_aliases(aliases_file or (path / "author_aliases.json"))
    except organizer.AliasFileError as e:
        error(plain(e))
        raise typer.Exit(1) from None
    render_ignored_aliases(ignored)
    planned = ops.plan_organize(m4b_files(path), items, aliases)
    render_unmatched_files(planned.unmatched, "run `stacks enrich` first")
    render_skipped_files(planned.skipped, path)
    if not planned.entries:
        error("nothing to organize")
        raise typer.Exit(1)
    render_organize_plan(planned.entries)

    if not apply_:
        info("dry run — pass --apply to actually move files")
        return
    result = ops.apply_organize(
        planned.entries, out, pdf_dir or pdf_cache_dir(), write_cover=cover_file, copy=copy, force=force
    )
    render_organize(result, out)
    if result.failures:
        raise typer.Exit(1)


# ------------------------------------------------------------------ metadata


@app.command()
def metadata(
    path: Path = typer.Argument(..., **_DIR, help="An organized library, or any folder tree containing .m4b files."),
    force: bool = typer.Option(
        False, "--force", help="Replace a metadata.json that differs from what stacks last wrote."
    ),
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
    result = ops.write_metadata(path, items, force=force)
    render_metadata(result, path, kept_hint="use --force to replace", enrich_hint="run `stacks enrich` first")
    if not result.targets or result.failed:
        raise typer.Exit(1)


# ---------------------------------------------------------------------- pdfs


@app.command()
def pdfs(
    ctx: typer.Context,
    out: Path | None = typer.Option(
        None,
        "--out",
        "-o",
        help="Defaults to the stacks cache dir, where organize looks; elsewhere, pass this folder to organize --pdfs.",
    ),
):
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
    with open_session(ctx.obj["profile"]) as (auth, _client):
        with ticking("pdf", len(have_pdf)) as tick:
            result = ops.fetch_pdfs(auth, have_pdf, out, on_item=tick)
    render_pdfs(result)
    if result.failed:
        raise typer.Exit(1)


# --------------------------------------------------------------------- audit


@app.command()
def audit(
    path: Path = typer.Argument(..., **_DIR, help="Folder of .m4b files to check."),
    json_out: Path | None = typer.Option(None, "--json"),
):
    """Report chapter/cover/tag health for a folder of .m4b files. Read-only."""
    with console.status(f"Probing .m4b files in {plain(path)}...", spinner="dots12"):
        result = ops.audit(path)
    if not result.rows:
        warn("no .m4b files found")
        raise typer.Exit(1)
    render_audit(result, path)

    if json_out:
        json_out.write_text(json.dumps(result.rows, indent=1, ensure_ascii=False))
        success(f"wrote {plain(json_out)}")


# -------------------------------------------------------------------- doctor


@app.command()
def doctor(
    ctx: typer.Context,
    online: bool = typer.Option(
        False, "--online", help="Also make a live Audible API call to confirm your auth token still works."
    ),
):
    """Check that ffmpeg, your login, and the environment can actually download + decrypt."""
    checks = doctor_mod.run_checks(ctx.obj["profile"], online=online)
    overall = render_doctor(checks)
    if overall == "fail":
        raise typer.Exit(1)


def main() -> None:
    try:
        app(standalone_mode=True)
    except (auth_mod.AuthError, HomeDirError, downloader.DownloadError) as e:
        # e.g. a mistyped auth-file password inside open_session: a message,
        # not a traceback
        error(plain(e))
        raise SystemExit(1) from None
    except Exception as e:  # noqa: BLE001 — a bug or an unforeseen failure
        # one line, with the message's control characters removed and its
        # newlines folded; the traceback only on request
        error(
            f"unexpected error: {plain(type(e).__name__)}: "
            f"{plain(' '.join(strip_control(redact_customer_id(e)).split()))}"
        )
        if os.environ.get("STACKS_DEBUG"):
            print_traceback()
        else:
            info("run again with STACKS_DEBUG=1 to see the traceback")
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
