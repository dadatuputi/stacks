import types

import pytest
from audible.exceptions import Unauthorized

from stacks import auth as auth_mod
from stacks import config


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("STACKS_HOME", str(tmp_path / "h"))
    return tmp_path / "h"


def _with_deregister(monkeypatch, exc):
    def deregister_device():
        if exc is not None:
            raise exc
    monkeypatch.setattr(auth_mod, "load", lambda profile: types.SimpleNamespace(deregister_device=deregister_device))


def test_logout_keeps_file_when_deregister_fails(home, monkeypatch):
    config.auth_file("p").write_text("{}")
    _with_deregister(monkeypatch, ConnectionError("network down"))
    removed, note = auth_mod.logout("p")
    assert removed is False
    assert config.auth_file("p").exists()
    assert "try again" in note and "--keep-device" in note


def test_logout_deletes_when_token_is_already_dead(home, monkeypatch):
    config.auth_file("p").write_text("{}")
    resp = types.SimpleNamespace(status_code=401, reason_phrase="Unauthorized")
    _with_deregister(monkeypatch, Unauthorized(resp, {"message": "expired"}))
    removed, note = auth_mod.logout("p")
    assert removed is True and not config.auth_file("p").exists()


def test_logout_deletes_after_successful_deregister(home, monkeypatch):
    config.auth_file("p").write_text("{}")
    _with_deregister(monkeypatch, None)
    removed, note = auth_mod.logout("p")
    assert removed and "deregistered" in note and not config.auth_file("p").exists()


# --- auth.load -------------------------------------------------------------

import base64  # noqa: E402
import json  # noqa: E402
import os  # noqa: E402
import stat  # noqa: E402
import struct  # noqa: E402

import audible  # noqa: E402


def _real_auth():
    a = audible.Authenticator()
    a._update_attrs(access_token="Atna|x", refresh_token="Atnr|y", expires=9999999999.0,
                    device_info={"device_type": "A", "device_serial_number": "S"}, customer_info={"user_id": "u"})
    a.locale = "us"
    return a


def _kdf_iterations(path):
    salt = base64.b64decode(json.loads(path.read_text())["salt"])
    assert salt[:1] == b"$" and salt[3:4] == b"$"
    return struct.unpack(">H", salt[1:3])[0]


def test_load_prompts_only_for_an_encrypted_file(home, monkeypatch):
    auth_mod._save(_real_auth(), config.auth_file("p"), "pw")
    monkeypatch.setattr(auth_mod, "_stdin_is_tty", lambda: True)
    asked = []
    monkeypatch.setattr(auth_mod.getpass, "getpass", lambda prompt="": asked.append(prompt) or "pw")
    assert auth_mod.load("p").refresh_token == "Atnr|y"
    assert len(asked) == 1


@pytest.mark.parametrize("make", [
    lambda p: p.mkdir(),                                                # unreadable as a file
    lambda p: p.write_text('{"adp_token": "x", "locale_code": "zz"}'),  # plain JSON, bad content
], ids=["unreadable", "bad-plain-json"])
def test_load_reports_a_damaged_file_without_prompting(home, monkeypatch, make):
    # (Non-JSON bytes are indistinguishable from audible's "bytes" encryption,
    # so those do prompt, and a failure there says "or a damaged file".)
    make(config.auth_file("p"))
    monkeypatch.setattr(auth_mod, "_stdin_is_tty", lambda: True)
    monkeypatch.setattr(auth_mod.getpass, "getpass", lambda prompt="": pytest.fail("must not prompt"))
    with pytest.raises(auth_mod.AuthError, match="couldn't open"):
        auth_mod.load("p")


def test_load_without_a_tty_fails_instead_of_blocking(home, monkeypatch):
    auth_mod._save(_real_auth(), config.auth_file("p"), "pw")
    monkeypatch.setattr(auth_mod, "_stdin_is_tty", lambda: False)
    monkeypatch.setattr(auth_mod.getpass, "getpass", lambda prompt="": pytest.fail("must not prompt"))
    with pytest.raises(auth_mod.AuthError, match="no terminal"):
        auth_mod.load("p")


def test_load_wrong_password_is_a_clean_autherror(home, monkeypatch):
    auth_mod._save(_real_auth(), config.auth_file("p"), "pw")
    monkeypatch.setattr(auth_mod, "_stdin_is_tty", lambda: True)
    monkeypatch.setattr(auth_mod.getpass, "getpass", lambda prompt="": "nope")
    with pytest.raises(auth_mod.AuthError, match="wrong password") as ei:
        auth_mod.load("p")
    assert "nope" not in str(ei.value) and ei.value.__suppress_context__


# --- saving ------------------------------------------------------------------

def test_encrypted_save_uses_65535_kdf_iterations(home):
    dest = config.auth_file("p")
    auth_mod._save(_real_auth(), dest, "pw")
    assert _kdf_iterations(dest) == 65535
    assert audible.Authenticator.from_file(dest, password="pw").refresh_token == "Atnr|y"


def test_old_1000_iteration_file_still_opens(home, monkeypatch):
    dest = config.auth_file("p")
    _real_auth().to_file(dest, password="pw", encryption="json")  # audible's default, as older stacks wrote it
    assert _kdf_iterations(dest) == 1000
    monkeypatch.setattr(auth_mod, "_stdin_is_tty", lambda: True)
    monkeypatch.setattr(auth_mod.getpass, "getpass", lambda prompt="": "pw")
    assert auth_mod.load("p").refresh_token == "Atnr|y"


def test_save_replaces_a_planted_symlink_instead_of_following_it(home, tmp_path):
    target = tmp_path / "victim.txt"
    target.write_text("keep me")
    dest = config.auth_file("p")
    dest.symlink_to(target)
    a = _real_auth()
    auth_mod._save(a, dest, None)
    assert target.read_text() == "keep me"
    assert not dest.is_symlink()
    assert stat.S_IMODE(os.stat(dest).st_mode) == 0o600
    assert json.loads(dest.read_text())["refresh_token"] == "Atnr|y"
    assert a.filename == dest
    assert [p.name for p in dest.parent.iterdir() if p.name.endswith(".tmp")] == []


def test_failed_save_leaves_no_temp_file_and_keeps_the_old_one(home):
    dest = config.auth_file("p")
    dest.write_text("old")

    class Boom:
        def to_file(self, *a, **k):
            raise OSError("disk full")

    with pytest.raises(OSError):
        auth_mod._save(Boom(), dest, None)
    assert dest.read_text() == "old"
    assert sorted(p.name for p in dest.parent.iterdir()) == [dest.name]
