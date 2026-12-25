"""Interactive login against Audible and local auth-file management.

Wraps ``audible.Authenticator`` with rich/questionary-driven callbacks so a
first-time login feels like a normal CLI wizard instead of a wall of raw
prompts. The resulting auth file can optionally be encrypted at rest with a
password you supply.
"""

from __future__ import annotations

import contextlib
import getpass
import os
import re
import secrets
import sys
import tempfile
from pathlib import Path

import audible
import httpx
import keyring
import keyring.errors
import questionary
import typer
from audible.exceptions import FileEncryptionError
from rich.console import Console

from . import config
from .ui import THEME, panel, plain, warn
from .utils import redact_customer_id

console = Console()

LOCALES = ["us", "uk", "de", "fr", "ca", "au", "in", "it", "es", "jp", "br"]


class AuthError(RuntimeError):
    pass


def _prompt_code(message: str) -> str:
    """Ask for a required code, re-prompting on empty input.

    Audible hangs (and eventually times out) if handed an empty CAPTCHA/OTP/CVF
    string, so an empty line must never be submitted — we loop until there's
    real input. A cancel (Ctrl-C / Esc, which questionary returns as ``None``)
    aborts the whole login rather than sending ``""``."""
    while True:
        answer = questionary.text(message).ask()
        if answer is None:
            raise AuthError("login cancelled")
        answer = answer.strip()
        if answer:
            return answer
        warn("nothing entered — type the code, then press Enter")


def _captcha_callback(captcha_url: str) -> str:
    panel(
        "A CAPTCHA is required to continue.\n\n"
        f"Open this URL in a browser, then type what you see:\n[link]{plain(captcha_url)}[/link]",
        title="CAPTCHA",
        style=THEME["warn"],
    )
    return _prompt_code("CAPTCHA answer:")


def _otp_callback() -> str:
    return _prompt_code("Enter your one-time password (OTP/2FA code):")


def _cvf_callback() -> str:
    panel(
        "Audible sent a verification code to your email or phone.\n"
        "Enter it below once it arrives.\n\n"
        "[dim]Not arriving? Turn on an authenticator app under Amazon → Login &\n"
        "Security → Two-Step Verification, then sign in again — you'll be asked\n"
        "for an authenticator (OTP) code instead, which is more reliable.[/dim]",
        title="Verification code",
        style=THEME["warn"],
    )
    return _prompt_code("Verification code:")


def _approval_callback() -> None:
    panel(
        "Audible sent a login approval request to your registered device.\n"
        "Approve it there, then press Enter to continue.",
        title="Approval needed",
        style=THEME["warn"],
    )
    # unsafe_ask: plain ask() returns None for a key press and for Ctrl-C
    # alike, so a cancel would carry on with the login
    try:
        questionary.press_any_key_to_continue("Press Enter once you've approved it...").unsafe_ask()
    except KeyboardInterrupt:
        raise AuthError("login cancelled") from None


def choose_file_password(prompt: str = "Choose a password to protect the local auth file: ", attempts: int = 3) -> str:
    """Ask for a non-empty password, then for it again to confirm. Pressing
    Enter would otherwise save the tokens unencrypted although the user asked
    for encryption. An empty entry is refused before the confirmation is
    asked for: the prompt's value check rejects it and asks again."""
    empties = 0

    def non_empty(pw: str) -> str:
        nonlocal empties
        if pw:
            return pw
        empties += 1
        console.print(
            "[warn]An empty password can't protect the file — type one, or start over and decline encryption.[/warn]"
        )
        if empties >= attempts:
            raise AuthError("no password chosen; nothing saved")
        raise typer.BadParameter("empty password")  # the prompt asks again

    return typer.prompt(
        prompt,
        default="",
        hide_input=True,
        confirmation_prompt="Type it again to confirm: ",
        prompt_suffix="",
        show_default=False,
        value_proc=non_empty,
    )


def check_file_password(pw: str | None, wanted: bool) -> str | None:
    """Validate a password collected elsewhere (e.g. a questionary prompt,
    which returns None on Ctrl-C): cancel on None, refuse an empty one."""
    if not wanted:
        return None
    if pw is None:
        raise AuthError("cancelled")
    if not pw:
        raise AuthError("an empty password can't protect the auth file — nothing saved")
    return pw


#: PBKDF2 rounds for a password-protected auth file. audible defaults to
#: 1000; 65535 is the most its file header can record. Files written with
#: the old count still open: the count is read back from the file.
KDF_ITERATIONS = 65535


def _save(auth: audible.Authenticator, dest: Path, password: str | None) -> None:
    """Persist the auth file readable by the owner only: it holds the
    account's access/refresh tokens and the device private key.

    Written to a fresh 0600 temp file beside ``dest`` and renamed over it, so
    a symlink planted at ``dest`` is replaced rather than followed, and an
    interrupted write never leaves a truncated login behind."""
    fd, tmp_name = tempfile.mkstemp(dir=dest.parent, prefix=f".{dest.name}.", suffix=".tmp")  # 0600, O_EXCL
    os.close(fd)
    tmp = Path(tmp_name)
    try:
        if password:
            auth.to_file(tmp, password=password, encryption="json", kdf_iterations=KDF_ITERATIONS)
        else:
            auth.to_file(tmp, password=None, encryption=False)
        os.chmod(tmp, 0o600)
        with open(tmp, "rb") as f:
            os.fsync(f.fileno())
        os.replace(tmp, dest)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    try:
        auth.filename = dest  # to_file remembered the temp name
    except AttributeError:
        pass


def login(profile: str = "default", locale: str | None = None) -> audible.Authenticator:
    """Run the interactive login wizard and persist the resulting auth file.

    Refuses to replace an existing auth file: that would orphan its device
    registration with Amazon (see :func:`logout`)."""
    if config.auth_file(profile).exists():
        raise AuthError(
            f"profile '{profile}' already has a saved login — run `stacks auth logout` first "
            "(it deregisters the old device), or use another --profile"
        )
    console.print()
    panel(
        "stacks needs to sign in to your Audible account once. Credentials are "
        "sent directly to Audible over TLS via the official login flow (the same "
        "one audible-cli and the audible app use) and are never sent anywhere else.",
        title="🔑  Audible sign-in",
        style=THEME["accent"],
    )

    if locale is None:
        locale = questionary.select(
            "Which Audible marketplace is your account on?",
            choices=LOCALES,
            default="us",
        ).ask()
        if locale is None:
            raise AuthError("login cancelled")

    username = questionary.text("Audible email:").ask()
    if not username:
        raise AuthError("login cancelled")
    password = getpass.getpass("Audible password: ")
    if not password:
        raise AuthError("login cancelled")

    encrypt = questionary.confirm("Encrypt the saved credentials with a password you choose?", default=True).ask()
    if encrypt is None:
        raise AuthError("login cancelled")
    file_password = choose_file_password() if encrypt else None

    # The spinner is a Rich live display that owns the terminal; questionary
    # prompts drawn underneath it are invisible. Any callback that needs input
    # must pause the spinner first, or the user sees a blank line and submits
    # an empty answer. `_interactive` wraps each callback to do exactly that.
    status = console.status("Authenticating with Audible...", spinner="dots12")

    def _interactive(callback):
        def wrapped(*args, **kwargs):
            status.stop()
            try:
                return callback(*args, **kwargs)
            finally:
                status.start()

        return wrapped

    status.start()
    try:
        auth = audible.Authenticator.from_login(
            username,
            password,
            locale=locale,
            with_username=False,
            captcha_callback=_interactive(_captcha_callback),
            otp_callback=_interactive(_otp_callback),
            cvf_callback=_interactive(_cvf_callback),
            approval_callback=_interactive(_approval_callback),
        )
    except AuthError:
        raise
    except Exception as e:  # any transport/API failure, presented as a clean message
        raise AuthError(
            f"Audible sign-in didn't complete ({type(e).__name__}: {redact_customer_id(e)[:160]}). "
            "This is usually a mistyped/expired code or a network hiccup — try again."
        ) from e
    finally:
        status.stop()

    dest = config.auth_file(profile)
    _save(auth, dest, file_password)
    _forget_old_password(profile)
    console.print(f"[success]✓ Signed in and saved to {plain(dest)}[/success]")
    offer_keyring(profile, file_password, lambda q: bool(questionary.confirm(q, default=False).ask()))
    return auth


def import_file(
    src: Path | str,
    profile: str = "default",
    src_password: str | None = None,
    dest_password: str | None = None,
) -> audible.Authenticator:
    """Adopt an existing audible-format auth file — e.g. one made with
    audible-cli's `audible quickstart`, or a plain auth.txt produced by any
    script built on the `audible` package — instead of running the login
    wizard again. Re-saves it under this profile so `stacks` manages it
    going forward; the original file is left untouched."""
    src = Path(src)
    if not src.exists():
        raise AuthError(f"{src} does not exist")
    if config.auth_file(profile).exists():
        raise AuthError(
            f"profile '{profile}' already has a saved login — run `stacks auth logout` first "
            "(it deregisters the old device), or import into another --profile"
        )
    try:
        authenticator = audible.Authenticator.from_file(src, password=src_password)
    except Exception as first:  # noqa: BLE001 - audible raises assorted errors for a missing or wrong password
        if src_password is not None:
            raise AuthError(f"couldn't open {src.name}: {type(first).__name__}") from None
        src_password = getpass.getpass(f"Password for {src.name}: ")
        try:
            authenticator = audible.Authenticator.from_file(src, password=src_password)
        except Exception as e:  # noqa: BLE001 — never let a traceback carry the password
            raise AuthError(f"couldn't open {src.name} (wrong password?): {type(e).__name__}") from None

    if dest_password == "":
        raise AuthError("an empty password can't protect the auth file — nothing saved")
    dest = config.auth_file(profile)
    _save(authenticator, dest, dest_password)
    _forget_old_password(profile)
    return authenticator


# ------------------------------------------------------------------ keyring
#
# Opt-in, per profile: the auth-file password can be kept in the OS
# credential store (macOS Keychain, Windows Credential Locker, the Secret
# Service on Linux) through the `keyring` package, so an encrypted auth file
# opens without a prompt. A marker file beside the auth file records that the
# profile turned it on; without it stacks never calls the keyring, so a
# profile that didn't opt in never sees an unlock dialog or a backend error.
# Every keyring call is best-effort: any failure (no backend on a headless
# box, a locked or refused store) degrades to the password prompt. Messages
# name the exception type only, never its text or the password.
#
# Entries are stored under the service `stacks-cli` with the username
# `<profile>@<home id>`. The home id is a random value kept in the stacks
# home's `keyring-id` file, written once, on the first store. It names the
# home, not a path: it moves with the folder, and two homes never share one.

KEYRING_SERVICE = "stacks-cli"
_HOME_ID_FILE = "keyring-id"
_HOME_ID = re.compile(r"[0-9a-f]{32}")


def _home_id(create: bool = False) -> str | None:
    """This stacks home's keyring id, or None when it has none (nothing was
    ever stored from it). ``create`` writes a new one; that raises OSError
    when the file can't be written, and ValueError when it holds something
    other than an id (the message says to delete it)."""
    path = config.home_dir() / _HOME_ID_FILE
    if create and not path.exists():
        # Written in full to a temp file, then linked into place: the id
        # appears complete or not at all, and a racing store keeps the first.
        fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{_HOME_ID_FILE}-")
        try:
            with os.fdopen(fd, "w", encoding="ascii") as f:
                f.write(secrets.token_hex(16) + "\n")
                f.flush()
                os.fsync(f.fileno())
            with contextlib.suppress(FileExistsError):
                os.link(tmp, path)
        finally:
            os.unlink(tmp)
    try:
        value = path.read_text(encoding="ascii").strip()
    except FileNotFoundError:
        return None
    except OSError:
        if create:
            raise
        return None
    except UnicodeDecodeError:
        value = ""
    if _HOME_ID.fullmatch(value):
        return value
    if create:
        raise ValueError(f"{path} doesn't hold a keyring id; delete it and try again")
    return None


def _keyring_user(profile: str, create: bool = False) -> str | None:
    home_id = _home_id(create)
    return f"{profile}@{home_id}" if home_id else None


def keyring_marker(profile: str) -> Path:
    """Present while ``profile`` keeps its password in the keyring."""
    dest = config.auth_file(profile)
    return dest.with_name(f"{dest.stem}.keyring")


def keyring_enabled(profile: str) -> bool:
    return keyring_marker(profile).exists()


def keyring_backend_name() -> str:
    try:
        return str(keyring.get_keyring().name)
    except Exception:  # noqa: BLE001 — backend discovery can fail in many ways
        return "unavailable"


def keyring_get(profile: str) -> str | None:
    """The stored password, or None when there is none or the keyring can't
    be reached (no backend, locked, refused). Never raises."""
    user = _keyring_user(profile)
    if user is None:
        return None
    try:
        return keyring.get_password(KEYRING_SERVICE, user)
    except Exception:  # noqa: BLE001 — keyring.errors plus whatever a backend leaks
        return None


def keyring_store(profile: str, password: str) -> str | None:
    """Save ``password`` and turn the keyring on for ``profile``. Returns
    None on success, else a short reason (the password is kept nowhere).
    Reads the value back, since keyring's null backend accepts a write and
    keeps nothing. Never raises."""
    try:
        user = _keyring_user(profile, create=True)
    except OSError as e:
        return f"couldn't write the stacks keyring id ({type(e).__name__})"
    except ValueError as e:  # a damaged keyring-id file
        return str(e)
    if user is None:  # not reached: create=True returns an id or raises
        return "couldn't write the stacks keyring id"
    try:
        keyring.set_password(KEYRING_SERVICE, user, password)
        kept = keyring.get_password(KEYRING_SERVICE, user) == password
    except Exception as e:  # noqa: BLE001 — keyring.errors plus whatever a backend leaks
        return f"the system keyring refused it ({type(e).__name__})"
    if not kept:
        return f"the system keyring ({keyring_backend_name()}) didn't keep it"
    try:
        keyring_marker(profile).touch(mode=0o600, exist_ok=True)
    except OSError as e:
        # Without the marker stacks would never read the entry: take it back.
        with contextlib.suppress(Exception):  # best effort; the reason below still stands
            keyring.delete_password(KEYRING_SERVICE, user)
        return f"couldn't record that the profile uses the keyring ({type(e).__name__})"
    return None


def keyring_forget(profile: str, always: bool = False) -> bool | str:
    """Turn the keyring off for ``profile`` and delete its stored password.
    The keyring is only called when the profile had turned it on, or with
    ``always``. Returns True when a stored password was deleted, False
    when there was none (or there is no keyring backend and the profile
    never turned it on), or the exception's type name
    when the keyring couldn't delete it; then the entry and the marker are
    both kept, so a retry can still find it. Never raises."""
    marker = keyring_marker(profile)
    if not (marker.exists() or always):
        return False
    user = _keyring_user(profile)
    result: bool | str = False
    if user is not None:
        try:
            keyring.delete_password(KEYRING_SERVICE, user)
            result = True
        except keyring.errors.PasswordDeleteError as e:
            # Backends raise this for "not found" and for real failures alike
            # (macOS: any Keychain error, locked or denied; KWallet: a
            # cancelled prompt). Only an entry that is really gone is "none".
            try:
                left = keyring.get_password(KEYRING_SERVICE, user)
            except Exception:  # noqa: BLE001 — keyring.errors plus whatever a backend leaks
                return type(e).__name__
            if left is not None:
                return type(e).__name__
        except keyring.errors.NoKeyringError as e:
            # No backend at all. A profile that turned the keyring on stored
            # its password in one that is unreachable now, so that is a
            # failure; without the marker nothing was ever stored for it.
            if marker.exists():
                return type(e).__name__
        except Exception as e:  # noqa: BLE001 — keyring.errors plus whatever a backend leaks
            return type(e).__name__
    try:
        marker.unlink(missing_ok=True)
    except OSError:
        pass  # load() then finds no password and asks for it, with a warning
    return result


def keyring_forget_failed(reason: str) -> str:
    """The message for a keyring_forget that couldn't delete the password."""
    return f"couldn't delete it from the system keyring ({reason}); it is still there — retry `stacks auth keyring off`"


def _forget_note(profile: str, deleted: str = " and its password from the system keyring") -> str:
    """keyring_forget, as a clause to append to a sign-out note. A failed
    delete is printed as a warning instead, since the sign-out itself worked."""
    result = keyring_forget(profile)
    if result is True:
        return deleted
    if result is not False:
        warn(f"the auth-file password for '{plain(profile)}': {keyring_forget_failed(str(result))}")
    return ""


def _forget_old_password(profile: str) -> None:
    """A new login or import replaced the profile's file: an old marker and
    password must not carry over to it. Called only after the save worked,
    so a failed save leaves the old file and its keyring entry together."""
    result = keyring_forget(profile)
    if isinstance(result, str):
        warn(f"the old auth-file password: {keyring_forget_failed(result)}")


def offer_keyring(profile: str, password: str | None, ask) -> bool:
    """After a login or import that encrypted the file, offer to keep its
    password in the keyring. ``ask(question) -> bool`` asks the user; the
    default answer is no. True when the password was saved."""
    if not password or not ask("Save this password in the system keyring, so stacks doesn't ask for it each run?"):
        return False
    reason = keyring_store(profile, password)
    if reason:
        warn(f"not saved: {reason} — stacks will ask for the password each run")
        return False
    console.print(f"[success]✓ Saved in the system keyring ({plain(keyring_backend_name())})[/success]")
    return True


def _opens_without_password(dest: Path) -> bool:
    try:
        audible.Authenticator.from_file(dest)
    except Exception:  # noqa: BLE001 — encrypted (FileEncryptionError) or damaged
        return False
    return True


def enable_keyring(profile: str) -> str:
    """Ask for the auth file's password, check that it opens the file, and
    keep it in the keyring. Returns a note; raises AuthError."""
    dest = config.auth_file(profile)
    if not dest.exists():
        raise AuthError(f"no saved login for profile '{profile}' — run `stacks auth login` first")
    if _opens_without_password(dest):
        raise AuthError(f"{dest.name} isn't password-protected, so there's no password to keep")
    if not _stdin_is_tty():
        raise AuthError("there's no terminal to ask for the password on — run this from an interactive shell")
    pw = getpass.getpass(f"Password for auth file '{dest.name}': ")
    try:
        audible.Authenticator.from_file(dest, password=pw)
    except Exception as e:  # noqa: BLE001 — never let a traceback carry the password
        raise AuthError(f"couldn't open {dest.name} with that password: {type(e).__name__}") from None
    reason = keyring_store(profile, pw)
    if reason:
        raise AuthError(f"not saved: {reason}")
    return f"saved the password for '{profile}' in the system keyring ({keyring_backend_name()})"


def _stdin_is_tty() -> bool:
    return sys.stdin is not None and sys.stdin.isatty()


def load(profile: str = "default") -> audible.Authenticator:
    """Load a saved Authenticator, prompting for its password if encrypted."""
    dest = config.auth_file(profile)
    if not dest.exists():
        raise AuthError(f"no saved login for profile '{profile}' — run `stacks auth login` first")
    try:
        return audible.Authenticator.from_file(dest)
    except FileEncryptionError:
        pass  # encrypted: ask for the password below
    except Exception as e:  # noqa: BLE001 — a damaged or unreadable file: say so, don't ask for a password
        raise AuthError(f"couldn't open {dest.name} ({type(e).__name__}: {str(e)[:120]})") from None
    if keyring_enabled(profile):
        stored = keyring_get(profile)
        if stored is None:
            warn("couldn't read the auth-file password from the system keyring — asking instead")
        else:
            try:
                return audible.Authenticator.from_file(dest, password=stored)
            except Exception:  # noqa: BLE001 — never let a traceback carry the password
                warn(
                    f"the password saved in the system keyring doesn't open {dest.name} — asking instead "
                    "(`stacks auth keyring on` replaces it)"
                )
    if not _stdin_is_tty():
        raise AuthError(
            f"{dest.name} is password-protected, but there's no terminal to ask for the password on — "
            "run stacks from an interactive shell"
        )
    pw = getpass.getpass(f"Password for auth file '{dest.name}': ")
    try:
        return audible.Authenticator.from_file(dest, password=pw)
    except Exception as e:  # noqa: BLE001 — never let a traceback carry the password
        raise AuthError(f"couldn't open {dest.name} (wrong password, or a damaged file): {type(e).__name__}") from None


def _login_is_dead(e: BaseException) -> bool:
    """True when Amazon rejected the refresh token itself. audible's
    `deregister_device()` refreshes the access token first, via `httpx.post`
    + `raise_for_status()`, so a revoked or expired refresh token surfaces as
    an HTTPStatusError: 400 `invalid_grant` (OAuth 2.0, RFC 6749 §5.2), or
    401. The deregister call itself raises a bare Exception instead, so an
    HTTPStatusError can only come from the refresh."""
    if not isinstance(e, httpx.HTTPStatusError):
        return False
    status = e.response.status_code
    if status == 401:
        return True
    if status != 400:
        return False
    try:
        body = e.response.json()
    except Exception:  # noqa: BLE001 — not JSON: fall back to the raw text
        return "invalid_grant" in e.response.text
    return isinstance(body, dict) and body.get("error") == "invalid_grant"


def _describe_failure(e: BaseException) -> str:
    """A short, single-line reason for a failed deregister: the HTTP status
    when there is one, else a trimmed `str(e)` (audible raises a bare
    Exception carrying the server's JSON error for a non-200 deregister)."""
    if isinstance(e, httpx.HTTPStatusError):
        return f"HTTP {e.response.status_code}"
    detail = " ".join(redact_customer_id(e).split())[:120]
    return f"{type(e).__name__}: {detail}" if detail else type(e).__name__


def logout(profile: str = "default", deregister: bool = True) -> tuple[bool, str]:
    """Sign out of a profile. By default also deregisters the device with
    Amazon, not just the local file — otherwise every `auth login` leaves an
    orphaned 'Audible for iPhone' registration behind, and once enough pile up
    Audible stops honoring new ones (API calls 403 'could not be
    authenticated'). Returns (removed_local, human-readable note)."""
    dest = config.auth_file(profile)
    if not dest.exists():
        return False, "nothing to sign out of" + _forget_note(
            profile, "; deleted a leftover password from the system keyring"
        )
    note = "removed local auth"
    if deregister:
        try:
            auth = load(profile)
        except Exception as e:  # noqa: BLE001
            # Usually a mistyped password. Deleting the file now would orphan
            # the device registration for good: it's the only credential that
            # can deregister it.
            return False, (
                f"couldn't open the auth file ({str(e)[:80]}) — kept it so the device can still be "
                "deregistered; try again, or `stacks auth logout --keep-device` to just delete it"
            )
        try:
            auth.deregister_device()
            note = "deregistered the device with Amazon and removed local auth"
        except Exception as e:  # noqa: BLE001
            if _login_is_dead(e):
                # Amazon refused the refresh token: the file can no longer
                # deregister anything, so keeping it would only strand the user.
                note = (
                    "removed local auth (Amazon no longer accepts this login, so stacks couldn't "
                    "deregister the device; if it still shows under your Amazon devices, remove it there)"
                )
            else:
                # A network hiccup or server error: the file is still the only
                # credential that can deregister this device. Keep it.
                return False, (
                    f"couldn't deregister the device with Amazon ({_describe_failure(e)}) — kept the auth "
                    "file; try again, or `stacks auth logout --keep-device` to just delete it"
                )
    dest.unlink()
    return True, note + _forget_note(profile)


def deregister_all(profile: str = "default") -> str:
    """Deregister EVERY device on the account (this stacks profile, the Audible
    app on your phone, everything) and remove the local auth file. Use this to
    clear a pile-up of stale registrations that's causing API 403s. You'll need
    to sign back in everywhere afterward."""
    auth = load(profile)
    try:
        auth.deregister_device(deregister_all=True)
    except Exception as e:  # noqa: BLE001 — the file is still the login that can retry this
        raise AuthError(f"couldn't deregister the devices ({_describe_failure(e)}) — kept the auth file") from None
    config.auth_file(profile).unlink(missing_ok=True)
    return "deregistered all devices on the account and removed local auth" + _forget_note(profile)


def status(profile: str = "default") -> dict:
    dest = config.auth_file(profile)
    if not dest.exists():
        return {"profile": profile, "signed_in": False, "path": str(dest)}
    try:
        auth = load(profile)
        customer = getattr(auth, "customer_info", {}) or {}
        return {
            "profile": profile,
            "signed_in": True,
            "path": str(dest),
            "name": customer.get("name") or customer.get("user_id", "unknown"),
            "locale": getattr(getattr(auth, "locale", None), "country_code", "?"),
        }
    except Exception as e:  # noqa: BLE001 — surface any load failure as status info
        # The file exists but couldn't be opened (usually a mistyped
        # password). Callers must not treat this as "signed out" and offer a
        # fresh login over it.
        return {"profile": profile, "signed_in": False, "locked": True, "path": str(dest), "error": str(e)}
