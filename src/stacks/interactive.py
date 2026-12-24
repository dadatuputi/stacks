"""The interactive menu you get from running `stacks` with no arguments."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

import questionary
from prompt_toolkit import Application
from prompt_toolkit.key_binding import KeyBindings
from prompt_toolkit.layout import Layout
from prompt_toolkit.layout.containers import Window
from prompt_toolkit.layout.controls import FormattedTextControl
from prompt_toolkit.styles import Style as PTStyle
from questionary import Choice
from rich.text import Text

from . import api, audit as audit_mod, auth as auth_mod, catalog, doctor as doctor_mod, downloader, matcher, organizer, tagger
from .config import Quality, Settings, pdf_cache_dir
from .session import open_session
from .ui import (THEME, banner, console, detail_line, download_progress, error, info, literal, make_table, panel, plain, print_traceback,
                 random_tagline, render_doctor, step_progress, strip_control, success, warn)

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


def _select(message: str, choices, **kw):
    return questionary.select(message, choices=choices, style=_STYLE, qmark=QMARK, **kw).ask()


def _checkbox(message: str, choices, **kw):
    return questionary.checkbox(message, choices=choices, style=_STYLE, qmark=QMARK, **kw).ask()


def _text(message: str, **kw):
    return questionary.text(message, style=_STYLE, qmark=QMARK, **kw).ask()


def _confirm(message: str, default: bool = True):
    return questionary.confirm(message, default=default, style=_STYLE, qmark=QMARK).ask()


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


_MENU_STYLE = PTStyle.from_dict(
    {
        "qmark": "#7dd3fc bold",
        "message": "bold",
        "pointer": "#7dd3fc bold",
        "highlighted": "#7dd3fc bold",
        "key": "#c084fc bold",
        "hint": "#6b7280",
    }
)


def _choice_title(ch) -> str:
    t = getattr(ch, "title", ch)
    if isinstance(t, str):
        return t
    if isinstance(t, list):  # prompt_toolkit formatted-text fragments
        return "".join(frag[1] for frag in t)
    return str(t)


def _key_select(message: str, choices, *, inp=None, out=None):
    """A single-keypress menu: pressing a choice's shortcut key selects AND
    confirms it in one press (no Enter). Arrow keys + Enter still work, and
    Ctrl-C cancels (returns None). Mirrors questionary's look via _MENU_STYLE.

    `inp`/`out` are for tests (a pipe input + DummyOutput); production leaves
    them None so prompt_toolkit uses the real terminal."""
    items = list(choices)
    index = [0]
    n = len(items)

    def render():
        frags = [
            ("class:qmark", "? "),
            ("class:message", f"{message}  "),
            ("class:hint", "(press a highlighted key, or ↑↓ then Enter)\n"),
        ]
        for i, ch in enumerate(items):
            key = getattr(ch, "shortcut_key", None) or " "
            title = _choice_title(ch)
            pointer_style = "class:pointer" if i == index[0] else ""
            title_style = "class:highlighted" if i == index[0] else ""
            frags += [
                (pointer_style, " ❯ " if i == index[0] else "   "),
                ("class:key", f"{key}  "),
                (title_style, f"{title}\n"),
            ]
        return frags

    kb = KeyBindings()

    @kb.add("up")
    def _(event):
        index[0] = (index[0] - 1) % n

    @kb.add("down")
    def _(event):
        index[0] = (index[0] + 1) % n

    @kb.add("enter")
    def _(event):
        event.app.exit(result=items[index[0]].value)

    @kb.add("c-c")
    def _(event):
        event.app.exit(result=None)

    def _bind(choice):
        @kb.add(choice.shortcut_key, eager=True)
        def _(event):
            event.app.exit(result=choice.value)

    for ch in items:
        if getattr(ch, "shortcut_key", None):
            _bind(ch)

    app = Application(
        layout=Layout(Window(FormattedTextControl(render), always_hide_cursor=True)),
        key_bindings=kb,
        style=_MENU_STYLE,
        erase_when_done=True,
        input=inp,
        output=out,
    )
    result = app.run()
    if result is not None:  # leave a compact record of the choice, like questionary
        picked = next((c for c in items if c.value == result), None)
        if picked is not None:
            console.print(f"[accent]?[/accent] {plain(message)} [accent2]{plain(_choice_title(picked))}[/accent2]")
    return result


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


def run(profile: str = "default") -> None:
    from . import config as _config

    _config.set_profile(profile)
    console.clear()
    banner()

    status = auth_mod.status(profile)
    if status.get("locked"):
        error(f"couldn't open your saved login ({plain(status['path'])}): {plain(status.get('error', '')[:120])}")
        info("If the password was mistyped, run `stacks` again. If the file is damaged, `stacks auth logout` and sign in again.")
        return
    if not status["signed_in"]:
        info("You're not signed in yet.")
        how = _select(
            "How would you like to sign in?",
            [
                Choice("Log in to Audible now", "login"),
                Choice("Import an existing auth file (auth.txt / audible-cli)", "import"),
                Choice("« not now", "skip"),
            ],
        )
        try:
            if how == "login":
                auth_mod.login(profile)
            elif how == "import":
                path = _text("Path to the existing auth file:")
                if not path:
                    return
                encrypt = _confirm("Password-protect the copy stacks saves?", default=True)
                if encrypt is None:
                    raise auth_mod.AuthError("import cancelled")
                dest_password = _new_file_password(encrypt)
                auth_mod.import_file(Path(path).expanduser(), profile, dest_password=dest_password)
            else:
                return
        except auth_mod.AuthError as e:
            error(plain(e))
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
        except Exception as e:  # noqa: BLE001
            error(f"unexpected error: {plain(e)}")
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
    with open_session(profile) as (auth, client):
        with console.status("Fetching your Audible library...", spinner="dots12") as st:
            def cb(n):
                st.update(f"Fetching your Audible library... {n} so far")
            items = api.fetch_library(client, refresh=True, progress_cb=cb)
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
        query = _text(prompt)
        if query is None:  # cancelled
            break
        if picked and query == "":  # empty search once something's picked = done
            break

        matches = catalog.search_items(items, query)
        if not matches:
            warn("no matches")
        else:
            if len(matches) > 200:
                warn(f"{len(matches)} matches — showing the first 200; narrow your search for the rest.")
            shown = matches[:200]
            choices = [Choice(strip_control(catalog.label_for(i)), value=i["asin"], checked=i["asin"] in picked) for i in shown]
            chosen = _checkbox("Select books (space to toggle, enter to confirm):", choices)
            if chosen is not None:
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
    quality = _select("Audio quality:", [Choice("High (best available)", Quality.high.value), Choice("Normal", Quality.normal.value)],
                      default=settings.quality) or settings.quality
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
        return p is not None and p.parent.resolve() == top and p.name in (
            downloader._dest_filename(item), downloader._dest_filename(item, with_asin=True))

    on_disk = {i["asin"]: on_disk[i["asin"]] for i in items if i["asin"] in on_disk and not left_to_downloader(i)}
    keep = [i for i in items if i["asin"] not in on_disk]
    skipped = [i for i in items if i["asin"] in on_disk]
    if skipped:
        info(f"skipping {len(skipped)} book(s) already in your library:")
        for i in skipped[:10]:
            console.print(Text.assemble("    ", literal(i.get("title", i["asin"])), " — ", literal(on_disk[i["asin"]]), style="dim"))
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


def run_downloads(auth, client, items, dest_path, quality, workers, do_enrich, do_organize, do_pdfs,
                  skip_existing: bool = True, library_roots=()) -> DownloadRun:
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
            task_ids[item["asin"]] = progress.add_task("download", label=strip_control(item.get("title", item["asin"]))[:48], total=None)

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
            auth, client, items, dest_path, quality=quality, workers=workers,
            on_task_progress=on_progress, on_task_done=on_done, force=not skip_existing,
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
    downloaded = [(r, by_asin[r.asin]) for r in ok if r.path]

    if do_enrich and downloaded:
        tag_failed = []
        with step_progress("Stamping metadata") as p:
            t = p.add_task("tag", total=len(downloaded))
            # A fresh download carries whatever ffmpeg copied from Audible's
            # container, so it is stamped with force. A file that was already
            # on disk may hold the user's own edits: stamp it without force.
            fresh, existing = tagger.TagOptions(force=True), tagger.TagOptions()
            for r, item in downloaded:
                try:
                    tagger.stamp(r.path, item, existing if r.existing else fresh)
                except Exception as e:  # noqa: BLE001 — one bad file mustn't stop the run
                    tag_failed.append((r.title, str(e)))
                p.advance(t)
        if tag_failed:
            error(f"metadata stamped on {len(downloaded) - len(tag_failed)}/{len(downloaded)}; {len(tag_failed)} failed:")
            for title, reason in tag_failed:
                console.print(detail_line(title, reason, style="dim"))
            run.step_failures += [f"tagging {strip_control(title)}: {strip_control(why)}" for title, why in tag_failed]
        else:
            success("metadata stamped")

    if do_pdfs and downloaded:
        pdf_dir = pdf_cache_dir()
        got, none, pdf_failed = 0, 0, []
        with step_progress("Fetching companion PDFs") as p:
            t = p.add_task("pdf", total=len(downloaded))
            for r, item in downloaded:
                if not item.get("pdf_url"):
                    none += 1
                else:
                    fetched, reason = api.fetch_companion_pdf(auth, item, pdf_dir / f"{item['asin']}.pdf")
                    if fetched:
                        got += 1
                    else:
                        pdf_failed.append((r.title, reason))
                p.advance(t)
        summary = f"companion PDFs: {got} fetched to {plain(pdf_dir)}, {none} book(s) have none"
        if pdf_failed:
            error(f"{summary}, {len(pdf_failed)} failed:")
            for title, reason in pdf_failed:
                console.print(detail_line(title, reason, style="dim"))
            run.step_failures += [f"PDF for {strip_control(title)}: {strip_control(why)}" for title, why in pdf_failed]
        else:
            success(summary)

    if do_organize and downloaded:
        try:
            aliases = organizer.load_aliases(dest_path / "author_aliases.json")
            files = {r.path: r.asin for r, _ in downloaded}
            by_asin_map = {item["asin"]: item for _, item in downloaded}
            entries = organizer.plan(by_asin_map, files, aliases)
            log = organizer.apply_plan(entries, dest_path, pdf_cache_dir(), write_cover=True, copy=False)
        except Exception as e:  # noqa: BLE001 — the downloads themselves are done; say so and fail the run
            error(f"organizing failed: {plain(e)}")
            run.step_failures.append(f"organizing: {strip_control(e)}")
        else:
            problems = organizer.problems(log)
            failures = organizer.failures(log)
            done = f"organized {len(entries) - organizer.skipped_count(log)} book(s)"
            if failures:
                error(f"{done}; couldn't write sidecars for {len(failures)}")
            else:
                success(done)
            for line in log:
                if line not in problems:
                    console.print(literal(f"    {line}", style="dim"))
            # a skipped book or a kept metadata.json is a warning; a sidecar
            # that couldn't be written is a failure of the run
            for line in problems:
                warn(plain(line))
            run.step_failures += [f"organizing: {strip_control(line)}" for line in failures]

    return run


# ------------------------------------------------------------------ enrich


def _menu_enrich(settings: Settings) -> None:
    directory = _text("Folder of .m4b files to enrich:", default=settings.download_dir)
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

    force = bool(_confirm("Overwrite tags you've edited? (like --force)", default=False))
    dry_run = _confirm("Dry run first (show what would change, write nothing)?", default=True)
    _run_enrich(d, items, dry_run, force)
    if dry_run and _confirm("Apply for real now?", default=False):
        _run_enrich(d, items, False, force)


def _run_enrich(directory: Path, items: list[dict], dry_run: bool, force: bool = False) -> None:
    by_asin, by_title = matcher.build_index(items)
    files = sorted(directory.glob("*.m4b"))
    if not files:
        warn(f"no .m4b files in {plain(directory)}")
        return

    opts = tagger.TagOptions(dry_run=dry_run, force=force)
    failed: list = []
    matched, unmatched = 0, []
    table = make_table("Enrichment plan" if dry_run else "Enrichment results", ["File", "Match", "Changes"])
    with step_progress("Matching + tagging") as p:
        t = p.add_task("enrich", total=len(files))
        for f in files:
            result = matcher.match_file(f, by_asin, by_title)
            if result.item is None:
                unmatched.append((f, result.how))
                table.add_row(literal(f.name[:50]), "[danger]no match[/danger]", literal(result.how[:40]))
            else:
                matched += 1
                try:
                    changed = ", ".join(tagger.stamp(f, result.item, opts))[:60] or "-"
                except Exception as e:  # noqa: BLE001 — one bad file mustn't stop the run
                    failed.append(f)
                    changed = literal(f"failed: {str(e)[:50]}", style="danger")
                else:
                    changed = literal(changed)
                table.add_row(literal(f.name[:50]), literal(result.how, style="success"), changed)
            p.advance(t)
    console.print(table)
    (success if matched == len(files) else warn)(f"{matched}/{len(files)} matched")
    if failed:
        warn(f"{len(failed)} file(s) couldn't be tagged (read-only? disk full?)")
    if unmatched:
        warn(f"{len(unmatched)} unmatched")


# ------------------------------------------------------------------ organize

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
    by_asin = {i["asin"]: i for i in items}

    alias_path = src_dir / "author_aliases.json"
    aliases = organizer.load_aliases(alias_path)
    if not aliases and _confirm("No author-alias file yet — suggest one now?", default=True):
        suggested = organizer.suggest_aliases(items)
        suggested_path = src_dir / "author_aliases.suggested.json"
        organizer.write_suggested_aliases(suggested_path, suggested)
        info(f"wrote {len(suggested)} proposed merges to {plain(suggested_path)} — review, then rename to author_aliases.json")

    files, unmatched = {}, []
    for p in sorted(src_dir.glob("*.m4b")):
        asin = organizer.file_asin(p)
        if asin and asin in by_asin:
            files[p] = asin
        else:
            unmatched.append(p)
    if unmatched:
        warn(f"{len(unmatched)} files have no ASIN tag/filename match — run 'Enrich' first")
    if not files:
        error("nothing to organize")
        return

    entries = organizer.plan(by_asin, files, aliases)
    table = make_table("Organize plan", ["Destination", "Source file"])
    for e in sorted(entries, key=lambda e: str(e.dir)):
        table.add_row(literal(f"{e.dir}/{e.m4b_name}"), literal(e.src.name[:50]))
    console.print(table)

    if not _confirm(f"Move {len(entries)} book(s) into {strip_control(out_dir)}?", default=False):
        return
    copy = _confirm("Copy instead of move (uses ~2x disk, leaves originals in place)?", default=False)
    force = _confirm(_FORCE_PROMPT, default=False)
    log = organizer.apply_plan(entries, out_dir, pdf_cache_dir(), write_cover=True, copy=copy, force=force)
    for line in organizer.problems(log):
        warn(plain(line))
    done = error if organizer.failures(log) else success
    done(f"organized {len(entries) - organizer.skipped_count(log)} book(s) into {plain(out_dir)}")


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
    by_asin = {i["asin"]: i for i in items}
    force = _confirm(_FORCE_PROMPT, default=False)

    with console.status(f"Writing metadata.json + audible.json under {plain(root)}...", spinner="dots12"):
        targets, unmatched, mixed = organizer.sidecar_targets(root, by_asin)
        written, kept, failed = organizer.write_metadata(targets, force=force)

    if kept:
        warn(f"{len(kept)} metadata.json file(s) differ from what stacks last wrote (edited in Audiobookshelf?) — kept; "
             "re-run and answer yes to replace them")
    for folder, reason in failed:
        warn(f"couldn't write sidecars in {plain(folder)}: {plain(reason)}")

    if mixed:
        warn(f"skipped {len(mixed)} folder(s) holding more than one book — organize them first")
    if unmatched:
        warn(f"{len(unmatched)} file(s) have no ASIN match — enrich them first")
    if not targets:
        error(f"no matching .m4b files under {plain(root)}")
        return
    (error if failed else success)(f"wrote metadata.json + audible.json for {written} book(s)")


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
    dest_dir.mkdir(parents=True, exist_ok=True)

    with open_session(profile) as (auth, client):
        ok, fail = 0, []
        with step_progress("Fetching companion PDFs") as p:
            t = p.add_task("pdf", total=len(picked))
            for item in picked:
                success_, reason = api.fetch_companion_pdf(auth, item, dest_dir / f"{item['asin']}.pdf")
                if success_:
                    ok += 1
                else:
                    fail.append((item.get("title", item["asin"]), reason))
                p.advance(t)
    if fail:
        warn(f"{ok}/{len(picked)} PDFs in {plain(dest_dir)}; {len(fail)} failed:")
        for title, reason in fail[:10]:
            console.print(detail_line(title[:50], reason, style="dim"))
    else:
        success(f"{ok}/{len(picked)} PDFs in {plain(dest_dir)}")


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
        rows = audit_mod.audit_dir(d)
    if not rows:
        warn("no .m4b files found")
        return
    s = audit_mod.summarize(rows)

    panel(
        f"[bold]{s['n']}[/bold] files, [danger]{len(s['errors'])}[/danger] unreadable\n"
        f"chapters present: [bold]{s['with_chapters']}/{s['total_files']}[/bold] "
        f"([bold]{s['fully_titled_chapters']}[/bold] fully titled)\n"
        f"cover art: [bold]{s['covers']}/{s['total_files']}[/bold]",
        title=Text.assemble("Audit — ", literal(d)),
        style=THEME["accent"],
    )

    table = make_table("Tag coverage", ["Tag", "Coverage"])
    for label, n in s["tag_coverage"].items():
        style = "success" if n == s["total_files"] else ("warn" if n else "danger")
        table.add_row(literal(label), f"[{style}]{n}/{s['total_files']}[/{style}]")
    console.print(table)

    if s["errors"]:
        warn(f"{len(s['errors'])} unreadable file(s):")
        for name, why in s["errors"][:10]:
            console.print(detail_line(name, why, style="dim"))

    if s["no_chapters"]:
        warn(f"{len(s['no_chapters'])} file(s) with no chapters:")
        for f in s["no_chapters"][:10]:
            console.print(Text.assemble("    ", literal(f), style="dim"))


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
        s = auth_mod.status(profile)
        table = make_table("Account", ["Field", "Value"])
        for k, v in s.items():
            table.add_row(literal(k), literal(v))
        console.print(table)
    elif choice == "import":
        path = _text("Path to the existing auth file:")
        if not path:
            return
        encrypt = _confirm("Password-protect the copy stacks saves?", default=True)
        try:
            if encrypt is None:
                raise auth_mod.AuthError("import cancelled")
            dest_password = _new_file_password(encrypt)
            auth_mod.import_file(Path(path).expanduser(), profile, dest_password=dest_password)
            success(f"imported into profile '{profile}'")
        except auth_mod.AuthError as e:
            error(plain(e))
    elif choice == "logout":
        if _confirm(f"Sign out profile '{profile}'? This deregisters the device with Amazon and deletes the local auth file.", default=False):
            removed, note = auth_mod.logout(profile)
            if removed:
                success(plain(note))
            else:
                warn(plain(note))
                if _confirm("Delete the local auth file anyway, leaving the device registered with Amazon?", default=False):
                    _, note = auth_mod.logout(profile, deregister=False)
                    success(plain(note))
    elif choice == "switch":
        info("Run `stacks --profile <name>` to use a different saved login.")
