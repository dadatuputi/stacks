"""Tests for auth.py: login, import, saved-file permissions and passwords."""

import os
import stat

import pytest

from stacks import auth as auth_mod, config


def test_logout_keeps_file_when_it_cannot_be_opened(tmp_path, monkeypatch):
    monkeypatch.setenv("STACKS_HOME", str(tmp_path / "h"))
    config.auth_file("p").write_text("{}")
    monkeypatch.setattr(auth_mod, "load", lambda profile: (_ for _ in ()).throw(ValueError("bad password")))
    removed, note = auth_mod.logout("p")
    assert removed is False and "kept it" in note
    assert config.auth_file("p").exists()
    monkeypatch.setattr(auth_mod, "load", lambda profile: (_ for _ in ()).throw(OSError("truncated file")))
    assert auth_mod.logout("p")[0] is False  # any unreadable file is kept, not just a bad password
    removed, _ = auth_mod.logout("p", deregister=False)
    assert removed and not config.auth_file("p").exists()


def test_wrong_import_password_is_a_clean_autherror(home, tmp_path, monkeypatch):
    src = tmp_path / "auth.txt"
    src.write_text("{}")

    def from_file(cls, path, password=None):
        raise ValueError(f"decrypt failed with {password}")

    monkeypatch.setattr(auth_mod.audible.Authenticator, "from_file", classmethod(from_file))
    monkeypatch.setattr(auth_mod.getpass, "getpass", lambda prompt="": "hunter2")
    with pytest.raises(auth_mod.AuthError) as ei:
        auth_mod.import_file(src, "p")
    assert "hunter2" not in str(ei.value) and ei.value.__cause__ is None and ei.value.__suppress_context__

    config.auth_file("p").write_text("{}")
    with pytest.raises(auth_mod.AuthError) as ei:
        auth_mod.load("p")
    assert "hunter2" not in str(ei.value)


def test_saved_auth_file_is_owner_only(home):
    written = {}

    class FakeAuth:
        def to_file(self, dest, password=None, encryption=False):
            dest.write_text("{}")
            written["encryption"] = encryption

    dest = config.auth_file("p")
    auth_mod._save(FakeAuth(), dest, None)
    assert stat.S_IMODE(os.stat(dest).st_mode) == 0o600
    assert written["encryption"] is False


def test_login_refuses_to_replace_an_existing_login(home):
    config.auth_file("p").write_text("{}")
    with pytest.raises(auth_mod.AuthError, match="logout"):
        auth_mod.login("p", locale="us")


@pytest.mark.parametrize("pw, wanted, expected", [("s3cret", True, "s3cret"), (None, False, None), ("", False, None)])
def test_check_file_password_ok(pw, wanted, expected):
    assert auth_mod.check_file_password(pw, wanted) == expected


@pytest.mark.parametrize("pw", [None, ""])
def test_check_file_password_refuses_cancel_and_empty(pw):
    with pytest.raises(auth_mod.AuthError):
        auth_mod.check_file_password(pw, True)


def test_choose_file_password_reasks_then_gives_up(monkeypatch, capsys):
    # an empty entry is refused before any confirmation is asked for:
    # three entries (empty, pw, confirmation), one confirmation prompt
    answers = iter(["", "pw", "pw"])
    monkeypatch.setattr(auth_mod.getpass, "getpass", lambda prompt="": next(answers))
    assert auth_mod.choose_file_password() == "pw"
    out = capsys.readouterr().out
    assert out.count("Type it again") == 1 and out.index("empty password") < out.index("Type it again")
    monkeypatch.setattr(auth_mod.getpass, "getpass", lambda prompt="": "")
    with pytest.raises(auth_mod.AuthError):
        auth_mod.choose_file_password(attempts=2)


def test_import_refuses_empty_password(home, tmp_path, monkeypatch):
    src = tmp_path / "auth.txt"
    src.write_text("{}")
    monkeypatch.setattr(auth_mod.audible.Authenticator, "from_file", classmethod(lambda cls, *a, **k: object()))
    with pytest.raises(auth_mod.AuthError, match="empty password"):
        auth_mod.import_file(src, "p", dest_password="")
    assert not config.auth_file("p").exists()


def test_status_reports_a_locked_file_distinctly(home, monkeypatch):
    config.auth_file("p").write_text("{}")

    def bad_load(profile):
        raise ValueError("wrong password")

    monkeypatch.setattr(auth_mod, "load", bad_load)
    s = auth_mod.status("p")
    assert s["signed_in"] is False and s["locked"] is True


def test_auth_file_is_created_private(tmp_path, monkeypatch):
    monkeypatch.setenv("STACKS_HOME", str(tmp_path / "h"))
    modes = []

    class FakeAuth:
        def to_file(self, dest, password=None, encryption=False):
            dest.write_text("{}")
            modes.append(stat.S_IMODE(os.stat(dest).st_mode))

    auth_mod._save(FakeAuth(), config.auth_file("p"), None)
    assert modes == [0o600]  # private at creation, not only after chmod


def test_import_refuses_to_replace_existing_login(tmp_path, monkeypatch):
    monkeypatch.setenv("STACKS_HOME", str(tmp_path / "h"))
    config.auth_file("p").write_text("{}")
    src = tmp_path / "auth.txt"
    src.write_text("{}")
    with pytest.raises(auth_mod.AuthError, match="logout"):
        auth_mod.import_file(src, "p")


def test_choose_file_password_requires_matching_entries(monkeypatch):
    answers = iter(["one", "two", "pw", "pw"])  # a mismatch is asked again
    monkeypatch.setattr(auth_mod.getpass, "getpass", lambda prompt="": next(answers))
    assert auth_mod.choose_file_password() == "pw"


class _DeregAuth:
    def __init__(self, fail=False):
        self.fail, self.calls = fail, []

    def deregister_device(self, deregister_all=False):
        self.calls.append(deregister_all)
        if self.fail:
            raise RuntimeError("HTTP 500 from api.amazon.com")


def test_deregister_all_declined_changes_nothing(home, monkeypatch):
    from typer.testing import CliRunner

    from stacks import cli

    config.auth_file("default").write_text("{}")
    monkeypatch.setattr(auth_mod, "load", lambda profile: pytest.fail("loaded the login after a No"))
    r = CliRunner().invoke(cli.app, ["auth", "deregister-all"], input="n\n")
    assert r.exit_code == 0
    assert config.auth_file("default").exists()


def test_deregister_all_failure_keeps_the_auth_file(home, monkeypatch):
    from typer.testing import CliRunner

    from stacks import cli

    config.auth_file("default").write_text("{}")
    fake = _DeregAuth(fail=True)
    monkeypatch.setattr(auth_mod, "load", lambda profile: fake)
    with pytest.raises(auth_mod.AuthError, match="kept the auth file"):
        auth_mod.deregister_all("default")
    assert config.auth_file("default").exists() and fake.calls == [True]
    r = CliRunner().invoke(cli.app, ["auth", "deregister-all"], input="y\n")
    assert r.exit_code == 1 and "kept the auth file" in " ".join(r.output.split())
    assert config.auth_file("default").exists()


def test_deregister_all_success_removes_the_auth_file(home, monkeypatch):
    config.auth_file("default").write_text("{}")
    fake = _DeregAuth()
    monkeypatch.setattr(auth_mod, "load", lambda profile: fake)
    assert "deregistered all devices" in auth_mod.deregister_all("default")
    assert fake.calls == [True] and not config.auth_file("default").exists()
