"""Guard the uv bootstrap and keep coverage upload separate from required gates."""

import os
from pathlib import Path
import re
import subprocess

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


@pytest.fixture
def hadolint_steps():
    workflow = yaml.safe_load(
        (ROOT / ".github/workflows/security-scan.yml").read_text(encoding="utf-8")
    )
    steps = workflow["jobs"]["hadolint"]["steps"]
    return tuple(
        next(step for step in steps if step.get("name") == name)
        for name in ("Lint Dockerfile", "Upload Hadolint SARIF")
    )


def test_hadolint_cli_pin_and_sarif_gate(hadolint_steps):
    lint, upload = hadolint_steps
    assert "run" in lint and "uses" not in lint
    assert lint.get("continue-on-error", False) is False
    assert "https://github.com/hadolint/hadolint/releases/download/v2.18.0/hadolint-linux-x86_64" in lint["run"]
    assert "5b4c1223c8490760ac79cc6993233a265c6f939ebd76c6abe86b4780b4753c68" in lint["run"]
    assert "--proto '=https' --proto-redir '=https'" in lint["run"]
    assert "--format sarif --failure-threshold error docker/Dockerfile" in lint["run"]
    assert upload["if"] == "always()"
    assert upload["continue-on-error"] is True
    assert upload["with"]["category"] == "hadolint"
    assert upload["with"]["sarif_file"] == f"${{{{ steps.{lint['id']}.outputs.sarif_file }}}}"


@pytest.mark.parametrize("download_exit", [22, 0], ids=["download-error", "bad-digest"])
def test_hadolint_does_not_run_or_write_sarif_on_invalid_download(
    hadolint_steps, tmp_path, download_exit
):
    lint, _ = hadolint_steps
    assert "run" in lint
    runner_temp = tmp_path / "runner"
    runner_temp.mkdir()
    output = tmp_path / "step-output"
    output.touch()
    curl = tmp_path / "curl"
    curl.write_text(
        "#!/bin/bash\n"
        'while [[ "$1" != --output && $# -gt 0 ]]; do shift; done\n'
        'printf "#!/bin/sh\\nexit 99\\n" > "${2:?missing output}"\n'
        f"exit {download_exit}\n",
        encoding="utf-8",
    )
    curl.chmod(0o700)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    foreign_sarif = workspace / "hadolint-results.sarif"
    foreign_sarif.write_text("unrelated report", encoding="utf-8")

    result = subprocess.run(
        ["bash", "--noprofile", "--norc", "-eo", "pipefail", "-c", lint["run"]],
        cwd=workspace,
        env={
            "PATH": f"{tmp_path}{os.pathsep}{os.defpath}",
            "RUNNER_TEMP": str(runner_temp),
            "GITHUB_OUTPUT": str(output),
        },
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == (download_exit or 1), result.stderr
    (downloaded,) = [path for path in runner_temp.rglob("*") if path.is_file()]
    assert downloaded.stat().st_mode & 0o111 == 0
    report = Path(output.read_text(encoding="utf-8").removeprefix("sarif_file=").strip())
    assert report.is_relative_to(runner_temp)
    assert report.name == "hadolint-results.sarif"
    assert not report.exists()
    assert foreign_sarif.read_text(encoding="utf-8") == "unrelated report"
