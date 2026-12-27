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


@pytest.mark.parametrize(
    ("action", "version_field", "version", "expected_sites"),
    [
        pytest.param(
            "aquasecurity/trivy-action",
            ("with", "version"),
            "v0.77.0",
            [
                ("docker-build.yml", "build", "Run Trivy vulnerability scanner"),
                ("release.yml", "build-and-push", "Run Trivy vulnerability scanner"),
                ("security-scan.yml", "trivy", "Run Trivy (table output for logs)"),
                (
                    "security-scan.yml",
                    "trivy",
                    "Run Trivy vulnerability scanner (SARIF)",
                ),
                ("test.yml", "security-scan", "Run Trivy filesystem scanner"),
            ],
            id="trivy",
        ),
        pytest.param(
            "gitleaks/gitleaks-action",
            ("env", "GITLEAKS_VERSION"),
            "8.30.1",
            [("security-scan.yml", "gitleaks", "Run Gitleaks")],
            id="gitleaks",
        ),
    ],
)
def test_workflow_scanner_versions(action, version_field, version, expected_sites):
    section, key = version_field
    sites = []
    versions = {}
    for path in (ROOT / ".github/workflows").iterdir():
        if path.suffix not in {".yml", ".yaml"}:
            continue
        workflow = yaml.safe_load(path.read_text(encoding="utf-8"))
        for job, config in workflow["jobs"].items():
            for step in config.get("steps", []):
                if step.get("uses", "").partition("@")[0] == action:
                    site = (path.name, job, step.get("name", ""))
                    sites.append(site)
                    versions[site] = step.get(section, {}).get(key)

    assert sorted(sites) == expected_sites
    assert versions == dict.fromkeys(expected_sites, version)
