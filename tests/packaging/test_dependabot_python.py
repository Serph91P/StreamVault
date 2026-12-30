"""Keep the canonical Python project under a single Dependabot updater."""

import tomllib
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]


def test_root_python_project_uses_only_the_native_uv_updater() -> None:
    config = yaml.safe_load(
        (ROOT / ".github/dependabot.yml").read_text(encoding="utf-8")
    )
    root_python_updates = [
        (entry["package-ecosystem"], entry.get("target-branch"))
        for entry in config["updates"]
        if entry["package-ecosystem"] in {"pip", "uv"}
        and "/" in entry.get("directories", [entry.get("directory")])
    ]
    assert root_python_updates == [("uv", "develop")]

    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    lock = tomllib.loads((ROOT / "uv.lock").read_text(encoding="utf-8"))
    locked_names = {package["name"] for package in lock["package"]}
    assert project["project"]["name"] in locked_names
