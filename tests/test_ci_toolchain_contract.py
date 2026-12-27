"""Guard the uv bootstrap and keep coverage upload separate from required gates."""

from pathlib import Path
import re

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize(
    "path",
    [
        ".github/workflows/docker-build.yml",
        ".github/workflows/release.yml",
        ".github/workflows/security-scan.yml",
        ".github/workflows/test.yml",
        "docker/Dockerfile",
    ],
)
def test_uv_bootstraps_share_the_validated_version(path):
    pins = re.findall(
        r"\bpip install (?:--no-cache-dir )?uv([^\s]*)",
        (ROOT / path).read_text(encoding="utf-8"),
    )
    assert pins
    assert set(pins) == {"==0.14.0"}


def test_codecov_is_pinned_and_remains_optional():
    workflow = yaml.safe_load(
        (ROOT / ".github/workflows/test.yml").read_text(encoding="utf-8")
    )
    upload = next(
        step
        for step in workflow["jobs"]["backend-tests"]["steps"]
        if step.get("uses", "").startswith("codecov/codecov-action@")
    )
    assert upload["uses"] == (
        "codecov/codecov-action@84b928902c8a96b3233d9019a0c1384c2a593d32"
    )
    assert upload["if"] == "always() && hashFiles('coverage.xml') != ''"
    assert upload["continue-on-error"] is True
    assert upload["with"]["files"] == "./coverage.xml"
    assert upload["with"]["token"] == "${{ secrets.CODECOV_TOKEN }}"
