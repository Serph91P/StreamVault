import os
from pathlib import Path
import re
import subprocess

import pytest
import yaml


REPO_ROOT = Path(__file__).resolve().parents[1]
PR_RUNTIME_BUILD_STEP = (
    ".github/workflows/docker-build.yml",
    "build",
    "Build Docker image (validation only)",
)
PR_FINAL_BUILD_STEP = (
    ".github/workflows/docker-build.yml",
    "build",
    "Build final Docker stage (validation only)",
)
VALIDATION_BUILD_STEPS = [
    PR_RUNTIME_BUILD_STEP,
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


def validation_cache_import(
    cache_from: str, event: str, attempt: str, *, cold: bool = False
) -> str:
    if "${{" not in cache_from:
        return cache_from
    # Evaluate only the supported guard shape, reading the literals from YAML.
    guard = re.fullmatch(
        r"\$\{\{\s*\(github\.event_name != '([^']*)' \|\| github\.run_attempt == '([^']*)'\)"
        r" && (?:'([^']+)'|\(matrix\.cache == 'cold' && "
        r"format\('([^']+)', github\.run_id\) \|\| '([^']+)'\))"
        r" \|\| '([^']*)'\s*\}\}",
        cache_from,
    )
    assert guard is not None, f"unexpected cache import expression: {cache_from!r}"
    excluded_event, first_attempt, plain, cold_scope, warm_scope, disabled = (
        guard.groups()
    )
    if event == excluded_event and attempt != first_attempt:
        return disabled
    if cold:
        assert cold_scope is not None, "expected an isolated cold import"
        return cold_scope.format("12345")
    return plain or warm_scope


@pytest.mark.parametrize(
    ("workflow_path", "job_name", "step_name"),
    [*VALIDATION_BUILD_STEPS, PR_FINAL_BUILD_STEP],
    ids=["pr-runtime", "integration-runtime", "pr-final"],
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


def pr_docker_build():
    workflow = yaml.safe_load(
        (REPO_ROOT / ".github/workflows/docker-build.yml").read_text(encoding="utf-8")
    )
    return workflow["jobs"]["build"]


@pytest.mark.parametrize("build_step", [PR_RUNTIME_BUILD_STEP, PR_FINAL_BUILD_STEP])
def test_pr_docker_cache_matrix_is_read_only_and_uses_fresh_builders(build_step):
    job = pr_docker_build()
    assert job["strategy"]["matrix"]["cache"] == (
        "${{ contains(github.event.pull_request.labels.*.name, 'area:docker') "
        '&& fromJSON(\'["warm","cold"]\') || fromJSON(\'["warm"]\') }}'
    )
    assert job["strategy"]["fail-fast"] is False
    assert job["needs"] == ["test"]
    inputs = build_inputs(*build_step)
    builder_id = (
        "final-builder" if build_step == PR_FINAL_BUILD_STEP else "runtime-builder"
    )
    assert inputs["builder"] == f"${{{{ steps.{builder_id}.outputs.name }}}}"
    builders = {
        step["id"]
        for step in job["steps"]
        if step.get("uses", "").startswith("docker/setup-buildx-action@")
    }
    assert builders == {"runtime-builder", "final-builder"}
    assert inputs["load"] is True
    assert inputs["push"] is False
    assert "cache-to" not in inputs
    assert validation_cache_import(
        inputs["cache-from"], "pull_request", "1", cold=True
    ) == ("type=gha,scope=pr-cold-12345")
    assert (
        validation_cache_import(inputs["cache-from"], "pull_request", "2", cold=True)
        == ""
    )


def test_pr_docker_build_only_caches_npm_downloads_and_always_builds_frontend():
    job = pr_docker_build()
    steps = job["steps"]
    setup = next(
        step for step in steps if step.get("uses", "").startswith("actions/setup-node@")
    )
    frontend = next(step for step in steps if step.get("name") == "Build Frontend")
    buildx = next(
        step
        for step in steps
        if step.get("uses", "").startswith("docker/setup-buildx-action@")
    )
    docker = next(
        step
        for step in steps
        if step.get("name") == "Build Docker image (validation only)"
    )

    assert setup["with"]["cache"] == "npm"
    assert setup["with"]["cache-dependency-path"] == "app/frontend/package-lock.json"
    assert "if" not in frontend, "an npm cache hit must not skip the frontend build"
    assert not any(step.get("uses", "").startswith("actions/cache") for step in steps)
    assert (
        steps.index(setup)
        < steps.index(frontend)
        < steps.index(buildx)
        < steps.index(docker)
    )
    assert not job.get("continue-on-error", False)
    assert not frontend.get("continue-on-error", False)
    assert "if" not in buildx and "if" not in docker, (
        "Docker must use the default success gate"
    )


@pytest.mark.parametrize(
    ("seed_dist", "failure", "exit_code"),
    [
        (False, "", 0),
        (True, "", 0),
        (True, "ci", 71),
        (True, "cleanup", 72),
        (True, "build", 73),
    ],
    ids=["empty-dist", "stale-dist", "install-fails", "cleanup-fails", "build-fails"],
)
def test_pr_frontend_shell_replaces_dist_or_fails_closed(
    tmp_path, seed_dist, failure, exit_code
):
    step = next(
        step
        for step in pr_docker_build()["steps"]
        if step.get("name") == "Build Frontend"
    )
    assert step["working-directory"] == "app/frontend"
    assert step.get("shell", "bash") == "bash"
    frontend = tmp_path / step["working-directory"]
    frontend.mkdir(parents=True)
    stale = frontend / "dist/stale.txt"
    if seed_dist:
        stale.parent.mkdir()
        stale.write_text("old output")

    # Stand in for network/build work and inject failures into the actual workflow shell.
    npm = tmp_path / "npm"
    npm.write_text(
        """#!/bin/bash -e
case "$*" in
  ci) test "$FAILURE" != ci || exit 71; touch .installed ;;
  'run build') test -f .installed; test "$FAILURE" != build || exit 73
               mkdir -p dist; printf 'checkout output' > dist/fresh.txt ;;
  *) exit 99 ;;
esac
"""
    )
    npm.chmod(0o755)
    rm = tmp_path / "rm"
    rm.write_text(
        '#!/bin/bash\nif [[ $FAILURE == cleanup ]]; then exit 72; fi\nexec /bin/rm "$@"\n'
    )
    rm.chmod(0o755)

    result = subprocess.run(
        ["bash", "-e", "-c", step["run"]],
        cwd=frontend,
        env={"PATH": f"{tmp_path}:{os.defpath}", "FAILURE": failure},
        capture_output=True,
        text=True,
    )
    assert result.returncode == exit_code, result.stdout + result.stderr
    fresh = frontend / "dist/fresh.txt"
    if exit_code == 0:
        assert fresh.read_text() == "checkout output"
        assert not stale.exists()
    else:
        assert not fresh.exists()
