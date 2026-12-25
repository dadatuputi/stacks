"""Paths and persistent settings for stacks.

Config files (logins, settings, keyring markers) live in the platform's
config folder and the library cache in its cache folder, as ``platformdirs``
names them: ``~/.config/stacks`` and ``~/.cache/stacks`` on Linux,
``~/Library/Application Support/stacks`` and ``~/Library/Caches/stacks`` on
macOS. ``STACKS_HOME`` puts everything under one folder instead, as before.
Versions before that used ``~/.stacks``; the first run renames it to the
config folder (``migrate``). Nothing here talks to the network.
"""

from __future__ import annotations

import contextlib
import errno
import json
import os
import re
import stat
from dataclasses import dataclass, field, fields
from enum import StrEnum
from pathlib import Path

import platformdirs

APP_NAME = "stacks"
#: Left in ``~/.stacks`` after it has moved.
MOVED_NOTE = "MOVED.txt"
_WINDOWS = os.name == "nt"


class HomeDirError(RuntimeError):
    """The stacks config or cache folder can't be used safely."""


def legacy_home() -> Path:
    """``~/.stacks``, where versions before the platformdirs layout kept everything."""
    return Path.home() / ".stacks"


@dataclass
class Migration:
    """What ``migrate`` did with ``~/.stacks``. ``error`` set means nothing
    moved and ``~/.stacks`` stays in use for this run. Otherwise ``moved``
    says whether this run moved it, and ``warnings`` are problems to show
    either way (after a move, or about a ``~/.stacks`` left alone)."""

    legacy: Path
    config: Path
    cache: Path
    error: str | None = None
    moved: bool = False
    cache_moved: bool = False
    #: whether a login (``auth-*.json``) moved, not just settings.json
    login_moved: bool = False
    warnings: list[str] = field(default_factory=list)


#: (config, cache, fallback reason) by (legacy, new config, new cache): the
#: migration runs once per process, and a test's other paths get their own entry.
_resolved: dict[tuple[Path, Path, Path], tuple[Path, Path, str | None]] = {}
#: A migration report not yet handed to ``migrate``'s caller.
_pending: list[Migration] = []


def _roots() -> tuple[Path, Path, str | None]:
    """The (config, cache) folders for this run, and why ``~/.stacks`` is
    still in use if it is, moving ``~/.stacks`` across the first time."""
    override = os.environ.get("STACKS_HOME")
    if override:
        root = Path(override).expanduser()
        return root, root / "cache", None
    legacy = legacy_home()
    cfg = platformdirs.user_config_path(APP_NAME, appauthor=False)
    cache = platformdirs.user_cache_path(APP_NAME, appauthor=False)
    key = (legacy, cfg, cache)
    if key not in _resolved:
        report = _migrate(legacy, cfg, cache)
        if report is not None:
            _pending.append(report)
        if report is not None and report.error:
            _resolved[key] = (legacy, legacy / "cache", report.error)
        else:
            _resolved[key] = (cfg, cache, None)
    return _resolved[key]


def migrate() -> Migration | None:
    """Run the move from ``~/.stacks`` if it hasn't run yet, and return its
    report once (None when there was nothing to move or this run already
    reported)."""
    _roots()
    return _pending.pop() if _pending else None


def fallback_reason() -> str | None:
    """Why this run uses ``~/.stacks`` instead of the standard folders, or
    None when it doesn't."""
    return _roots()[2]


def legacy_auth_files() -> list[Path]:
    """Logins in ``~/.stacks`` while stacks uses another folder. None with
    ``STACKS_HOME`` set (then ``~/.stacks`` is simply not in use), or when
    ``~/.stacks`` belongs to another user: those logins aren't this user's
    to move."""
    if os.environ.get("STACKS_HOME"):
        return []
    legacy = legacy_home()
    if os.path.realpath(_roots()[0]) == os.path.realpath(legacy) or _owner(legacy) not in (None, _uid()):
        return []
    return [p for p in _config_files(legacy) or [] if p.name != "settings.json"]


def older_stacks_note(legacy: Path, cfg: Path, *, login_moved: bool = True) -> str:
    """What to do about an older stacks that still reads ``legacy``
    (``~/.stacks``). The one copy of this advice: MOVED.txt, the move's
    report, the warning about files left in ``~/.stacks`` and ``stacks
    doctor`` all print it. ``login_moved=False`` when ``legacy`` still holds
    a login, which an older stacks then does find. On Windows the old
    ``<config>/cache`` is the new ``<config>\\Cache``, so the note says
    nothing about a separate cache there."""
    note = f"An older stacks still looks in {legacy}" + (" and won't find your login" if login_moved else "")
    note += f": upgrade it, or run it with STACKS_HOME={cfg}"
    if not _WINDOWS:
        note += (
            f". That older stacks then keeps its library cache and PDFs in {cfg / 'cache'}, separate from the new cache"
        )
    return note


def leftover_cache_note(old_cache: Path, cache: Path) -> str:
    """What to do with a cache the move left in ``<config>/cache``. The one
    copy of this advice, printed by the move's report, MOVED.txt and
    ``stacks doctor``."""
    return (
        f"`stacks library sync` rebuilds the library cache in {cache}. {old_cache} also holds downloaded "
        f"PDFs (pdfs/): move that folder to {cache} first, or run `stacks pdfs` again; then {old_cache} "
        "can be deleted"
    )


def _uid() -> int | None:
    return os.getuid() if hasattr(os, "getuid") else None


def _owner(p: Path) -> int | None:
    """The uid owning ``p`` (links followed), or None where there are no
    uids or ``p`` can't be read (a dangling link, say)."""
    if _uid() is None:
        return None
    try:
        return p.stat().st_uid
    except OSError:
        return None


def _config_files(folder: Path) -> list[Path] | None:
    """The logins and settings in ``folder``, or None when it can't be listed."""
    try:
        return sorted(
            p
            for p in folder.iterdir()
            if p.name == "settings.json" or (p.name.startswith("auth-") and p.suffix == ".json")
        )
    except OSError:
        return None


def _has_config(folder: Path) -> bool:
    """True when ``folder`` holds a login or settings."""
    return bool(_config_files(folder))


def same_folder(a: Path, b: Path) -> bool:
    """True when ``a`` and ``b`` are one existing folder (links followed).
    Compared by file identity, not by path: on a case-insensitive disk
    (Windows, macOS) ``<config>/cache`` and ``<config>/Cache`` are the same
    folder, and only Windows' ``realpath`` returns the case on disk."""
    try:
        return os.path.samefile(a, b)
    except OSError:
        return False


def _overlaps(a: Path, b: Path) -> bool:
    """True when ``a`` and ``b``, links resolved, are the same folder or one
    lies inside the other."""
    ra, rb = Path(os.path.realpath(a)), Path(os.path.realpath(b))
    return ra == rb or ra.is_relative_to(rb) or rb.is_relative_to(ra)


def _is_empty_or_missing(d: Path) -> bool:
    try:
        return not any(d.iterdir())
    except FileNotFoundError:
        return True
    except OSError:
        return False


def _migrate(legacy: Path, cfg: Path, cache: Path) -> Migration | None:
    """Move ``~/.stacks`` to the config folder with one ``os.rename``, then
    its ``cache`` subfolder to the cache folder with another.

    Runs only when ``~/.stacks`` is a real folder (not a link) the user owns
    and holds a login or settings, and the config folder holds neither. A
    rename can't half-finish and nothing is copied or deleted: if it fails
    (another filesystem, a folder in the way, permissions), everything stays
    where it was and ``error`` says why; this run then uses ``~/.stacks``.
    A failed cache rename leaves the old cache in ``<config>/cache`` and is
    only a warning."""
    try:
        is_link = stat.S_ISLNK(legacy.lstat().st_mode)
    except OSError:
        return None
    report = Migration(legacy, cfg, cache)
    found = _config_files(legacy)  # links followed; None when unreadable
    owner = _owner(legacy)
    if owner not in (None, _uid()):
        if found == []:
            return None
        report.warnings.append(
            f"{legacy} belongs to another user (uid {owner}), so stacks doesn't read or move it; it uses {cfg}"
        )
        return report
    if not found:
        return None  # nothing to move: empty, a dangling link, or only MOVED.txt from an earlier move
    keep = f"Move it to {cfg} yourself, or set STACKS_HOME={os.path.realpath(legacy)} to keep using it"
    for new in (cfg, cache):
        if _overlaps(new, legacy):  # first: a config folder linked to ~/.stacks holds its config
            report.error = (
                f"{new} is {legacy}, or inside it, or holds it (through a link), so stacks won't move it. {keep}"
            )
            return report
    if _has_config(cfg):
        # Moved before; an older stacks has written here since. Keep using cfg.
        # List again: another stacks may have moved it since the first listing,
        # leaving only MOVED.txt, and then there is nothing left to warn about.
        found = _config_files(legacy)
        if not found:
            return None
        report.warnings.append(
            f"{legacy} still holds {', '.join(p.name for p in found)}, which stacks doesn't read: it uses {cfg}. "
            f"An older stacks may have written it there. {older_stacks_note(legacy, cfg, login_moved=False)}. "
            f"Deleting or moving {'that file' if len(found) == 1 else 'those files'} out of {legacy} stops this "
            "warning; `stacks doctor` shows it too"
        )
        return report

    def failed(why: str) -> Migration | None:
        if _has_config(cfg):
            return None  # another stacks moved it at the same moment, and reports it
        report.error = why
        return report

    if is_link:
        return failed(f"{legacy} is a link, so stacks won't move it. {keep}")
    if os.path.islink(cfg):
        return failed(
            f"{cfg} is a link, so stacks won't move {legacy} onto it. Replace the link with a folder, "
            f"or set STACKS_HOME={os.path.realpath(legacy)} to keep using {legacy}"
        )
    if not _is_empty_or_missing(cfg):
        return failed(
            f"{cfg} already exists and holds other files, so stacks won't move {legacy} onto it. "
            f"Move them out of the way, or set STACKS_HOME={os.path.realpath(legacy)} to keep using it"
        )
    try:
        cfg.parent.mkdir(parents=True, exist_ok=True)
        if _WINDOWS:
            with contextlib.suppress(OSError):
                cfg.rmdir()  # Windows' rename won't replace even an empty folder; a non-empty one stays
        os.rename(legacy, cfg)
    except OSError as e:
        if e.errno == errno.ENOENT:
            return None  # ~/.stacks is gone: another stacks moved it at the same moment
        return failed(f"{e.strerror or e}. {keep}")
    report.moved = True
    report.login_moved = any(p.name != "settings.json" for p in found)
    with contextlib.suppress(OSError):
        cfg.chmod(0o700)  # older versions made ~/.stacks with the umask's mode

    old_cache = cfg / "cache"
    if os.path.lexists(old_cache):
        why = None
        if same_folder(old_cache, cache):
            report.cache_moved = True  # already there (Windows: the cache folder is <config>\\Cache)
        elif os.path.islink(cache) or os.path.islink(old_cache) or _overlaps(cache, old_cache):
            why = f"{cache} or {old_cache} is a link, or one lies inside the other"
        elif not _is_empty_or_missing(cache):
            why = f"{cache} already holds files"
        else:
            try:
                cache.parent.mkdir(parents=True, exist_ok=True)
                os.rename(old_cache, cache)
                report.cache_moved = True
                with contextlib.suppress(OSError):
                    cache.chmod(0o700)
            except OSError as e:
                why = e.strerror or str(e)
        if why:
            report.warnings.append(
                f"the library cache stayed in {old_cache} ({why}). {leftover_cache_note(old_cache, cache)}"
            )
    if report.cache_moved or not os.path.lexists(old_cache):
        cache_line = f"Library cache and PDFs: {cache}"
    else:
        cache_line = (
            f"Library cache and PDFs: still in {old_cache}, not moved to {cache}.\n"
            f"{leftover_cache_note(old_cache, cache)}."
        )

    try:
        legacy.mkdir(mode=0o700)
        (legacy / MOVED_NOTE).write_text(
            "stacks moved its files out of this folder.\n\n"
            f"Login, settings and keyring files: {cfg}\n"
            f"{cache_line}\n\n"
            f"{older_stacks_note(legacy, cfg, login_moved=report.login_moved)}.\n",
            encoding="utf-8",
        )
    except OSError as e:
        report.warnings.append(f"couldn't leave {legacy / MOVED_NOTE} saying where things went ({e.strerror or e})")
    return report


def _private_dir(root: Path, tighten: bool) -> Path:
    """Create ``root`` owner-only (0700) if missing, and check it: refuse a
    non-folder or a folder owned by another user, who could read or replace
    the files in it. An existing folder is tightened to 0700 when ``tighten``."""
    try:
        root.mkdir(mode=0o700, parents=True)
        created = True
    except FileExistsError:
        created = False
    try:
        st = root.stat()
    except OSError as e:
        raise HomeDirError(f"can't use {root} as a stacks folder: {e.strerror}") from None
    if not stat.S_ISDIR(st.st_mode):
        raise HomeDirError(f"{root} isn't a folder — move it out of the way, or set STACKS_HOME to a folder you own")
    if hasattr(os, "getuid") and st.st_uid != os.getuid():
        raise HomeDirError(
            f"{root} belongs to another user (uid {st.st_uid}), who could read or replace your Audible "
            f"login or library there — make it yours again (chown it to your user), or set STACKS_HOME "
            "to a folder you own"
        )
    if (created or tighten) and st.st_mode & 0o077:
        with contextlib.suppress(OSError):
            root.chmod(0o700)
    return root


def home_dir() -> Path:
    """The stacks config folder (logins, settings, keyring files), created
    owner-only (0700) if missing: it holds auth files with account tokens.

    Only a folder stacks owns is tightened: one it just created, the
    platform config folder, or ``~/.stacks`` when the move out of it failed
    (older versions created it with the umask's mode). An existing
    ``STACKS_HOME`` is the user's choice and is left as it is, and one owned
    by another user is refused outright."""
    root = _private_dir(_roots()[0], tighten=not os.environ.get("STACKS_HOME"))
    _remove_legacy_key_files(root)
    return root


#: Home folders already swept for legacy key files in this process.
_swept: set[Path] = set()


def _remove_legacy_key_files(root: Path) -> None:
    """Delete the account activation-bytes files older versions cached in the
    home folder (``activation_bytes``, ``activation_bytes-<profile>``). They
    are account key material and nothing reads them any more. Best-effort,
    once per folder per run; only regular files with exactly those names."""
    if root in _swept:
        return
    _swept.add(root)
    try:
        entries = list(root.iterdir())
    except OSError:
        return
    for p in entries:
        if not (p.name == "activation_bytes" or p.name.startswith("activation_bytes-")):
            continue
        try:
            if stat.S_ISREG(p.lstat().st_mode):
                p.unlink()
        except OSError:
            pass


def auth_file(profile: str = "default") -> Path:
    return home_dir() / f"auth-{profile}.json"


def cache_dir() -> Path:
    """The cache folder (library cache, PDFs): owner-only like the config
    folder, since the library cache is account data."""
    home_dir()  # STACKS_HOME's checks; the cache is inside it there
    # Like home_dir: an existing cache inside STACKS_HOME is the user's to set
    return _private_dir(_roots()[1], tighten=not os.environ.get("STACKS_HOME"))


#: The profile whose per-account files (the library cache)
#: are in use. Set once per run by the CLI from --profile.
_active_profile = "default"


def set_profile(profile: str) -> None:
    """Select the account. The name becomes part of file paths, so it must
    be a plain name: no path separators or ``..``."""
    global _active_profile  # noqa: PLW0603 - the --profile choice is process-wide by design
    profile = profile or "default"
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", profile) or ".." in profile:
        msg = f"invalid profile name {profile!r}: use letters, digits, '.', '_' or '-'"
        # Before profile names were checked, any name was accepted. Point an
        # existing account's file at its new name instead of leaving it stranded.
        if "/" not in profile and "\\" not in profile:
            old = home_dir() / f"auth-{profile}.json"
            try:
                if old.is_file():
                    msg += f"; to keep using that account, rename {old} to auth-<new name>.json and pass --profile <new name>"
            except (OSError, ValueError):
                pass  # e.g. a name too long for the filesystem: the hint is best-effort
        raise ValueError(msg)
    _active_profile = profile


def account_cache_dir() -> Path:
    """Per-account cache. The default profile keeps the original top-level
    location so existing caches stay valid; other profiles get their own
    folder, so two Audible accounts never overwrite each other's library."""
    if _active_profile == "default":
        return cache_dir()
    d = cache_dir() / f"profile-{_active_profile}"
    d.mkdir(parents=True, exist_ok=True)
    return d


def library_cache_file() -> Path:
    return account_cache_dir() / "library.json"


def pdf_cache_dir() -> Path:
    d = cache_dir() / "pdfs"
    d.mkdir(parents=True, exist_ok=True)
    return d


def settings_file() -> Path:
    return home_dir() / "settings.json"


class Quality(StrEnum):
    """Audio quality to request. ``api.get_license`` maps ``high`` to
    Audible's "High" and anything else to "Normal"."""

    high = "high"
    normal = "normal"


#: Most concurrent downloads. Each holds a connection to Audible's CDN, a
#: partial book on disk and, at the end, an ffmpeg run, so a typo such as
#: ``--workers 400`` must not start hundreds of them.
MAX_WORKERS = 16


@dataclass
class Settings:
    """User preferences, read from settings.json (stacks never writes it).
    Every field has a sane default, so a fresh install works with zero
    configuration.

    ``load`` never prints: problems with settings.json go into ``warnings``
    (not saved), and the caller shows them."""

    # A factory, so the home folder is read when Settings is made, not
    # frozen at import (tests and $HOME changes would point at the wrong one).
    download_dir: str = field(default_factory=lambda: str(Path.home() / "Audiobooks"))
    quality: str = Quality.high.value  # a Quality value
    workers: int = 4  # concurrent downloads, 1 to MAX_WORKERS
    auto_enrich: bool = True  # stamp metadata right after download
    auto_organize: bool = False  # move into Author/Book folders right after
    fetch_pdfs: bool = True
    warnings: list = field(default_factory=list, repr=False, compare=False)

    @classmethod
    def _persisted(cls) -> list:
        return [f for f in fields(cls) if f.name != "warnings"]

    @classmethod
    def load(cls) -> Settings:
        p = settings_file()
        if not p.exists():
            return cls()
        try:
            data = json.loads(p.read_text())
        except (json.JSONDecodeError, OSError, UnicodeDecodeError) as e:
            return cls(warnings=[f"settings.json: couldn't read it ({type(e).__name__}); using the defaults"])
        if not isinstance(data, dict):
            return cls(
                warnings=[
                    f"settings.json: expected an object of settings, found {type(data).__name__}; using the defaults"
                ]
            )

        settings, problems = cls(), []
        for f in cls._persisted():
            if f.name not in data:
                continue
            value, default = data[f.name], getattr(settings, f.name)
            # exact type: bool is an int subclass, and true/1 mean different things here
            if type(value) is not type(default):
                problems.append(
                    f"settings.json: {f.name} should be {type(default).__name__}, "
                    f"not {repr(value)[:60]}; using {default!r}"
                )
                continue
            setattr(settings, f.name, value)

        if settings.workers < 1:
            problems.append(f"settings.json: workers must be 1 or more, not {settings.workers!r}; using {cls.workers}")
            settings.workers = cls.workers
        elif settings.workers > MAX_WORKERS:
            problems.append(
                f"settings.json: workers must be at most {MAX_WORKERS}, not {settings.workers!r}; using {MAX_WORKERS}"
            )
            settings.workers = MAX_WORKERS
        valid = [q.value for q in Quality]
        if settings.quality not in valid:
            problems.append(
                f"settings.json: unknown quality {settings.quality!r} (expected {' or '.join(valid)}); "
                f"using {cls.quality}"
            )
            settings.quality = cls.quality
        settings.warnings = problems
        return settings
