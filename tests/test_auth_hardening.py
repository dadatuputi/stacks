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
