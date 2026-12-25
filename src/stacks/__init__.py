"""stacks — download, decrypt, enrich, and organize your Audible library."""

from importlib.metadata import PackageNotFoundError, version

try:
    # Set at build time from git tags (setuptools-scm); see pyproject.toml.
    __version__ = version("stacks-cli")
except PackageNotFoundError:  # imported from a source tree that isn't installed
    __version__ = "0.0.0+unknown"
