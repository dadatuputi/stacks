import pytest

from stacks import config


@pytest.fixture(autouse=True)
def _reset_active_profile():
    """The active profile is process-wide (set from --profile); keep one
    test's choice from leaking into the next."""
    config.set_profile("default")
    yield
    config.set_profile("default")
