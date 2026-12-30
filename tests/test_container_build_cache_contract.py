import re
from pathlib import Path

import pytest
import yaml


REPO_ROOT = Path(__file__).resolve().parents[1]
VALIDATION_BUILD_STEPS = [
    (
        ".github/workflows/docker-build.yml",
        "build",
        "Build Docker image (validation only)",
    ),
    (".github/workflows/test.yml", "integration-tests", "Build Docker image"),
]
RELEASE_BUILD_STEP = (
    ".github/workflows/release.yml",
    "build-and-push",
    "Build Docker image",
)


def build_inputs(workflow_path: str, job_name: str, step_name: str):
    workflow = yaml.safe_load((REPO_ROOT / workflow_path).read_text(encoding="utf-8"))
    steps = workflow["jobs"][job_name]["steps"]
    matches = [step for step in steps if step.get("name") == step_name]

    assert len(matches) == 1, f"expected exactly one step named {step_name!r}"
    return matches[0]["with"]


@pytest.mark.parametrize(
    ("workflow_path", "job_name", "step_name"),
    [*VALIDATION_BUILD_STEPS, RELEASE_BUILD_STEP],
)
def test_container_build_cache_bypasses_base_and_runtime_layers(
    workflow_path: str, job_name: str, step_name: str
):
    cache_settings = build_inputs(workflow_path, job_name, step_name)
    if job_name == "build-and-push":
        assert cache_settings["cache-from"] == "type=gha"
        assert cache_settings["cache-to"] == (
            "${{ github.event_name == 'push' && "
            "(github.ref == 'refs/heads/main' || github.ref == 'refs/heads/develop') "
            "&& 'type=gha,mode=min' || '' }}"
        )
    else:
        assert "cache-to" not in cache_settings
    assert cache_settings["no-cache-filters"] == "base,runtime"


def validation_cache_import(cache_from: str, event: str, attempt: str) -> str:
    if "${{" not in cache_from:
        return cache_from
    # Evaluate only the supported guard shape, reading the literals from YAML.
    guard = re.fullmatch(
        r"\$\{\{\s*\(github\.event_name != '([^']*)' \|\| github\.run_attempt == '([^']*)'\)"
        r" && '([^']+)' \|\| '([^']*)'\s*\}\}",
        cache_from,
    )
    assert guard is not None, f"unexpected cache import expression: {cache_from!r}"
    excluded_event, first_attempt, enabled, disabled = guard.groups()
    return enabled if event != excluded_event or attempt == first_attempt else disabled


@pytest.mark.parametrize(
    ("workflow_path", "job_name", "step_name"), VALIDATION_BUILD_STEPS
)
@pytest.mark.parametrize(
    ("event", "attempt", "expected"),
    [
        ("pull_request", "1", "type=gha"),
        ("pull_request", "2", ""),
        ("pull_request", "10", ""),
        ("push", "1", "type=gha"),
        ("push", "2", "type=gha"),
    ],
)
def test_validation_cache_import_only_disabled_on_pr_reruns(
    workflow_path: str,
    job_name: str,
    step_name: str,
    event: str,
    attempt: str,
    expected: str,
):
    cache_from = build_inputs(workflow_path, job_name, step_name)["cache-from"]
    assert validation_cache_import(cache_from, event, attempt) == expected
