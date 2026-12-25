"""Paths and persistent settings for stacks.

Config files (logins, settings, keyring markers) live in the platform's
config folder and the library cache in its cache folder, as ``platformdirs``
names them: ``~/.config/stacks`` and ``~/.cache/stacks`` on Linux,
``~/Library/Application Support/stacks`` and ``~/Library/Caches/stacks`` on
macOS. ``STACKS_HOME`` puts everything under one folder instead, as before.
Versions before that used ``~/.stacks``; the first run moves its files
across (``migrate``). Nothing here talks to the network.
"""

from __future__ import annotations

import contextlib
import filecmp
import json
import os
import re
import shutil
import stat
import tempfile
from dataclasses import dataclass, field, fields
from enum import StrEnum
from pathlib import Path

import platformdirs

APP_NAME = "stacks"
#: Left in ``~/.stacks`` after its files have moved.
MOVED_NOTE = "MOVED.txt"
#: In the new config folder while a move out of ``~/.stacks`` is under way.
#: Found on a later run, it means the move was cut short: that run finishes it.
MOVE_JOURNAL = ".stacks-moving"


class HomeDirError(RuntimeError):
    """The stacks config or cache folder can't be used safely."""


def legacy_home() -> Path:
    """``~/.stacks``, where versions before the platformdirs layout kept everything."""
    return Path.home() / ".stacks"


@dataclass
class Migration:
    """What ``migrate`` did with ``~/.stacks``. ``error`` set means nothing
    moved and ``~/.stacks`` stays in use for this run."""

    legacy: Path
    config: Path
    cache: Path
    moved: list[tuple[Path, Path]] = field(default_factory=list)
    kept: list[tuple[Path, str]] = field(default_factory=list)  # left in ~/.stacks, and why
    error: str | None = None


#: (config, cache) folders by (legacy, new config, new cache): the migration
#: runs once per process, and a test's other paths get their own entry.
_resolved: dict[tuple[Path, Path, Path], tuple[Path, Path]] = {}
#: A migration report not yet handed to ``migrate``'s caller.
_pending: list[Migration] = []


def _roots() -> tuple[Path, Path]:
    """The (config, cache) folders for this run, moving ``~/.stacks`` across
    the first time."""
    override = os.environ.get("STACKS_HOME")
    if override:
        root = Path(override).expanduser()
        return root, root / "cache"
    legacy = legacy_home()
    cfg = platformdirs.user_config_path(APP_NAME, appauthor=False)
    cache = platformdirs.user_cache_path(APP_NAME, appauthor=False)
    key = (legacy, cfg, cache)
    if key not in _resolved:
        report = _migrate(legacy, cfg, cache)
        if report is not None:
            _pending.append(report)
        _resolved[key] = (legacy, legacy / "cache") if report is not None and report.error else (cfg, cache)
    return _resolved[key]


def migrate() -> Migration | None:
    """Run the move from ``~/.stacks`` if it hasn't run yet, and return its
    report once (None when nothing moved or this run already reported)."""
    _roots()
    return _pending.pop() if _pending else None


def _has_config(folder: Path) -> bool:
    """True when ``folder`` holds a login or settings."""
    try:
        return any(
            p.name == "settings.json" or (p.name.startswith("auth-") and p.suffix == ".json") for p in folder.iterdir()
        )
    except OSError:
        return False


def fell_back() -> bool:
    """True when the move out of ``~/.stacks`` failed and this run uses it."""
    return not os.environ.get("STACKS_HOME") and _roots()[0] == legacy_home()


def legacy_auth_files() -> list[Path]:
    """Logins still in ``~/.stacks`` while stacks uses another folder. None
    with ``STACKS_HOME`` set: then ``~/.stacks`` is simply not in use."""
    if os.environ.get("STACKS_HOME"):
        return []
    legacy = legacy_home()
    if _roots()[0] == legacy:
        return []
    try:
        return sorted(legacy.glob("auth-*.json"))
    except OSError:
        return []


def _is_config_marker(dest: Path, cfg: Path) -> bool:
    """True for the files ``_has_config`` looks for: placed last, so a move
    cut short before them is tried again on the next run."""
    return dest.parent == cfg and (
        dest.name == "settings.json" or (dest.name.startswith("auth-") and dest.suffix == ".json")
    )


def _already_placed(src: Path, dest: Path, resuming: bool) -> bool:
    """True when ``dest`` is ``src``'s copy from an earlier, interrupted move:
    the same file (a hard link), or, while resuming, a regular file with the
    same bytes (a copy across filesystems)."""
    try:
        if os.path.samefile(src, dest):
            return True
        return resuming and stat.S_ISREG(dest.lstat().st_mode) and filecmp.cmp(src, dest, shallow=False)
    except OSError:
        return False


def _migrate(legacy: Path, cfg: Path, cache: Path) -> Migration | None:
    """Move ``~/.stacks`` into the config and cache folders, when it holds
    files and the config folder has no login or settings yet, or holds the
    journal of a move that was cut short.

    Never overwrites and never loses a file: every file is first linked (or,
    across filesystems, copied with its mode, fsynced and linked) into place,
    which fails rather than replace a file already there. Only when all of
    them are in place are the originals removed. A failure before that, or
    an interrupt (Ctrl-C), removes the new copies again; a failure reports
    ``error``, and ``~/.stacks`` stays in use for this run. A file already at
    its destination is left in ``~/.stacks`` and listed in ``kept``.

    A kill that skips the cleanup can't strand the move: ``MOVE_JOURNAL`` is
    written into the config folder before the first file is placed and
    removed after the last original is gone, and the logins and settings
    that ``_has_config`` looks for are placed last. The next run sees the
    journal (or no login yet) and finishes, counting a file already at its
    destination from the earlier run as placed.

    A ``~/.stacks`` that is a link is never moved: emptying it would empty
    the folder it points to (a synced or shared folder, say). It stays in
    use, with ``error`` saying why."""
    try:
        st = legacy.lstat()
    except OSError:
        return None
    journal = cfg / MOVE_JOURNAL
    resuming = journal.is_file()
    if stat.S_ISLNK(st.st_mode):
        return Migration(
            legacy,
            cfg,
            cache,
            error=f"{legacy} is a link, so stacks won't move files out of it. Set STACKS_HOME to "
            f"{os.path.realpath(legacy)} to keep using it without this warning",
        )
    if not stat.S_ISDIR(st.st_mode) or (hasattr(os, "getuid") and st.st_uid != os.getuid()):
        return None  # not ours to empty; home_dir would have refused it too
    if _has_config(cfg) and not resuming:
        return None
    _remove_legacy_key_files(legacy)
    report = Migration(legacy, cfg, cache)
    files: list[tuple[Path, Path]] = []
    done: list[tuple[Path, Path]] = []  # placed by an earlier, interrupted run
    try:
        for dirpath, dirs, names in os.walk(legacy, onerror=_reraise):  # an unreadable folder fails the move
            report.kept += [(Path(dirpath) / d, "a link to a folder") for d in dirs if Path(dirpath, d).is_symlink()]
            for name in sorted(names):
                src = Path(dirpath) / name
                rel = src.relative_to(legacy).parts
                if rel == (MOVED_NOTE,):
                    continue
                dest = cache.joinpath(*rel[1:]) if rel[0] == "cache" and len(rel) > 1 else cfg.joinpath(*rel)
                if not stat.S_ISREG(src.lstat().st_mode):
                    report.kept.append((src, "not a regular file"))
                elif _already_placed(src, dest, resuming):
                    done.append((src, dest))
                elif os.path.lexists(dest):
                    report.kept.append((src, f"{dest} already exists"))
                else:
                    files.append((src, dest))
    except OSError as e:
        report.error = f"{type(e).__name__}: {e}"
        return report
    if not files and not done:
        with contextlib.suppress(OSError):
            journal.unlink()
        return report if report.kept else None
    files.sort(key=lambda f: _is_config_marker(f[1], cfg))  # stable: logins and settings last

    placed: list[Path] = []
    try:
        _private_dir(cfg, tighten=True)
        _private_dir(cache, tighten=True)
        if not resuming:
            _write_journal(journal, legacy)
        for src, dest in files:
            dest.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            _place(src, dest)
            placed.append(dest)
        for d in {dest.parent for _, dest in files + done}:
            _fsync_dir(d)
    except BaseException as e:
        for dest in placed:
            with contextlib.suppress(OSError):
                dest.unlink()
        if not resuming:
            with contextlib.suppress(OSError):
                journal.unlink()
        if not isinstance(e, (OSError, HomeDirError)):
            raise
        report.error = f"{type(e).__name__}: {e}"
        return report

    for src, dest in done + files:
        try:
            src.unlink()
        except OSError as e:
            report.kept.append((src, f"moved to {dest}, but the original couldn't be removed ({e.strerror})"))
            continue
        report.moved.append((src, dest))
    for dirpath, _dirs, _names in sorted(os.walk(legacy), key=lambda w: -len(w[0])):
        if Path(dirpath) != legacy:
            with contextlib.suppress(OSError):
                os.rmdir(dirpath)
    with contextlib.suppress(OSError):
        (legacy / MOVED_NOTE).write_text(
            f"stacks moved its files out of this folder.\n\n"
            f"Login, settings and keyring files: {cfg}\n"
            f"Library cache and PDFs: {cache}\n\n"
            "An older stacks still looks here, so it won't find your login. Upgrade it,\n"
            f"or run it with STACKS_HOME={cfg}\n"
            f"(that older stacks then keeps its library cache and PDFs in {cfg / 'cache'},\n"
            "separate from the new cache).\n",
            encoding="utf-8",
        )
    with contextlib.suppress(OSError):
        journal.unlink()
    return report


def _write_journal(journal: Path, legacy: Path) -> None:
    """Record, durably, that a move out of ``legacy`` has begun."""
    fd = os.open(journal, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(f"stacks is moving its files here from {legacy}; the next run finishes the move.\n")
        f.flush()
        os.fsync(f.fileno())
    _fsync_dir(journal.parent)


def _reraise(e: OSError) -> None:
    raise e


def _place(src: Path, dest: Path) -> None:
    """Put a copy of ``src`` at ``dest`` without overwriting anything there:
    a hard link on the same filesystem, else a copy (mode and times kept)
    to a fresh temp file beside it, fsynced, then linked into place. Raises
    OSError, FileExistsError included."""
    try:
        os.link(src, dest)
        return
    except FileExistsError:
        raise
    except OSError:
        pass  # another filesystem, or one without hard links
    fd, tmp = tempfile.mkstemp(dir=dest.parent, prefix=f".{dest.name}.", suffix=".stacks-move")  # O_EXCL
    os.close(fd)
    try:
        shutil.copy2(src, tmp)
        with open(tmp, "rb") as f:
            os.fsync(f.fileno())
        os.link(tmp, dest)
    finally:
        with contextlib.suppress(OSError):
            os.unlink(tmp)


def _fsync_dir(d: Path) -> None:
    try:
        fd = os.open(d, os.O_RDONLY)
    except OSError:
        return  # Windows can't open a folder
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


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
    return _private_dir(_roots()[1], tighten=True)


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
