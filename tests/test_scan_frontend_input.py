import subprocess
from pathlib import Path

import pytest
import yaml

WORKFLOW = Path(__file__).resolve().parents[1] / ".github/workflows/security-scan.yml"


@pytest.fixture
def scan_job():
    return yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))["jobs"]["trivy"]


def test_scan_image_always_rebuilds_frontend(scan_job):
    steps = scan_job["steps"]
    build = next(step for step in steps if step.get("name") == "Build Frontend")
    image = next(step for step in steps if step.get("id") == "docker-build")
    assert "if" not in build, "frontend build must not be skipped on a cache hit"
    assert steps.index(build) < steps.index(image)
    assert build["working-directory"] == "app/frontend"
    assert not scan_job.get("continue-on-error")
    assert not build.get("continue-on-error")
    assert "if" not in image  # The runner must require success of preceding steps.
    assert not any(
        step.get("uses", "").split("@")[0]
        in {"actions/cache", "actions/cache/restore", "actions/cache/save"}
        for step in steps
    )
    setup_node = next(
        step for step in steps if step.get("uses", "").startswith("actions/setup-node@")
    )
    assert setup_node["with"]["cache"] == "npm"
    assert (
        setup_node["with"]["cache-dependency-path"] == "app/frontend/package-lock.json"
    )


@pytest.mark.parametrize(
    ("failure", "expected"),
    [
        ("install", ["install"]),
        ("cleanup", ["install", "cleanup"]),
        ("build", ["install", "cleanup", "build"]),
        ("", ["install", "cleanup", "build"]),
    ],
    ids=["install", "cleanup", "build", "success"],
)
def test_scan_frontend_shell_stops_on_failure(scan_job, tmp_path, failure, expected):
    build = next(
        step for step in scan_job["steps"] if step.get("name") == "Build Frontend"
    )
    stale = tmp_path / "dist/stale.txt"
    stale.parent.mkdir()
    stale.write_text("old output")
    # Run the real YAML block with the runner's default bash -e; inject failures
    # at command boundaries without network access or running Docker.
    commands = """
npm() {
    case "$*" in
        ci) echo install; [[ "$FAILURE" != install ]] ;;
        'run build') echo build; [[ "$FAILURE" != build ]] ;;
        *) return 99 ;;
    esac
}
rm() {
    echo cleanup
    if [[ "$FAILURE" == cleanup ]]; then return 42; fi
    command rm "$@"
}
"""
    script = tmp_path / "build.sh"
    script.write_text(commands + build["run"])
    result = subprocess.run(
        ["bash", "-e", str(script)],
        cwd=tmp_path,
        env={"PATH": "/usr/bin:/bin", "FAILURE": failure},
        capture_output=True,
        text=True,
        check=False,
    )
    assert (result.returncode != 0) == bool(failure), result.stdout + result.stderr
    assert result.stdout.splitlines() == expected
    assert stale.exists() == (failure in {"install", "cleanup"})
