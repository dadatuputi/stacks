import pytest

from stacks import config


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
