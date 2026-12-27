"""Tooling lock coverage is separate from the production pip-audit export."""

from pathlib import Path
import tomllib

from packaging.version import Version


ROOT = Path(__file__).resolve().parents[2]


def test_tooling_lock_excludes_fixed_advisory_ranges():
    # Includes the December 2026 filelock and virtualenv security releases.
    packages = tomllib.loads((ROOT / "uv.lock").read_text())["package"]
    versions = [
        package["version"] for package in packages if package["name"] == "filelock"
    ]
    assert versions
    assert all(Version(version) >= Version("4.3.0") for version in versions)
    minimum_tooling_fixes = {"virtualenv": "21.14.13", "msgpack": "1.2.3"}
    for name, minimum in minimum_tooling_fixes.items():
        selected = [
            package["version"] for package in packages if package["name"] == name
        ]
        assert selected and all(
            Version(version) >= Version(minimum) for version in selected
        )
    production = {
        line.split("==", 1)[0].strip().lower()
        for line in (ROOT / "requirements.txt").read_text().splitlines()
        if line and not line.startswith(("#", " "))
    }
    assert not {"filelock", "virtualenv", "python-discovery", "pre-commit"} & production


def test_security_workflow_audits_locked_tooling_without_waivers():
    workflow = (ROOT / ".github/workflows/security-scan.yml").read_text()
    assert "uv export --locked --all-groups --no-emit-project --no-hashes" in workflow
    assert "uv run --locked --group security pip-audit" in workflow
    assert "-r all-group-requirements.txt" in workflow
    assert "pip-audit-all-groups-results.json" in workflow


def test_pillow_is_absent_from_all_locked_dependency_groups():
    packages = tomllib.loads((ROOT / "uv.lock").read_text())["package"]
    assert "pillow" not in {package["name"] for package in packages}
