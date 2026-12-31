"""Adapt public auto-dev tags to PEP 440 for Python package builds."""

import re

from setuptools import setup
from setuptools_scm import Version


class StreamVaultVersion(Version):
    def __init__(self, version: str) -> None:
        if re.fullmatch(r"v?[0-9]+\.[0-9]+\.[0-9]+-auto-dev", version):
            # no-guess-dev uses the commit distance in place of .dev0.
            version = version.removesuffix("-auto-dev") + ".dev0"
        super().__init__(version)


setup(
    use_scm_version={
        "version_cls": StreamVaultVersion,
        "version_scheme": "no-guess-dev",
        "local_scheme": "no-local-version",
        "fallback_version": "0.0.0.dev0",
    }
)
