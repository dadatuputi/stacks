import os
import tempfile
from pathlib import Path

import keyring
import platformdirs
import pytest
from keyring.backends import fail

from stacks import api, config

pytest_plugins = ["pytester"]

# Tests that can't run on some platform. Every reason starts with
# PLATFORM_SKIP: CI's `platform-folders` job (.github/workflows/ci.yml,
# "migration on windows-latest" / "migration on macos-26-intel") allows
# skips with that prefix on Windows and fails on any other; on macOS, and
# in the Linux `test` job, it allows none.
PLATFORM_SKIP = "platform:"


def _can_symlink() -> bool:
    """Windows creates symlinks only with a privilege (admin or Developer Mode)."""
    with tempfile.TemporaryDirectory() as d:
        try:
            os.symlink(d, os.path.join(d, "link"), target_is_directory=True)
        except (OSError, NotImplementedError):
            return False
    return True


#: chmod on Windows sets only the read-only flag; stat reports 0o777/0o666.
posix_modes = pytest.mark.skipif(
    os.name == "nt", reason=f"{PLATFORM_SKIP} Windows has no POSIX permission bits to check"
)
#: Ownership checks need uids; Windows has none (``os.getuid`` is missing).
posix_uids = pytest.mark.skipif(not hasattr(os, "getuid"), reason=f"{PLATFORM_SKIP} no uids on Windows")
needs_symlinks = pytest.mark.skipif(
    not _can_symlink(), reason=f"{PLATFORM_SKIP} can't create symlinks here (Windows without the privilege)"
)


@pytest.fixture(autouse=True)
def _isolated_home(tmp_path, monkeypatch):
    """No test may read or write the real ~/.stacks or home folder:
    STACKS_HOME, HOME, USERPROFILE and ``config.legacy_home`` point into
    the test's tmp_path. A test that needs
    another STACKS_HOME sets its own over this one."""
    monkeypatch.setenv("STACKS_HOME", str(tmp_path / "h"))
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    # Windows' Path.home() reads USERPROFILE, not HOME; and ~/.stacks is
    # pinned directly too, so no platform's home lookup can reach the real one.
    monkeypatch.setenv("USERPROFILE", str(tmp_path / "home"))
    monkeypatch.setattr(config, "legacy_home", lambda: tmp_path / "home" / ".stacks")
    monkeypatch.delenv("STACKS_DEBUG", raising=False)
    return tmp_path / "h"


@pytest.fixture(autouse=True)
def _isolated_platform_dirs(tmp_path, monkeypatch):
    """Without STACKS_HOME, stacks uses platformdirs' config and cache
    folders. Point them into tmp_path too, whatever XDG_* says, and forget
    the previous test's migration."""
    import platformdirs

    monkeypatch.setattr(platformdirs, "user_config_path", lambda *a, **k: tmp_path / "home" / "cfg" / "stacks")
    monkeypatch.setattr(platformdirs, "user_cache_path", lambda *a, **k: tmp_path / "home" / "cache" / "stacks")
    monkeypatch.setattr(config, "_resolved", {})
    monkeypatch.setattr(config, "_pending", [])


def outside(tmp_path: Path) -> list[str]:
    """The home, ``~/.stacks`` and platformdirs paths that are not inside
    ``tmp_path``, with where they point."""
    paths = {
        "Path.home()": Path.home(),
        "config.legacy_home()": config.legacy_home(),
        "platformdirs config": platformdirs.user_config_path(config.APP_NAME, appauthor=False),
        "platformdirs cache": platformdirs.user_cache_path(config.APP_NAME, appauthor=False),
    }
    root = tmp_path.resolve()
    return [f"{name} = {p}" for name, p in paths.items() if not p.resolve().is_relative_to(root)]


@pytest.fixture(autouse=True)
def _still_isolated(tmp_path, _isolated_home, _isolated_platform_dirs):
    """Fail a test that undid the isolation above (``monkeypatch.undo()``
    undoes conftest's patches too): from then on it could have moved the
    real ~/.stacks or written into the real config folder. Checked after
    the test, before the isolation's own teardown."""
    yield
    if leaks := outside(tmp_path):
        pytest.fail("this test reached outside tmp_path: " + "; ".join(leaks), pytrace=False)


@pytest.fixture(autouse=True)
def _no_real_keyring():
    """No test may reach the machine's real credential store: every test
    starts with keyring's no-backend backend, which raises on any call. A
    test that needs a working keyring installs ``MemoryKeyring``."""
    keyring.set_keyring(fail.Keyring())


@pytest.fixture
def home(_isolated_home):
    """The test's STACKS_HOME folder (not created until stacks writes to it)."""
    return _isolated_home


@pytest.fixture
def stacks_home(home, monkeypatch):
    """``home``, with the API's retry back-off made instant."""
    monkeypatch.setattr(api.time, "sleep", lambda s: None)
    return home


@pytest.fixture(autouse=True)
def _reset_active_profile():
    """The active profile is process-wide (set from --profile); keep one
    test's choice from leaking into the next."""
    config.set_profile("default")
    yield
    config.set_profile("default")


def png_bytes(width: int, shade: int = 0) -> bytes:
    """A real width x width greyscale PNG. ``shade`` tells two covers of
    the same size apart."""
    from io import BytesIO

    from PIL import Image

    buf = BytesIO()
    Image.new("L", (width, width), shade).save(buf, "PNG")
    return buf.getvalue()


@pytest.fixture
def png():
    return png_bytes
