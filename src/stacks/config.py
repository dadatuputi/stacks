"""Paths and persistent settings for stacks.

Everything lives under ``~/.stacks`` by default (override with the
``STACKS_HOME`` environment variable). Nothing here talks to the network —
it just knows where things go.
"""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, field, fields
from enum import Enum
from pathlib import Path


def home_dir() -> Path:
    override = os.environ.get("STACKS_HOME")
    root = Path(override).expanduser() if override else Path.home() / ".stacks"
    # owner-only: it holds auth files with account tokens
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        if root.stat().st_mode & 0o077:
            root.chmod(0o700)
    except OSError:
        pass
    return root


def auth_file(profile: str = "default") -> Path:
    return home_dir() / f"auth-{profile}.json"


def cache_dir() -> Path:
    d = home_dir() / "cache"
    d.mkdir(parents=True, exist_ok=True)
    return d


#: The profile whose per-account files (library, chapters, activation bytes)
#: are in use. Set once per run by the CLI from --profile.
_active_profile = "default"


def set_profile(profile: str) -> None:
    """Select the account. The name becomes part of file paths, so it must
    be a plain name: no path separators or ``..``."""
    global _active_profile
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


def chapters_cache_file() -> Path:
    return account_cache_dir() / "chapters.json"


def pdf_cache_dir() -> Path:
    d = cache_dir() / "pdfs"
    d.mkdir(parents=True, exist_ok=True)
    return d


def activation_bytes_file() -> Path:
    # activation bytes belong to an account, like the library
    if _active_profile == "default":
        return home_dir() / "activation_bytes"
    return home_dir() / f"activation_bytes-{_active_profile}"


def log_file() -> Path:
    return home_dir() / "stacks.log"


def settings_file() -> Path:
    return home_dir() / "settings.json"


class Quality(str, Enum):
    """Audio quality to request. ``api.get_license`` maps ``high`` to
    Audible's "High" and anything else to "Normal"."""

    high = "high"
    normal = "normal"


@dataclass
class Settings:
    """User preferences, persisted as JSON. Every field has a sane default,
    so a fresh install works with zero configuration.

    ``load`` never prints: problems with settings.json go into ``warnings``
    (not saved), and the caller shows them."""

    download_dir: str = str(Path.home() / "Audiobooks")
    quality: str = Quality.high.value  # a Quality value
    workers: int = 4               # concurrent downloads
    auto_enrich: bool = True       # stamp metadata right after download
    auto_organize: bool = False    # move into Author/Book folders right after
    fetch_pdfs: bool = True
    cover_size: int = 2400
    locale: str = "us"             # audible marketplace: us, uk, de, fr, ca, au, in, it, es, jp, br
    warnings: list = field(default_factory=list, repr=False, compare=False)

    @classmethod
    def _persisted(cls) -> list:
        return [f for f in fields(cls) if f.name != "warnings"]

    @classmethod
    def load(cls) -> "Settings":
        p = settings_file()
        if not p.exists():
            return cls()
        try:
            data = json.loads(p.read_text())
        except (json.JSONDecodeError, OSError, UnicodeDecodeError) as e:
            return cls(warnings=[f"settings.json: couldn't read it ({type(e).__name__}); using the defaults"])
        if not isinstance(data, dict):
            return cls(warnings=[f"settings.json: expected an object of settings, found {type(data).__name__}; using the defaults"])

        settings, problems = cls(), []
        for f in cls._persisted():
            if f.name not in data:
                continue
            value, default = data[f.name], getattr(settings, f.name)
            # exact type: bool is an int subclass, and true/1 mean different things here
            if type(value) is not type(default):
                problems.append(f"settings.json: {f.name} should be {type(default).__name__}, "
                                f"not {repr(value)[:60]}; using {default!r}")
                continue
            setattr(settings, f.name, value)

        if settings.workers < 1:
            problems.append(f"settings.json: workers must be 1 or more, not {settings.workers!r}; using {cls.workers}")
            settings.workers = cls.workers
        valid = [q.value for q in Quality]
        if settings.quality not in valid:
            problems.append(f"settings.json: unknown quality {settings.quality!r} (expected {' or '.join(valid)}); "
                            f"using {cls.quality}")
            settings.quality = cls.quality
        settings.warnings = problems
        return settings

    def save(self) -> None:
        settings_file().write_text(json.dumps({f.name: getattr(self, f.name) for f in self._persisted()}, indent=2))
