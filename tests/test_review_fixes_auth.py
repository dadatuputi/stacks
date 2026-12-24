import os
import stat
import types

import httpx
import pytest

from stacks import api, auth as auth_mod, config


@pytest.fixture
def home(tmp_path, monkeypatch):
    h = tmp_path / "stackshome"
    monkeypatch.setenv("STACKS_HOME", str(h))
    return h


def test_home_dir_is_owner_only(home):
    config.home_dir()
    assert stat.S_IMODE(os.stat(home).st_mode) == 0o700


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


def test_pdf_cookies_only_go_to_audible(tmp_path, monkeypatch):
    seen = []

    def handler(request):
        seen.append((request.url.host, request.headers.get("cookie")))
        if request.url.host.endswith("audible.com"):
            return httpx.Response(403)
        return httpx.Response(200, content=b"%PDF-1.4 fake")

    real_client = httpx.Client
    monkeypatch.setattr(api.httpx, "Client", lambda **kw: real_client(transport=httpx.MockTransport(handler), **kw))
    auth = types.SimpleNamespace(locale=types.SimpleNamespace(domain="com"), website_cookies={"session-token": '"abc"'})
    ok, how = api.fetch_companion_pdf(
        auth, {"asin": "B000000001", "pdf_url": "https://cdn.example.net/b1.pdf"}, tmp_path / "b1.pdf"
    )

    assert ok, how
    assert seen[0] == ("www.audible.com", "session-token=abc")
    assert seen[1] == ("cdn.example.net", None)
