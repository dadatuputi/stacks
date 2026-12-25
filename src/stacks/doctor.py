"""Preflight diagnostics: is this machine actually able to download + decrypt?

`stacks download` fails late and cryptically when a prerequisite is missing —
an ffmpeg build without Audible AAXC support, an auth file missing the device
identity the voucher key is derived from, an unwritable download dir. This
module checks each of those *before* a batch runs and reports every one, so
you fix them all in a single pass instead of one traceback at a time.

Every check returns a `Check` (name, status, detail, hint). The check
functions take their inputs as parameters (ffmpeg output, auth loader, paths,
clock) so they're unit-testable without a real ffmpeg, auth file, or network.
Only `run_checks` reaches out to the real environment.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import tempfile
import time
from collections.abc import Callable
from contextlib import AbstractContextManager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from . import config
from .utils import redact_customer_id

# Ordered worst-to-best; `worst_status` relies on this ranking.
STATUS_RANK = {"ok": 0, "skip": 1, "warn": 2, "fail": 3}

# The identity fields crypto.decrypt_voucher derives the AAXC key/iv from.
# Missing any of them means AAXC decryption can't work even with a valid login.
VOUCHER_IDENTITY_FIELDS = ("device_type", "device_serial_number", "user_id")

# Below this much free space on the download volume, warn — a single audiobook
# is tens to hundreds of MB and a batch is easily several GB.
LOW_DISK_BYTES = 1 * 1024**3


@dataclass
class Check:
    name: str
    status: str  # "ok" | "warn" | "fail" | "skip"
    detail: str
    hint: str = ""


# --------------------------------------------------------------- pure helpers


def parse_ffmpeg_version(version_output: str) -> str | None:
    """Pull the version token out of `ffmpeg -version`'s first line.

    'ffmpeg version 6.1.1 Copyright ...' -> '6.1.1'
    'ffmpeg version n7.0-...' -> 'n7.0-...'  (distro/git builds vary; we just
    echo whatever token follows 'version' rather than trying to parse it)."""
    for line in (version_output or "").splitlines():
        parts = line.split()
        if len(parts) >= 3 and parts[0] == "ffmpeg" and parts[1] == "version":
            return parts[2]
    return None


def ffmpeg_has_aaxc(mov_demuxer_help: str) -> bool:
    """True if this ffmpeg build exposes the Audible AAXC decrypt option.

    Audible support lives on the mov/mp4 demuxer as the `-audible_key` /
    `-audible_iv` / `-activation_bytes` options (NOT the separate 'aax'
    demuxer, which is CRI's unrelated game-audio format). Checking for the
    option string in `ffmpeg -h demuxer=mov` is the reliable probe."""
    return "audible_key" in (mov_demuxer_help or "")


def worst_status(checks: list[Check]) -> str:
    """The most severe status across all checks — drives the exit code."""
    if not checks:
        return "ok"
    return max((c.status for c in checks), key=lambda s: STATUS_RANK.get(s, 0))


def _staleness(mtime: float, now: float) -> str:
    days = max(0.0, (now - mtime) / 86400)
    if days < 1:
        return "today"
    if days < 2:
        return "yesterday"
    return f"{int(days)} days ago"


# ------------------------------------------------------------------- runners


#: ``ffmpeg -h``/``-version`` answer at once; longer is a hung binary.
CAPTURE_TIMEOUT_S = 120


def _capture(cmd: list[str]) -> str:
    """Run a command, returning combined stdout (empty string on any failure).
    ffmpeg prints `-h`/`-version` to stdout; we don't care about the rc."""
    try:
        proc = subprocess.run(cmd, check=False, capture_output=True, text=True, timeout=CAPTURE_TIMEOUT_S)
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return ""
    return proc.stdout or ""


# ------------------------------------------------------------------- checks


def check_ffmpeg(
    which: Callable[[str], str | None] = shutil.which,
    capture: Callable[[list[str]], str] = _capture,
) -> Check:
    path = which("ffmpeg")
    if not path:
        return Check(
            "ffmpeg",
            "fail",
            "not found on PATH",
            hint="install it — macOS: `brew install ffmpeg`, Debian/Ubuntu: `apt install ffmpeg`",
        )
    version = parse_ffmpeg_version(capture(["ffmpeg", "-version"])) or "unknown version"
    if not ffmpeg_has_aaxc(capture(["ffmpeg", "-hide_banner", "-h", "demuxer=mov"])):
        # Audible serves AAXC for every modern download, so this ffmpeg can't
        # decrypt any of them: a failure, not a warning.
        return Check(
            "ffmpeg",
            "fail",
            f"{version} at {path} — no Audible AAXC decrypt support",
            hint="this build lacks the `-audible_key` demuxer option, so downloads can't be decrypted; "
            "a standard ffmpeg from the last several years has it",
        )
    return Check("ffmpeg", "ok", f"{version} at {path}, AAXC decrypt supported")


def check_ffprobe(which: Callable[[str], str | None] = shutil.which) -> Check:
    path = which("ffprobe")
    if not path:
        return Check(
            "ffprobe",
            "fail",
            "not found on PATH",
            hint="ships with ffmpeg — every download is checked with it after decrypting, so downloads fail "
            "without it; `stacks audit` needs it too",
        )
    return Check("ffprobe", "ok", f"found at {path}")


def _detect_encryption(path: Path):
    """audible's own probe: False (plain auth JSON), "json" (JSON-wrapped
    encrypted), "bytes" (anything that isn't JSON — an encrypted file, but
    equally a garbage one: the probe can't tell them apart), or None (JSON
    that is neither an auth file nor an encrypted one). The probe is in the
    public ``audible.aescipher`` module, beside the voucher decrypt that
    ``crypto.py`` wraps, and audible is capped below 0.14 in pyproject.toml.
    "unknown" covers a future release that moves it anyway: the file may well
    be encrypted, so it is not called damaged on that account."""
    try:
        from audible.aescipher import detect_file_encryption
    except ImportError:
        return "unknown"
    return detect_file_encryption(path)


# audible registers as this iPhone device type. Before 0.13.1 its serial was
# 32 hex digits; 0.13.1 moved new registrations to a 40-character serial and a
# newer app profile, after Audible started denying licenses to the old one
# (mkb79/Audible issue 909, Oct 2026).
IPHONE_DEVICE_TYPE = "A2CZJZGLK2JJVM"
OLD_SERIAL = re.compile(r"[0-9A-Fa-f]{32}")


def check_auth(
    profile: str, loader: Callable[[Path], object], path: Path, detect: Callable[[Path], object] = _detect_encryption
) -> Check:
    """Verify a usable auth file exists for `profile`, offline.

    `loader` loads an Authenticator from a path WITHOUT prompting for a
    password (so doctor never blocks on stdin). When it fails, `detect`
    (audible's ``detect_file_encryption``) tells a file that may be encrypted
    — reported as un-inspectable — from a damaged one, which is a failure.
    A non-JSON file counts as possibly encrypted: binary garbage looks the
    same to the probe as real ciphertext."""
    if not path.exists():
        return Check(
            f"auth ({profile})",
            "fail",
            "no saved login",
            hint="run `stacks auth login`, or `stacks auth import <auth.txt>` to adopt an existing file",
        )
    try:
        auth = loader(path)
    except Exception:  # noqa: BLE001 — any load failure means we can't inspect it here
        try:
            encryption = detect(path)
        except Exception:  # noqa: BLE001 — unreadable, or JSON of the wrong shape
            encryption = None
        if encryption in ("json", "bytes", "unknown"):
            return Check(
                f"auth ({profile})",
                "warn",
                "present but encrypted (or not JSON) — can't verify device identity without its password",
                hint="run `stacks auth status` (it will prompt) to confirm it's healthy",
            )
        return Check(
            f"auth ({profile})",
            "fail",
            "present but damaged — not a readable Audible auth file",
            hint="re-run `stacks auth login`, or `stacks auth import <auth.txt>` from a good copy",
        )

    device_info = getattr(auth, "device_info", None) or {}
    customer_info = getattr(auth, "customer_info", None) or {}
    have = {
        "device_type": device_info.get("device_type"),
        "device_serial_number": device_info.get("device_serial_number"),
        "user_id": customer_info.get("user_id"),
    }
    missing = [f for f in VOUCHER_IDENTITY_FIELDS if not have[f]]
    if missing:
        return Check(
            f"auth ({profile})",
            "warn",
            "signed in, but missing device identity: " + ", ".join(missing),
            hint="AAXC decryption derives its key from these — re-run `stacks auth login` to refresh the file",
        )

    # No name or user id: doctor runs in CI (live-audible) whose logs are
    # public. `stacks auth status` shows which account it is.
    locale = getattr(getattr(auth, "locale", None), "country_code", "?")
    serial = have["device_serial_number"]
    if have["device_type"] == IPHONE_DEVICE_TYPE and isinstance(serial, str) and OLD_SERIAL.fullmatch(serial):
        return Check(
            f"auth ({profile})",
            "warn",
            f"signed in ({locale}), but on an old-style device registration",
            hint=(
                "Audible has denied licenses (CustomerThrottled, 'not part of any plans') to iPhone "
                "registrations made before audible 0.13.1; if downloads are refused, run "
                "`stacks auth logout` (it deregisters this device), then `stacks auth login` "
                "with audible 0.13.1 or newer"
            ),
        )
    return Check(f"auth ({profile})", "ok", f"signed in ({locale})")


def check_keyring(
    profile: str,
    enabled: bool,
    get: Callable[[], str | None],
    opens: Callable[[str], bool],
    backend: str,
) -> Check:
    """Whether ``profile`` keeps its auth-file password in the system
    keyring, and whether that password still opens the file. ``get`` reads
    it (None when absent or the keyring can't be reached); it is only called
    when the profile turned the keyring on."""
    name = f"keyring ({profile})"
    if not enabled:
        return Check(name, "skip", "not used — an encrypted auth file asks for its password each run")
    password = get()
    if password is None:
        return Check(
            name,
            "warn",
            f"turned on, but no password could be read from it ({backend})",
            hint="stacks will ask for the password instead; `stacks auth keyring on` stores it again",
        )
    if not opens(password):
        return Check(
            name,
            "warn",
            f"the password stored in {backend} doesn't open the auth file",
            hint="stacks will ask for the password instead; `stacks auth keyring on` replaces it",
        )
    return Check(name, "ok", f"auth-file password stored in {backend}")


def check_library_cache(
    path: Path, now: float | None = None, loader: Callable[[Path], list | None] | None = None
) -> Check:
    """``loader`` reads the cache the way every command does
    (``api.load_cached_library``): None means unusable."""
    if not path.exists():
        return Check(
            "library cache",
            "warn",
            "not synced yet",
            hint="run `stacks library sync` (download will also fetch it on first use)",
        )
    now = time.time() if now is None else now
    if loader is None:
        from .api import load_cached_library

        loader = load_cached_library
    items = loader(path)
    if items is None:
        return Check(
            "library cache",
            "warn",
            "present but unreadable or damaged",
            hint="re-run `stacks library sync` to rebuild it",
        )
    when = _staleness(path.stat().st_mtime, now)
    return Check("library cache", "ok", f"{len(items)} titles, synced {when}")


def check_download_dir(download_dir: str, disk_usage: Callable[[str], Any] = shutil.disk_usage) -> Check:
    """Confirm the configured download directory is writable and has room.

    Walks up to the nearest existing ancestor to measure free space, since the
    leaf dir may not exist yet (download creates it)."""
    from .utils import human_size

    target = Path(download_dir).expanduser()
    existing = target
    while not existing.exists() and existing != existing.parent:
        existing = existing.parent

    # The folder itself if it exists, else the ancestor download will create
    # it under: an unmounted /Volumes/Drive/Audiobooks walks up to /Volumes,
    # which exists but can't be written.
    try:
        # an anonymous temp file: nothing left behind, nothing to collide with
        with tempfile.TemporaryFile(dir=existing):
            pass
    except OSError:
        where = f"{target} is not writable" if existing == target else f"{target} can't be created under {existing}"
        return Check(
            "download dir",
            "fail",
            where,
            hint="is the drive mounted? pick another with `--out` or set `download_dir` in settings.json",
        )

    try:
        free = disk_usage(str(existing)).free
    except OSError:
        return Check("download dir", "warn", f"{target} — couldn't measure free space")

    status, note = ("ok", "") if free >= LOW_DISK_BYTES else ("warn", " — low, a batch may not fit")
    return Check("download dir", status, f"{target}, {human_size(free)} free{note}")


def check_online(session_factory: Callable[[], AbstractContextManager[tuple[Any, Any]]]) -> Check:
    """Live API probe: a single-item library call to confirm the token works.

    `session_factory()` is a context manager yielding (auth, client). Only run
    when the user opts in with `--online`, since it hits the network."""
    try:
        with session_factory() as (_, client):
            client.get("1.0/library", num_results=1, response_groups="product_desc")
    except Exception as e:  # noqa: BLE001
        return Check(
            "audible api",
            "fail",
            f"live request failed: {redact_customer_id(e)[:80]}",
            hint="your token may be expired — re-run `stacks auth login`",
        )
    return Check("audible api", "ok", "library request succeeded — auth token is live")


def check_folders(
    config_dir: Path, cache_dir: Path, legacy: Path, legacy_auth: list[Path], fallback: str | None = None
) -> Check:
    """Where stacks keeps its files, why it still uses ``~/.stacks``
    (``fallback``), logins in ``~/.stacks`` it doesn't read, and a cache the
    move left in ``<config>/cache``."""
    detail = f"config {config_dir}; cache {cache_dir}"
    if fallback:
        return Check(
            "folders",
            "warn",
            detail,
            hint=f"stacks didn't move {legacy} to the standard folders ({fallback}); "
            "it keeps using it until the move succeeds",
        )
    notes: list[str] = []  # each problem, all reported together
    hints: list[str] = []
    if legacy_auth:
        names = ", ".join(p.name for p in legacy_auth)
        notes.append(f"{legacy} still holds {names}")
        hints.append(
            f"stacks doesn't read {legacy}; an older stacks may have written it there. "
            f"{config.older_stacks_note(legacy, config_dir, login_moved=False)}. To use that login here, import it "
            f"under another profile name (`stacks --profile <name> auth import <file>`), since moving it into "
            f"{config_dir} could replace the login there; otherwise delete it"
        )
    old_cache = config_dir / "cache"
    if os.path.lexists(old_cache) and not config.same_folder(old_cache, cache_dir):
        # Either the move's cache rename failed (the report said so once, and
        # organize looks for PDFs only in the new cache folder), or an older
        # stacks run with STACKS_HOME=<config> keeps its cache there. Doctor
        # can't tell which, so it names both.
        notes.append(
            f"{old_cache} is left from the move out of {legacy}, or used by an older stacks run with "
            f"STACKS_HOME={config_dir}; delete it only if neither"
        )
        hints.append(f"If it is left from the move: {config.leftover_cache_note(old_cache, cache_dir)}")
    if notes:
        return Check("folders", "warn", "; ".join([detail, *notes]), hint=". ".join(hints))
    return Check("folders", "ok", detail)


def check_settings(problems: list) -> Check:
    """Report settings.json values that ``Settings.load`` replaced with defaults."""
    if not problems:
        return Check("settings", "ok", "settings.json absent or valid")
    return Check(
        "settings", "warn", "; ".join(problems), hint="fix settings.json, or delete it to go back to the defaults"
    )


# --------------------------------------------------------------- orchestration


def run_checks(profile: str = "default", online: bool = False) -> list[Check]:
    """Run every offline check for `profile`; add the live API probe if asked."""
    import audible

    from . import auth as auth_mod
    from .config import Settings
    from .session import open_session

    enabled = auth_mod.keyring_enabled(profile)
    stored = auth_mod.keyring_get(profile) if enabled else None

    def _load_unlocked(path: Path):
        # Never prompts: without a keyring password this raises on an
        # encrypted file, which check_auth deliberately catches.
        return audible.Authenticator.from_file(path, password=stored)

    def _opens(password: str) -> bool:
        try:
            audible.Authenticator.from_file(config.auth_file(profile), password=password)
        except Exception:  # noqa: BLE001 — a wrong password raises assorted errors
            return False
        return True

    settings = Settings.load()
    checks = [
        check_ffmpeg(),
        check_ffprobe(),
        check_auth(profile, _load_unlocked, config.auth_file(profile)),
        check_keyring(profile, enabled, lambda: stored, _opens, auth_mod.keyring_backend_name() if enabled else ""),
        check_library_cache(config.library_cache_file()),
        check_download_dir(settings.download_dir),
        check_settings(settings.warnings),
        check_folders(
            config.home_dir(),
            config.cache_dir(),
            config.legacy_home(),
            config.legacy_auth_files(),
            fallback=config.fallback_reason(),
        ),
    ]
    if online:
        checks.append(check_online(lambda: open_session(profile)))
    return checks
