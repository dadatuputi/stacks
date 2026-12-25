"""Paths and persistent settings for stacks.

Everything lives under ``~/.stacks`` by default (override with the
``STACKS_HOME`` environment variable). Nothing here talks to the network —
it just knows where things go.
"""

from __future__ import annotations

import json
import os
import re
import stat
from dataclasses import dataclass, field, fields
from enum import StrEnum
from pathlib import Path


class HomeDirError(RuntimeError):
    """The stacks home folder can't be used safely."""


def home_dir() -> Path:
    """The stacks home folder, created owner-only (0700) if missing: it holds
    auth files with account tokens.

    Only a folder stacks owns is tightened: one it just created, or the
    default ``~/.stacks`` (older versions created it with the umask's mode).
    An existing ``STACKS_HOME`` is the user's choice and is left as it is,
    and one owned by another user is refused outright, since its owner could
    read or replace the auth files in it."""
    override = os.environ.get("STACKS_HOME")
    root = Path(override).expanduser() if override else Path.home() / ".stacks"
    try:
        root.mkdir(mode=0o700, parents=True)
        created = True
    except FileExistsError:
        created = False
    try:
        st = root.stat()
    except OSError as e:
        raise HomeDirError(f"can't use {root} as the stacks home folder: {e.strerror}") from None
    if not stat.S_ISDIR(st.st_mode):
        raise HomeDirError(f"{root} isn't a folder — set STACKS_HOME to a folder you own")
    if hasattr(os, "getuid") and st.st_uid != os.getuid():
        raise HomeDirError(
            f"{root} belongs to another user (uid {st.st_uid}), who could read or replace your Audible "
            "login there — set STACKS_HOME to a folder you own"
        )
    if (created or not override) and st.st_mode & 0o077:
        try:
            root.chmod(0o700)
        except OSError:
            pass
    if not created:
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
    d = home_dir() / "cache"
    d.mkdir(parents=True, exist_ok=True)
    return d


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
