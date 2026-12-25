"""The interactive menu you get from running `stacks` with no arguments."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

import questionary
from questionary import Choice
from questionary.prompts.common import InquirerControl
from rich.text import Text

from . import api, auth as auth_mod, catalog, doctor as doctor_mod, downloader, ops, organizer, tagger
from .config import Migration, Quality, Settings, pdf_cache_dir
from .session import open_session
from .ui import (
    THEME,
    banner,
    console,
    detail_line,
    download_progress,
    error,
    info,
    literal,
    panel,
    plain,
    print_traceback,
    random_tagline,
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
from .utils import m4b_files, redact_customer_id, write_json

QMARK = "?"
_STYLE = questionary.Style(
    [
        ("qmark", "fg:#7dd3fc bold"),
        ("question", "bold"),
        ("answer", "fg:#c084fc bold"),
        ("pointer", "fg:#7dd3fc bold"),
        ("highlighted", "fg:#7dd3fc bold"),
        ("selected", "fg:#4ade80"),
    ]
)


def _answered(value):
    """questionary's ``.ask()`` returns None when the user presses Ctrl-C.
    Treating that as an answer would carry on with a default (a falsy "no",
    the default folder), so it is turned back into the KeyboardInterrupt it
    was: ``run()`` reports "cancelled" and returns to the main menu, and a
    CLI command aborts."""
    if value is None:
        raise KeyboardInterrupt
    return value


def _select(message: str, choices, **kw):
    return _answered(questionary.select(message, choices=choices, style=_STYLE, qmark=QMARK, **kw).ask())


def _checkbox(message: str, choices, **kw):
    return _answered(questionary.checkbox(message, choices=choices, style=_STYLE, qmark=QMARK, **kw).ask())


def _text(message: str, **kw):
    return _answered(questionary.text(message, style=_STYLE, qmark=QMARK, **kw).ask())


def _confirm(message: str, default: bool = True) -> bool:
    return _answered(questionary.confirm(message, default=default, style=_STYLE, qmark=QMARK).ask())


def _new_file_password(encrypt) -> str | None:
    """Ask for a new auth-file password twice; None when not encrypting.
    Raises AuthError on cancel, an empty password, or a mismatch."""
    if not encrypt:
        return auth_mod.check_file_password(None, False)
    pw = auth_mod.check_file_password(questionary.password("Choose a password:", style=_STYLE, qmark=QMARK).ask(), True)
    again = questionary.password("Type it again to confirm:", style=_STYLE, qmark=QMARK).ask()
    if again is None:
        raise auth_mod.AuthError("cancelled")
    if again != pw:
        raise auth_mod.AuthError("the two passwords didn't match — nothing saved")
    return pw


def _key_select(message: str, choices, *, inp=None, out=None):
    """``questionary.select`` with ``use_shortcuts``, where a shortcut key
    selects AND confirms in one press (no Enter). Arrow keys + Enter still
    work, and Ctrl-C cancels: unlike the other prompt helpers this returns
    None rather than raising, because each caller is a menu where None means
    "leave" (the main menu exits, the Account menu goes back) and no default
    is acted on.

    questionary's own shortcut binding only moves the pointer; the one-press
    submit is the only thing added here. It is bound after questionary's, so
    prompt_toolkit runs it in place of the move, and it answers the question
    the way questionary's Enter handler does. ``use_shortcuts`` allows at most
    36 choices, more than any menu here has.

    j and k are not arrow keys here (``use_jk_keys=False``): a menu can use
    either letter as a shortcut, and questionary refuses that while j/k
    move the pointer. A j or k that isn't a shortcut does nothing, so no
    letter key ever moves the pointer without answering.

    `inp`/`out` are for tests (a pipe input + DummyOutput); production leaves
    them None so prompt_toolkit uses the real terminal."""
    items = list(choices)
    question = questionary.select(
        message,
        choices=items,
        style=_STYLE,
        qmark=QMARK,
        use_shortcuts=True,
        use_jk_keys=False,
        instruction="(press a key, or ↑↓ then Enter)",
        input=inp,
        output=out,
    )
    app = question.application
    control = next(c for c in app.layout.find_all_controls() if isinstance(c, InquirerControl))

    def _bind(index: int, key: str):
        # questionary always builds its Application with a KeyBindings
        # (typed as the Optional base class)
        @app.key_bindings.add(key, eager=True)  # type: ignore[union-attr]
        def _(event):
            control.pointed_at = index
            control.is_answered = True
            event.app.exit(result=control.get_pointed_at().value)

    for i, ch in enumerate(control.choices):
        # questionary turns shortcut_key=True into the assigned key string
        if isinstance(ch.shortcut_key, str) and ch.shortcut_key and not ch.disabled:
            _bind(i, ch.shortcut_key)
    return question.ask()


# shortcut_key lets the user jump straight to an item by pressing one key
# (mnemonic where possible), instead of arrowing down. Keys must be unique.
MENU_MAIN = [
    Choice("📥  Download audiobooks", value="download", shortcut_key="d"),
    Choice("🏷️   Enrich existing .m4b files", value="enrich", shortcut_key="e"),
    Choice("🗂️   Organize into Author/Title folders", value="organize", shortcut_key="o"),
    Choice("🧾  Write Audiobookshelf metadata for a library", value="metadata", shortcut_key="m"),
    Choice("📄  Fetch companion PDFs", value="pdfs", shortcut_key="p"),
    Choice("🔍  Audit a folder's tag/chapter/cover health", value="audit", shortcut_key="a"),
    Choice("🩺  Doctor — check downloads will work", value="doctor", shortcut_key="c"),
    Choice("🔄  Refresh library cache", value="sync", shortcut_key="r"),
    Choice("🔑  Account", value="account", shortcut_key="u"),
    Choice("🚪  Exit", value="exit", shortcut_key="q"),
]


def run(profile: str = "default", migration: Migration | None = None) -> None:
    """The menu. ``migration`` is the report of a move out of ``~/.stacks``
    on this run, shown under the banner (the screen is cleared first, so it
    can't be printed before ``run``)."""
    from . import config as _config

    _config.set_profile(profile)
    console.clear()
    banner()
    if migration is not None:
        render_migration(migration)

    status = auth_mod.status(profile)
    if status.get("locked"):
        error(f"couldn't open your saved login ({plain(status['path'])}): {plain(status.get('error', '')[:120])}")
        info(
            "If the password was mistyped, run `stacks` again. If the file is damaged, `stacks auth logout` and sign in again."
        )
        return
    if not status["signed_in"]:
        info("You're not signed in yet.")
        try:
            how = _select(
                "How would you like to sign in?",
                [
                    Choice("Log in to Audible now", "login"),
                    Choice("Import an existing auth file (auth.txt / audible-cli)", "import"),
                    Choice("« not now", "skip"),
                ],
            )
            if how == "login":
                auth_mod.login(profile)
            elif how == "import":
                if not _menu_import(profile):
                    return
            else:
                return
        except auth_mod.AuthError as e:
            error(plain(e))
            return
        except KeyboardInterrupt:
            warn("cancelled")
            return
    else:
        success(f"Signed in as {plain(status.get('name', 'unknown'))} ({plain(status.get('locale', '?'))})")
    console.print(f"  [dim]{random_tagline()}[/dim]\n")

    settings = Settings.load()
    for w in settings.warnings:
        warn(plain(w))

    while True:
        choice = _key_select("What would you like to do?", MENU_MAIN)
        if choice is None or choice == "exit":
            console.print("\n[accent]Happy listening. 🎧[/accent]\n")
            return
        try:
            _dispatch(choice, profile, settings)
        except KeyboardInterrupt:
            warn("cancelled")
        except downloader.DownloadError as e:
            # e.g. ffmpeg or ffprobe missing: a known failure, not a crash
            error(plain(e))
        except Exception as e:  # noqa: BLE001
            error(f"unexpected error: {plain(redact_customer_id(e))}")
            if os.environ.get("STACKS_DEBUG"):
                print_traceback()
        console.print()


def _dispatch(choice: str, profile: str, settings: Settings) -> None:
    if choice == "sync":
        _menu_sync(profile)
    elif choice == "download":
        _menu_download(profile, settings)
    elif choice == "enrich":
        _menu_enrich(settings)
    elif choice == "organize":
        _menu_organize(settings)
    elif choice == "metadata":
        _menu_metadata(profile)
    elif choice == "pdfs":
        _menu_pdfs(profile)
    elif choice == "audit":
        _menu_audit(settings)
    elif choice == "doctor":
        _menu_doctor(profile)
    elif choice == "account":
        _menu_account(profile)


# ------------------------------------------------------------------ sync


def _menu_sync(profile: str) -> list[dict]:
    with open_session(profile) as (_auth, client):
        with console.status("Fetching your Audible library...", spinner="dots12") as st:

            def cb(n):
                st.update(f"Fetching your Audible library... {n} so far")

            items = api.fetch_library(client, refresh=True, progress_cb=cb, warn_cb=lambda m: warn(plain(m)))
    success(f"Cached {len(items)} titles.")
    return items


def _ensure_library(profile: str) -> list[dict]:
    items = catalog.load_cached_items()
    if items:
        return items
    info("No cached library yet — fetching it now (one-time, ~1-2 min).")
    return _menu_sync(profile)


# ------------------------------------------------------------------ download


def pick_books(items: list[dict]) -> list[dict]:
    """Search and select repeatedly, accumulating picks across rounds.

    Each round runs one search and one checkbox; selections carry over, so you
    can pull books from several different searches into a single download.
    Titles already picked show up pre-checked when a later search surfaces them
    again, and un-checking one removes it. Returns the combined selection in
    the order it was made, de-duplicated by ASIN."""
    by_asin = {i["asin"]: i for i in items}
    picked: dict[str, dict] = {}

    while True:
        prompt = (
            f"Search for more (Enter to finish, {len(picked)} selected):"
            if picked
            else "Search your library (title/author/series — Enter for everything):"
        )
        query = _text(prompt)  # Ctrl-C raises KeyboardInterrupt: the whole pick is cancelled
        if picked and query == "":  # empty search once something's picked = done
            break

        matches = catalog.search_items(items, query)
        if not matches:
            warn("no matches")
        else:
            if len(matches) > 200:
                warn(f"{len(matches)} matches — showing the first 200; narrow your search for the rest.")
            shown = matches[:200]
            choices = [
                Choice(strip_control(catalog.label_for(i)), value=i["asin"], checked=i["asin"] in picked) for i in shown
            ]
            chosen = _checkbox("Select books (space to toggle, enter to confirm):", choices)
            chosen_set = set(chosen)
            for a in chosen:
                picked[a] = by_asin[a]
            for i in shown:  # honor un-checks of previously-picked titles shown this round
                if i["asin"] in picked and i["asin"] not in chosen_set:
                    picked.pop(i["asin"], None)

        if not _confirm("Search and add more books?", default=False):
            break

    return list(picked.values())


def _menu_download(profile: str, settings: Settings) -> None:
    items = _ensure_library(profile)
    if not items:
        return
    picked = pick_books(items)
    if not picked:
        info("nothing selected")
        return

    dest = _text("Download into which folder?", default=settings.download_dir) or settings.download_dir
    quality = (
        _select(
            "Audio quality:",
            [Choice("High (best available)", Quality.high.value), Choice("Normal", Quality.normal.value)],
            default=settings.quality,
        )
        or settings.quality
    )
    do_enrich = _confirm("Stamp full metadata + cover art after downloading?", default=settings.auto_enrich)
    do_organize = _confirm("Move into Author/Title folders after downloading?", default=settings.auto_organize)
    do_pdfs = _confirm("Fetch companion PDFs where available?", default=settings.fetch_pdfs)

    panel(
        f"[bold]{len(picked)}[/bold] book(s) → [bold]{plain(dest)}[/bold]\n"
        f"quality: {quality}   enrich: {do_enrich}   organize: {do_organize}   pdfs: {do_pdfs}",
        title="Ready to download",
        style=THEME["accent2"],
    )
    if not _confirm("Go?", default=True):
        return

    dest_path = Path(dest).expanduser()
    with open_session(profile) as (auth, client):
        run_downloads(auth, client, picked, dest_path, quality, settings.workers, do_enrich, do_organize, do_pdfs)


def skip_books_on_disk(items: list[dict], dest_path: Path, roots=()) -> list[dict]:
    """Drop books whose ASIN is already under ``dest_path`` or ``roots`` (e.g.
    moved into ``Author/Title/`` by organize), saying which were skipped.

    The file the downloader itself writes (``<dest>/<Author> - <Title>.m4b``)
    is not skipped: the downloader
    recognises it as already downloaded and the enrich/PDF/organize steps
    still run on it, so a rerun with ``--organize`` files it away."""
    with console.status("Checking for books already on disk...", spinner="dots12"):
        on_disk = organizer.asins_on_disk([dest_path, *roots])
    top = Path(dest_path).resolve()

    def left_to_downloader(item: dict) -> bool:
        # exactly the file download_one checks for, at the top of dest_path
        p = on_disk.get(item["asin"])
        return (
            p is not None
            and p.parent.resolve() == top
            and p.name in (downloader._dest_filename(item), downloader._dest_filename(item, with_asin=True))
        )

    on_disk = {i["asin"]: on_disk[i["asin"]] for i in items if i["asin"] in on_disk and not left_to_downloader(i)}
    keep = [i for i in items if i["asin"] not in on_disk]
    skipped = [i for i in items if i["asin"] in on_disk]
    if skipped:
        info(f"skipping {len(skipped)} book(s) already in your library:")
        for i in skipped[:10]:
            console.print(
                Text.assemble(
                    "    ", literal(i.get("title", i["asin"])), " — ", literal(on_disk[i["asin"]]), style="dim"
                )
            )
        if len(skipped) > 10:
            console.print(f"    [dim]... and {len(skipped) - 10} more[/dim]")
    return keep


@dataclass
class DownloadRun:
    """What ``run_downloads`` did: one result per book handed to the
    downloader (books skipped as already on disk aren't in it), and one line
    per failed follow-up step (tagging, a companion PDF, organizing)."""

    results: list[downloader.DownloadResult] = field(default_factory=list)
    step_failures: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return all(r.ok for r in self.results) and not self.step_failures


def run_downloads(
    auth,
    client,
    items,
    dest_path,
    quality,
    workers,
    do_enrich,
    do_organize,
    do_pdfs,
    skip_existing: bool = True,
    library_roots=(),
) -> DownloadRun:
    """Download, then enrich/fetch PDFs/organize as asked. The returned
    ``DownloadRun`` is ``ok`` only if every download and every follow-up
    step succeeded, so callers can set an exit status from it."""
    run = DownloadRun()
    if skip_existing:
        items = skip_books_on_disk(items, dest_path, library_roots)
        if not items:
            success("every selected book is already on disk")
            return run
    progress = download_progress()
    task_ids = {}
    with progress:
        for item in items:
            task_ids[item["asin"]] = progress.add_task(
                "download", label=strip_control(item.get("title", item["asin"]))[:48], total=None
            )

        def on_progress(asin, done, total):
            tid = task_ids.get(asin)
            if tid is None:
                return
            if total and progress.tasks[tid].total != total:
                progress.update(tid, total=total)
            progress.update(tid, completed=done)

        results = run.results

        def on_done(result):
            results.append(result)
            tid = task_ids.get(result.asin)
            if tid is not None:
                progress.update(tid, completed=progress.tasks[tid].total or 1)

        downloader.download_many(
            auth,
            client,
            items,
            dest_path,
            quality=quality,
            workers=workers,
            on_task_progress=on_progress,
            on_task_done=on_done,
            force=not skip_existing,
        )

    ok = [r for r in results if r.ok]
    failed = [r for r in results if not r.ok]
    if failed:
        error(f"{len(ok)}/{len(results)} downloaded to {plain(dest_path)}; {len(failed)} failed:")
        for r in failed:
            console.print(Text.assemble("    ", literal(r.title, style="danger"), " — ", literal(r.error)))
    else:
        success(f"{len(ok)}/{len(results)} downloaded to {plain(dest_path)}")

    by_asin = {i["asin"]: i for i in items}
    downloaded = [(r, r.path, by_asin[r.asin]) for r in ok if r.path is not None]

    if do_enrich and downloaded:
        tag_failed = []
        with ticking("Stamping metadata", len(downloaded)) as tick:
            # A fresh download carries whatever ffmpeg copied from Audible's
            # container, so it is stamped with force. A file that was already
            # on disk may hold the user's own edits: stamp it without force.
            fresh, existing = tagger.TagOptions(force=True), tagger.TagOptions()
            for r, path, item in downloaded:
                try:
                    tagger.stamp(path, item, existing if r.existing else fresh)
                except Exception as e:  # noqa: BLE001 — one bad file mustn't stop the run
                    tag_failed.append((r.title, str(e)))
                tick()
        if tag_failed:
            error(
                f"metadata stamped on {len(downloaded) - len(tag_failed)}/{len(downloaded)}; {len(tag_failed)} failed:"
            )
            for title, reason in tag_failed:
                console.print(detail_line(title, reason, style="dim"))
            run.step_failures += [f"tagging {strip_control(title)}: {strip_control(why)}" for title, why in tag_failed]
        else:
            success("metadata stamped")

    if do_pdfs and downloaded:
        with ticking("pdf", len(downloaded)) as tick:
            pdfs = ops.fetch_pdfs(auth, [item for _, _, item in downloaded], pdf_cache_dir(), on_item=tick)
        summary = f"companion PDFs: {pdfs.fetched} fetched to {plain(pdfs.out_dir)}, {pdfs.none} book(s) have none"
        if pdfs.failed:
            error(f"{summary}, {len(pdfs.failed)} failed:")
            for title, reason in pdfs.failed:
                console.print(detail_line(title, reason, style="dim"))
            run.step_failures += [f"PDF for {strip_control(title)}: {strip_control(why)}" for title, why in pdfs.failed]
        else:
            success(summary)

    if do_organize and downloaded:
        try:
            aliases = _load_aliases(dest_path / "author_aliases.json")
            files = {path: r.asin for r, path, _ in downloaded}
            by_asin_map = {item["asin"]: item for _, _, item in downloaded}
            entries = organizer.plan(by_asin_map, files, aliases)
            # --redownload: the fresh file replaces the organized copy, or
            # it would stay loose beside it
            organized = ops.apply_organize(entries, dest_path, pdf_cache_dir(), replace=not skip_existing)
        except Exception as e:  # noqa: BLE001 — the downloads themselves are done; say so and fail the run
            error(f"organizing failed: {plain(e)}")
            run.step_failures.append(f"organizing: {strip_control(e)}")
        else:
            done = f"organized {organized.organized} book(s)"
            if organized.failures:
                error(f"{done}; {len(organized.failures)} failed")
            else:
                success(done)
            for line in organized.log:
                if line not in organized.problems:
                    console.print(literal(f"    {line}", style="dim"))
            # a skipped book, a kept metadata.json or a missing cover/PDF is
            # a warning; a book not placed or a sidecar that couldn't be
            # written is a failure of the run
            for line in organized.problems:
                warn(plain(line))
            run.step_failures += [f"organizing: {strip_control(line)}" for line in organized.failures]

    return run


# ------------------------------------------------------------------ enrich


def _menu_enrich(settings: Settings) -> None:
    directory = _text("Folder of .m4b files to enrich (subfolders included):", default=settings.download_dir)
    if not directory:
        return
    d = Path(directory).expanduser()
    if not d.is_dir():
        error(f"{plain(d)} is not a directory")
        return

    items = catalog.load_cached_items()
    if not items:
        warn("no cached library — run 'Refresh library cache' first")
        return
    files = m4b_files(d, recursive=True)
    if not files:
        warn(f"no .m4b files in {plain(d)}")
        return

    force = _confirm("Overwrite tags you've edited? (like --force)", default=False)
    dry_run = _confirm("Dry run first (show what would change, write nothing)?", default=True)
    _run_enrich(files, items, dry_run, force, root=d)
    if dry_run and _confirm("Apply for real now?", default=False):
        _run_enrich(files, items, False, force, root=d)


def _run_enrich(
    files: list[Path], items: list[dict], dry_run: bool, force: bool = False, root: Path | None = None
) -> None:
    with ticking("enrich", len(files)) as tick:
        result = ops.enrich(files, items, tagger.TagOptions(dry_run=dry_run, force=force), on_item=tick)
    render_enrich(result, dry_run, root=root)


# ------------------------------------------------------------------ organize


def _load_aliases(path: Path) -> dict[str, str]:
    """The author alias file's name pairs, warning about entries left out;
    raises :class:`organizer.AliasFileError` for a file that can't be read."""
    aliases, ignored = organizer.load_aliases(path)
    render_ignored_aliases(ignored)
    return aliases


_FORCE_PROMPT = "Replace any metadata.json that differs from what stacks last wrote (e.g. edited in Audiobookshelf)?"


def _menu_organize(settings: Settings) -> None:
    src = _text("Folder of .m4b files to organize:", default=settings.download_dir)
    if not src:
        return
    src_dir = Path(src).expanduser()
    out = _text("Destination library root:", default=str(src_dir / "Library"))
    if not out:
        return
    out_dir = Path(out).expanduser()

    items = catalog.load_cached_items()
    if not items:
        warn("no cached library — run 'Refresh library cache' first")
        return

    try:
        aliases = _load_aliases(src_dir / "author_aliases.json")
    except organizer.AliasFileError as e:
        error(plain(e))
        return
    if not aliases and _confirm("No author-alias file yet — suggest one now?", default=True):
        suggested = organizer.suggest_aliases(items)
        suggested_path = src_dir / "author_aliases.suggested.json"
        write_json(suggested_path, suggested)
        info(
            f"wrote {len(suggested)} proposed merges to {plain(suggested_path)} — review, then rename to author_aliases.json"
        )

    planned = ops.plan_organize(m4b_files(src_dir), items, aliases)
    render_unmatched_files(planned.unmatched, "run 'Enrich' first")
    render_skipped_files(planned.skipped, src_dir)
    if not planned.entries:
        error("nothing to organize")
        return
    render_organize_plan(planned.entries)

    if not _confirm(f"Move {len(planned.entries)} book(s) into {strip_control(out_dir)}?", default=False):
        return
    copy = _confirm("Copy instead of move (uses ~2x disk, leaves originals in place)?", default=False)
    force = _confirm(_FORCE_PROMPT, default=False)
    render_organize(ops.apply_organize(planned.entries, out_dir, pdf_cache_dir(), copy=copy, force=force), out_dir)


# ------------------------------------------------------------------ metadata


def _menu_metadata(profile: str) -> None:
    """Refresh the Audiobookshelf sidecars for an already-organized library —
    `stacks organize` writes them too, this repairs a library in place."""
    directory = _text("Organized library folder:")
    if not directory:
        return
    root = Path(directory).expanduser()
    if not root.is_dir():
        error(f"{plain(root)} is not a directory")
        return

    items = _ensure_library(profile)
    force = _confirm(_FORCE_PROMPT, default=False)

    with console.status(f"Writing metadata.json + audible.json under {plain(root)}...", spinner="dots12"):
        result = ops.write_metadata(root, items, force=force)
    render_metadata(result, root, kept_hint="re-run and answer yes to replace them", enrich_hint="run 'Enrich' first")


# ------------------------------------------------------------------ pdfs


def _menu_pdfs(profile: str) -> None:
    items = _ensure_library(profile)
    have_pdf = [i for i in items if i.get("pdf_url")]
    if not have_pdf:
        info("no titles in your library have a companion PDF")
        return

    info(f"{len(have_pdf)} title(s) in your library have a companion PDF.")
    picked = pick_books(have_pdf)  # same search-and-select picker as downloading
    if not picked:
        info("nothing selected")
        return

    dest_dir = Path(_text("Save PDFs to:", default=str(pdf_cache_dir())) or pdf_cache_dir()).expanduser()
    with open_session(profile) as (auth, _client):
        with ticking("pdf", len(picked)) as tick:
            result = ops.fetch_pdfs(auth, picked, dest_dir, on_item=tick)
    render_pdfs(result)


# ------------------------------------------------------------------ audit


def _menu_audit(settings: Settings) -> None:
    directory = _text("Folder to audit:", default=settings.download_dir)
    if not directory:
        return
    d = Path(directory).expanduser()
    if not d.is_dir():
        error(f"{plain(d)} is not a directory")
        return

    with console.status(f"Probing .m4b files in {plain(d)}...", spinner="dots12"):
        result = ops.audit(d)
    if not result.rows:
        warn("no .m4b files found")
        return
    render_audit(result, d)


# ------------------------------------------------------------------ doctor


def _menu_doctor(profile: str) -> None:
    online = _confirm("Also make a live Audible API call to confirm your login still works?", default=False)
    if online:
        # no spinner: opening the session may prompt for the auth-file
        # password, and a live spinner would draw over the prompt
        info("Running preflight checks...")
        checks = doctor_mod.run_checks(profile, online=True)
    else:
        with console.status("Running preflight checks...", spinner="dots12"):
            checks = doctor_mod.run_checks(profile, online=False)
    render_doctor(checks)


# ------------------------------------------------------------------ account


def _menu_import(profile: str) -> bool:
    """Ask for an auth file and import it into ``profile``. False when no
    path was given; AuthError when the import fails or a password prompt is
    cancelled; KeyboardInterrupt when another prompt is."""
    path = _text("Path to the existing auth file:")
    if not path:
        return False
    encrypt = _confirm("Password-protect the copy stacks saves?", default=True)
    dest_password = _new_file_password(encrypt)
    path = Path(path).expanduser()
    auth_mod.import_file(path, profile, dest_password=dest_password)
    render_imported(path, profile)
    auth_mod.offer_keyring(profile, dest_password, lambda q: _confirm(q, default=False))
    return True


def _menu_account(profile: str) -> None:
    choice = _key_select(
        "Account",
        [
            Choice("Show status", "status", shortcut_key="s"),
            Choice("Import an existing auth file", "import", shortcut_key="i"),
            Choice("Switch profile", "switch", shortcut_key="w"),
            Choice("Sign out", "logout", shortcut_key="o"),
            Choice("« back", "back", shortcut_key="b"),
        ],
    )
    if choice == "status":
        render_auth_status(auth_mod.status(profile))
    elif choice == "import":
        try:
            _menu_import(profile)
        except auth_mod.AuthError as e:
            error(plain(e))
    elif choice == "logout":
        if _confirm(
            f"Sign out profile '{profile}'? This deregisters the device with Amazon and deletes the local auth file.",
            default=False,
        ):
            removed, note = auth_mod.logout(profile)
            if removed:
                success(plain(note))
            else:
                warn(plain(note))
                if _confirm(
                    "Delete the local auth file anyway, leaving the device registered with Amazon?", default=False
                ):
                    _, note = auth_mod.logout(profile, deregister=False)
                    success(plain(note))
    elif choice == "switch":
        info("Run `stacks --profile <name>` to use a different saved login.")
