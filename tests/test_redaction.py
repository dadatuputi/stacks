"""Audible's error text names the account ("customer [A3...]"); every path
that shows that text masks the id, not just the license request."""

import sys

import pytest

from stacks import api, auth as auth_mod, catalog, cli, doctor, interactive, ui

CID = "A1B2C3D4E5F6G7"
MSG = f"Forbidden: customer [{CID}] could not be authenticated"


def _raise(*a, **k):
    raise RuntimeError(MSG)


def test_probe_groups_error(stacks_home):
    class Client:
        get = staticmethod(_raise)

    with pytest.raises(api.ApiError) as e:
        api.probe_groups(Client(), ["series"])
    assert CID not in str(e.value) and "customer [customer]" in str(e.value)


def test_doctor_online_check():
    class Session:
        __enter__ = _raise

        def __exit__(self, *a):
            return False

    c = doctor.check_online(Session)
    assert c.status == "fail" and CID not in c.detail and "[customer]" in c.detail


def test_login_error(monkeypatch):
    class _Ask:
        def __init__(self, v):
            self.v = v

        def ask(self):
            return self.v

    monkeypatch.setattr(auth_mod.questionary, "text", lambda *a, **k: _Ask("me@example.com"))
    monkeypatch.setattr(auth_mod.questionary, "confirm", lambda *a, **k: _Ask(False))
    monkeypatch.setattr(auth_mod.getpass, "getpass", lambda prompt="": "pw")
    monkeypatch.setattr(auth_mod.audible.Authenticator, "from_login", classmethod(_raise))
    with ui.console.capture(), auth_mod.console.capture(), pytest.raises(auth_mod.AuthError) as e:
        auth_mod.login("p", locale="us")
    assert CID not in str(e.value) and "[customer]" in str(e.value)


def test_deregister_failure_note(home, monkeypatch):
    from stacks import config

    config.auth_file("p").write_text("{}")

    class Auth:
        deregister_device = staticmethod(_raise)

    monkeypatch.setattr(auth_mod, "load", lambda profile: Auth())
    removed, note = auth_mod.logout("p")
    assert not removed and CID not in note and "[customer]" in note


def test_cli_unexpected_error(monkeypatch):
    monkeypatch.setattr(catalog, "load_cached_items", _raise)
    monkeypatch.setattr(sys, "argv", ["stacks", "library", "list"])
    with ui.console.capture() as cap, pytest.raises(SystemExit):
        cli.main()
    out = cap.get()
    assert CID not in out and "[customer]" in out


def test_menu_unexpected_error(monkeypatch):
    monkeypatch.setattr(interactive, "banner", lambda: None)
    monkeypatch.setattr(interactive.console, "clear", lambda: None)
    monkeypatch.setattr(auth_mod, "status", lambda profile: {"signed_in": True, "name": "n", "locale": "us"})
    picks = iter(["sync", "exit"])
    monkeypatch.setattr(interactive, "_key_select", lambda *a, **k: next(picks))
    monkeypatch.setattr(interactive, "_menu_sync", _raise)
    with ui.console.capture() as cap:
        interactive.run("default")
    out = cap.get()
    assert CID not in out and "[customer]" in out
