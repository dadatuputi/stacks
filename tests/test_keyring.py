"""The opt-in keyring for the auth-file password. Every test runs against an
in-memory backend (or keyring's own fail/null backends): conftest forbids
the real one."""

import audible
import keyring
import pytest
from keyring.backend import KeyringBackend
from keyring.backends import fail, null
from keyring.errors import KeyringError, PasswordDeleteError
from typer.testing import CliRunner

from stacks import auth as auth_mod, cli, config, doctor


class MemoryKeyring(KeyringBackend):
    priority = 1

    def __init__(self):
        super().__init__()
        self.store: dict[tuple[str, str], str] = {}

    def get_password(self, service, username):
        return self.store.get((service, username))

    def set_password(self, service, username, password):
        self.store[(service, username)] = password

    def delete_password(self, service, username):
        if self.store.pop((service, username), None) is None:
            raise PasswordDeleteError("not found")


class RefusingKeyring(KeyringBackend):
    """Fails the test on any call: for paths that must not touch the keyring."""

    priority = 1

    def get_password(self, service, username):
        pytest.fail("the keyring must not be called")

    set_password = delete_password = get_password


class DenyingKeyring(MemoryKeyring):
    """Keeps what it stores, and raises PasswordDeleteError for any delete, as
    macOS does for a locked or denied Keychain."""

    def delete_password(self, service, username):
        raise PasswordDeleteError("denied")


class StuckKeyring(MemoryKeyring):
    """Keeps what it stores, and can't delete it (a locked store, say)."""

    def delete_password(self, service, username):
        raise KeyringError("locked")


@pytest.fixture
def ring():
    kr = MemoryKeyring()
    keyring.set_keyring(kr)
    return kr


def _real_auth():
    a = audible.Authenticator()
    a._update_attrs(
        access_token="Atna|x",
        refresh_token="Atnr|y",
        expires=9999999999.0,
        device_info={"device_type": "A", "device_serial_number": "S"},
        customer_info={"user_id": "u", "name": "Reader"},
    )
    a.locale = "us"
    return a


def _encrypted(profile="p", pw="pw"):
    auth_mod._save(_real_auth(), config.auth_file(profile), pw)


def _no_prompt(monkeypatch):
    monkeypatch.setattr(auth_mod, "_stdin_is_tty", lambda: True)
    monkeypatch.setattr(auth_mod.getpass, "getpass", lambda prompt="": pytest.fail("must not prompt"))


def _answers(monkeypatch, pw):
    asked = []
    monkeypatch.setattr(auth_mod, "_stdin_is_tty", lambda: True)
    monkeypatch.setattr(auth_mod.getpass, "getpass", lambda prompt="": asked.append(prompt) or pw)
    return asked


# --- storing -------------------------------------------------------------------


def test_store_keys_entries_by_profile_and_home_id(home, ring):
    assert auth_mod.keyring_store("a", "pw-a") is None
    assert auth_mod.keyring_store("b", "pw-b") is None
    home_id = (home / "keyring-id").read_text().strip()
    assert len(home_id) == 32
    assert set(ring.store) == {("stacks-cli", f"a@{home_id}"), ("stacks-cli", f"b@{home_id}")}
    assert auth_mod.keyring_enabled("a") and auth_mod.keyring_enabled("b")
    assert auth_mod.keyring_get("a") == "pw-a"


def test_the_entry_moves_with_the_home_and_other_homes_get_their_own(home, ring, tmp_path, monkeypatch):
    auth_mod.keyring_store("p", "pw")
    moved = tmp_path / "moved"
    home.rename(moved)
    monkeypatch.setenv("STACKS_HOME", str(moved))
    assert auth_mod.keyring_get("p") == "pw"

    monkeypatch.setenv("STACKS_HOME", str(tmp_path / "other"))
    assert auth_mod.keyring_get("p") is None
    auth_mod.keyring_store("p", "pw-2")
    assert len(ring.store) == 2


def test_a_relative_stacks_home_is_keyed_by_its_id_not_its_path(home, ring, tmp_path, monkeypatch):
    (tmp_path / "x").mkdir()
    (tmp_path / "y").mkdir()
    monkeypatch.setenv("STACKS_HOME", "h")
    monkeypatch.chdir(tmp_path / "x")
    auth_mod.keyring_store("p", "pw-x")
    monkeypatch.chdir(tmp_path / "y")
    assert auth_mod.keyring_get("p") is None


def test_store_backend_name_is_keyrings_own(home, ring):
    assert auth_mod.keyring_backend_name() == ring.name


def test_store_that_cannot_write_the_marker_takes_the_entry_back(home, ring, tmp_path, monkeypatch):
    monkeypatch.setattr(auth_mod, "keyring_marker", lambda profile: tmp_path / "missing" / "m.keyring")
    reason = auth_mod.keyring_store("p", "pw")
    assert reason and "FileNotFoundError" in reason and "pw" not in reason.split("(")[1]
    assert ring.store == {}


@pytest.mark.parametrize("content", [b"", b"\n", b"not-an-id\n", "\u00e9t\u00e9".encode() * 8])
def test_a_damaged_keyring_id_says_to_delete_it(home, ring, content):
    auth_mod.keyring_store("x", "pw")  # creates the home and its id
    (home / "keyring-id").write_bytes(content)
    reason = auth_mod.keyring_store("p", "pw")
    assert reason == f"{home / 'keyring-id'} doesn't hold a keyring id; delete it and try again"
    assert not auth_mod.keyring_enabled("p") and auth_mod.keyring_get("x") is None

    (home / "keyring-id").unlink()
    assert auth_mod.keyring_store("p", "pw") is None and auth_mod.keyring_get("p") == "pw"


def test_the_keyring_id_appears_complete_or_not_at_all(home, ring, monkeypatch):
    def crash(src, dst):
        raise KeyboardInterrupt

    auth_mod.keyring_store("x", "pw")  # creates the home
    (home / "keyring-id").unlink()
    # a context, not monkeypatch.undo(): that would also undo conftest's isolation
    with monkeypatch.context() as m:
        m.setattr(auth_mod.os, "link", crash)
        with pytest.raises(KeyboardInterrupt):
            auth_mod.keyring_store("p", "pw")
    assert not (home / "keyring-id").exists()
    assert not [f.name for f in home.iterdir() if f.name.startswith(".keyring-id")]  # no temp file left
    assert auth_mod.keyring_store("p", "pw") is None and auth_mod.keyring_get("p") == "pw"


@pytest.mark.parametrize("backend", [fail.Keyring, null.Keyring], ids=["no-backend", "null"])
def test_store_without_a_working_keyring_reports_and_stays_off(home, backend):
    keyring.set_keyring(backend())
    reason = auth_mod.keyring_store("p", "secret-pw")
    assert reason and "secret-pw" not in reason
    assert not auth_mod.keyring_enabled("p")


def test_forget_without_a_backend_reports_it_and_keeps_the_marker(home, ring):
    auth_mod.keyring_store("p", "pw")
    keyring.set_keyring(fail.Keyring())
    assert auth_mod.keyring_forget("p") == "NoKeyringError"
    assert auth_mod.keyring_enabled("p")


def test_off_without_a_backend_and_never_turned_on_reports_nothing_stored(home, ring):
    auth_mod.keyring_store("other", "pw")  # writes the home's keyring id
    keyring.set_keyring(fail.Keyring())
    assert auth_mod.keyring_forget("p", always=True) is False
    r = CliRunner().invoke(cli.app, ["--profile", "p", "auth", "keyring", "off"])
    assert r.exit_code == 0 and "no password was stored" in " ".join(r.output.split())


def test_forget_with_nothing_stored_turns_it_off(home, ring):
    auth_mod.keyring_store("p", "pw")
    ring.store.clear()  # PasswordDeleteError from the backend
    assert auth_mod.keyring_forget("p") is False
    assert not auth_mod.keyring_enabled("p")


def test_forget_whose_delete_is_denied_keeps_the_entry_and_the_marker(home):
    keyring.set_keyring(DenyingKeyring())
    auth_mod.keyring_store("p", "pw")
    assert auth_mod.keyring_forget("p") == "PasswordDeleteError"
    assert auth_mod.keyring_enabled("p") and auth_mod.keyring_get("p") == "pw"


def test_forget_whose_delete_and_read_both_fail_keeps_the_marker(home, monkeypatch):
    kr = DenyingKeyring()
    keyring.set_keyring(kr)
    auth_mod.keyring_store("p", "pw")
    monkeypatch.setattr(kr, "get_password", lambda service, username: (_ for _ in ()).throw(KeyringError("locked")))
    assert auth_mod.keyring_forget("p") == "PasswordDeleteError"
    assert auth_mod.keyring_enabled("p")


def test_forget_that_cannot_delete_keeps_the_entry_and_the_marker(home):
    kr = StuckKeyring()
    keyring.set_keyring(kr)
    auth_mod.keyring_store("p", "pw")
    assert auth_mod.keyring_forget("p") == "KeyringError"
    assert auth_mod.keyring_enabled("p") and auth_mod.keyring_get("p") == "pw"

    r = CliRunner().invoke(cli.app, ["--profile", "p", "auth", "keyring", "off"])
    assert r.exit_code == 1
    out = " ".join(r.output.split())
    assert "couldn't delete it from the system keyring (KeyringError)" in out
    assert "retry `stacks auth keyring off`" in out and "no password was stored" not in out


def test_logout_and_deregister_all_warn_of_a_failed_delete(home, monkeypatch):
    keyring.set_keyring(StuckKeyring())
    _encrypted()
    auth_mod.keyring_store("p", "pw")
    monkeypatch.setattr(auth_mod, "_stdin_is_tty", lambda: True)
    monkeypatch.setattr(auth_mod.getpass, "getpass", lambda prompt="": "pw")
    r = CliRunner().invoke(cli.app, ["--profile", "p", "auth", "logout", "--keep-device"])
    out = " ".join(r.output.split())
    assert r.exit_code == 0 and "✓ removed local auth" in out
    assert "! the auth-file password for 'p': couldn't delete it from the system keyring (KeyringError)" in out
    assert "retry `stacks auth keyring off`" in out and "✓ removed local auth;" not in out
    assert auth_mod.keyring_enabled("p")

    _encrypted()
    monkeypatch.setattr(audible.Authenticator, "deregister_device", lambda self, **kw: None)
    r = CliRunner().invoke(cli.app, ["--profile", "p", "auth", "deregister-all"], input="y\n")
    out = " ".join(r.output.split())
    assert r.exit_code == 0 and "✓ deregistered all devices on the account and removed local auth" in out
    assert "! the auth-file password for 'p': couldn't delete it from the system keyring (KeyringError)" in out


def test_deregister_all_reports_the_deleted_password(home, ring, monkeypatch):
    _encrypted()
    auth_mod.keyring_store("p", "pw")
    monkeypatch.setattr(audible.Authenticator, "deregister_device", lambda self, **kw: None)
    assert "password from the system keyring" in auth_mod.deregister_all("p")
    assert ring.store == {} and not auth_mod.keyring_enabled("p")


def test_forget_never_calls_the_keyring_for_a_profile_that_did_not_opt_in(home):
    keyring.set_keyring(RefusingKeyring())
    assert auth_mod.keyring_forget("p") is False


# --- loading -------------------------------------------------------------------


def test_load_uses_the_stored_password_without_prompting(home, ring, monkeypatch):
    _encrypted()
    auth_mod.keyring_store("p", "pw")
    _no_prompt(monkeypatch)
    assert auth_mod.load("p").refresh_token == "Atnr|y"


def test_load_never_calls_the_keyring_unless_turned_on(home, monkeypatch):
    _encrypted()
    keyring.set_keyring(RefusingKeyring())
    asked = _answers(monkeypatch, "pw")
    assert auth_mod.load("p").refresh_token == "Atnr|y"
    assert len(asked) == 1


def test_wrong_stored_password_says_so_and_falls_back_to_the_prompt(home, ring, monkeypatch, capsys):
    _encrypted()
    auth_mod.keyring_store("p", "stale-pw")
    asked = _answers(monkeypatch, "pw")
    assert auth_mod.load("p").refresh_token == "Atnr|y"
    assert len(asked) == 1
    out = capsys.readouterr().out
    assert "doesn't open" in out and "stale-pw" not in out


def test_unreachable_keyring_falls_back_to_the_prompt(home, ring, monkeypatch, capsys):
    _encrypted()
    auth_mod.keyring_store("p", "pw")
    keyring.set_keyring(fail.Keyring())
    asked = _answers(monkeypatch, "pw")
    assert auth_mod.load("p").refresh_token == "Atnr|y"
    assert len(asked) == 1
    assert "couldn't read" in capsys.readouterr().out


# --- login / import / enable ---------------------------------------------------------


def test_offer_is_not_made_without_a_password(home):
    keyring.set_keyring(RefusingKeyring())
    auth_mod.offer_keyring("p", None, lambda q: pytest.fail("must not ask"))


def test_offer_declined_stores_nothing(home, ring):
    auth_mod.offer_keyring("p", "pw", lambda q: False)
    assert ring.store == {} and not auth_mod.keyring_enabled("p")


def test_cli_import_with_keyring_stores_the_new_password(home, ring, tmp_path, monkeypatch):
    src = tmp_path / "auth.txt"
    _real_auth().to_file(src, password=None, encryption=False)
    monkeypatch.setattr(auth_mod, "choose_file_password", lambda prompt="": "new-pw")
    r = CliRunner().invoke(cli.app, ["--profile", "p", "auth", "import", str(src), "--keyring"])
    assert r.exit_code == 0, r.output
    assert auth_mod.keyring_get("p") == "new-pw"
    assert "new-pw" not in r.output


def test_cli_import_with_keyring_fails_when_the_keyring_refuses(home, tmp_path, monkeypatch):
    src = tmp_path / "auth.txt"
    _real_auth().to_file(src, password=None, encryption=False)
    monkeypatch.setattr(auth_mod, "choose_file_password", lambda prompt="": "new-pw")
    r = CliRunner().invoke(cli.app, ["--profile", "p", "auth", "import", str(src), "--keyring"])
    assert r.exit_code == 1 and "not saved" in r.output
    assert not auth_mod.keyring_enabled("p")


class _Ask:
    def __init__(self, value):
        self.value = value

    def ask(self):
        return self.value


def test_import_drops_a_deleted_files_keyring_password(home, ring, tmp_path):
    auth_mod.keyring_store("p", "old-pw")  # its auth file was deleted by hand
    src = tmp_path / "auth.txt"
    _real_auth().to_file(src, password=None, encryption=False)
    auth_mod.import_file(src, "p", dest_password="new-pw")
    assert ring.store == {} and not auth_mod.keyring_enabled("p")


def test_a_failed_import_keeps_the_old_keyring_password(home, ring, tmp_path, monkeypatch):
    auth_mod.keyring_store("p", "old-pw")
    src = tmp_path / "auth.txt"
    _real_auth().to_file(src, password=None, encryption=False)

    def full(*a, **k):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(auth_mod, "_save", full)
    with pytest.raises(OSError):
        auth_mod.import_file(src, "p", dest_password="new-pw")
    assert auth_mod.keyring_enabled("p") and auth_mod.keyring_get("p") == "old-pw"


def test_login_drops_a_deleted_files_keyring_password(home, ring, monkeypatch):
    auth_mod.keyring_store("p", "old-pw")  # its auth file was deleted by hand
    monkeypatch.setattr(auth_mod.questionary, "text", lambda *a, **k: _Ask("me@example.com"))
    monkeypatch.setattr(auth_mod.questionary, "confirm", lambda *a, **k: _Ask(False))
    monkeypatch.setattr(auth_mod.getpass, "getpass", lambda prompt="": "pw")
    monkeypatch.setattr(auth_mod.audible.Authenticator, "from_login", classmethod(lambda cls, *a, **k: _real_auth()))
    auth_mod.login("p", locale="us")
    assert ring.store == {} and not auth_mod.keyring_enabled("p")


def test_cli_import_refuses_keyring_without_encryption(home, ring, tmp_path):
    src = tmp_path / "auth.txt"
    _real_auth().to_file(src, password=None, encryption=False)
    r = CliRunner().invoke(cli.app, ["auth", "import", str(src), "--no-encrypt", "--keyring"])
    assert r.exit_code == 1 and "--encrypt" in r.output
    assert not config.auth_file("default").exists()


def test_keyring_on_checks_the_password_first(home, ring, monkeypatch):
    _encrypted()
    _answers(monkeypatch, "wrong")
    r = CliRunner().invoke(cli.app, ["--profile", "p", "auth", "keyring", "on"])
    assert r.exit_code == 1 and "couldn't open" in r.output
    assert ring.store == {} and not auth_mod.keyring_enabled("p")

    _answers(monkeypatch, "pw")
    r = CliRunner().invoke(cli.app, ["--profile", "p", "auth", "keyring", "on"])
    assert r.exit_code == 0, r.output
    assert auth_mod.keyring_get("p") == "pw" and auth_mod.keyring_enabled("p")


def test_keyring_on_refuses_an_unencrypted_file(home, ring, monkeypatch):
    auth_mod._save(_real_auth(), config.auth_file("p"), None)
    _no_prompt(monkeypatch)
    r = CliRunner().invoke(cli.app, ["--profile", "p", "auth", "keyring", "on"])
    assert r.exit_code == 1 and "isn't password-protected" in r.output


def test_keyring_off_deletes_the_password(home, ring):
    auth_mod.keyring_store("p", "pw")
    r = CliRunner().invoke(cli.app, ["--profile", "p", "auth", "keyring", "off"])
    assert r.exit_code == 0, r.output
    assert ring.store == {} and not auth_mod.keyring_enabled("p")
    r = CliRunner().invoke(cli.app, ["--profile", "p", "auth", "keyring", "off"])
    assert r.exit_code == 0 and "no password was stored" in r.output


# --- logout --------------------------------------------------------------------


def test_logout_deletes_the_stored_password(home, ring, monkeypatch):
    _encrypted()
    auth_mod.keyring_store("p", "pw")
    removed, note = auth_mod.logout("p", deregister=False)
    assert removed and "keyring" in note
    assert ring.store == {} and not auth_mod.keyring_enabled("p")


def test_logout_without_a_file_still_drops_a_leftover_password(home, ring):
    auth_mod.keyring_store("p", "pw")
    removed, note = auth_mod.logout("p")
    assert not removed and "leftover password" in note
    assert ring.store == {} and not auth_mod.keyring_enabled("p")


def test_logout_that_keeps_the_file_keeps_the_password(home, ring, monkeypatch):
    _encrypted()
    auth_mod.keyring_store("p", "pw")

    def refuse(self, **kw):
        raise RuntimeError("server said no")

    monkeypatch.setattr(audible.Authenticator, "deregister_device", refuse)
    removed, _ = auth_mod.logout("p")  # opens the file with the stored password
    assert not removed
    assert auth_mod.keyring_get("p") == "pw"


# --- doctor --------------------------------------------------------------------


def test_doctor_check_keyring_statuses():
    def opens(pw):
        return pw == "s3cret"

    assert doctor.check_keyring("p", False, lambda: pytest.fail("must not read"), opens, "").status == "skip"
    assert doctor.check_keyring("p", True, lambda: None, opens, "B").status == "warn"
    assert doctor.check_keyring("p", True, lambda: "old", opens, "B").status == "warn"
    ok = doctor.check_keyring("p", True, lambda: "s3cret", opens, "MemoryKeyring")
    assert ok.status == "ok" and "MemoryKeyring" in ok.detail and "s3cret" not in ok.detail


def test_doctor_opens_an_encrypted_file_with_the_stored_password(home, ring, monkeypatch):
    config.set_profile("p")
    _encrypted()
    auth_mod.keyring_store("p", "pw")
    monkeypatch.setattr(doctor, "check_ffmpeg", lambda: doctor.Check("ffmpeg", "ok", ""))
    monkeypatch.setattr(doctor, "check_ffprobe", lambda: doctor.Check("ffprobe", "ok", ""))
    checks = {c.name: c for c in doctor.run_checks("p")}
    assert checks["auth (p)"].status == "ok" and checks["auth (p)"].detail == "signed in (us)"
    assert checks["keyring (p)"].status == "ok"


@pytest.mark.parametrize("serial", ["S", "0123456789ABCDEF0123456789ABCDEF"])  # ok, and the old-serial warn
def test_doctor_output_names_no_account(home, monkeypatch, serial):
    # live-audible runs `stacks doctor --online` in a public repository's log
    auth = _real_auth()
    auth.device_info = {"device_type": doctor.IPHONE_DEVICE_TYPE, "device_serial_number": serial}
    auth.customer_info = {"user_id": "amzn1.account.AEXAMPLE1", "name": "Jane Q. Owner", "home_region": "NA"}
    auth_mod._save(auth, config.auth_file("default"), None)
    monkeypatch.setattr(doctor, "check_ffmpeg", lambda: doctor.Check("ffmpeg", "ok", ""))
    monkeypatch.setattr(doctor, "check_ffprobe", lambda: doctor.Check("ffprobe", "ok", ""))
    out = CliRunner().invoke(cli.app, ["doctor"]).output
    assert "signed in (us)" in out
    for value in ("Jane", "Owner", "amzn1", "AEXAMPLE1"):
        assert value not in out


def test_doctor_does_not_touch_the_keyring_when_off(home, monkeypatch):
    _encrypted()
    keyring.set_keyring(RefusingKeyring())
    checks = {c.name: c for c in doctor.run_checks("p")}
    assert checks["keyring (p)"].status == "skip"
