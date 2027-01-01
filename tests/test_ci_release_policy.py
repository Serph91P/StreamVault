"""Develop publishes only validated pushes; complete CI gates stay intact."""

import json
import os
from pathlib import Path
import runpy
import subprocess
import sys

import pytest
import yaml


ROOT = Path(__file__).resolve().parents[1]
POSTGRES_IMAGE = "postgres:19.0-alpine3.25"


def jobs(workflow):
    return yaml.safe_load((ROOT / ".github/workflows" / workflow).read_text())["jobs"]


@pytest.mark.parametrize(
    "name",
    [
        "Log in to GitHub Container Registry",
        "Log in to DockerHub",
        "Push verified Docker images",
    ],
)
def test_develop_registry_publication_requires_a_successful_push_guard(name):
    steps = jobs("release.yml")["build-and-push"]["steps"]
    step = next(step for step in steps if step.get("name") == name)
    assert step["if"] == (
        "github.event_name == 'push' && "
        "(github.ref != 'refs/heads/develop' || steps.develop_publish.outputs.publish == 'true')"
    )


def test_develop_build_and_security_scan_are_not_skipped():
    build = jobs("release.yml")["build-and-push"]
    assert "if" not in build
    for name in ("Build Docker image", "Run Trivy vulnerability scanner"):
        step = next(step for step in build["steps"] if step.get("name") == name)
        assert "if" not in step
    image = next(
        step for step in build["steps"] if step.get("name") == "Build Docker image"
    )
    assert image["with"]["push"] is False
    assert image["with"]["load"] is True


def test_release_creation_retains_main_and_tags_and_accepts_trusted_develop_pushes():
    release = jobs("release.yml")["create-release"]
    assert release["if"] == (
        "github.event_name == 'push' && "
        "(startsWith(github.ref, 'refs/tags/v') || github.ref == 'refs/heads/main' || "
        "(github.ref == 'refs/heads/develop' && github.repository == 'Serph91P/StreamVault'))"
    )
    assert release["needs"] == ["prepare", "build-and-push"]


@pytest.mark.parametrize("compose", ["docker-compose.yml", "docker-compose.dev.yml"])
def test_compose_uses_pinned_postgres_and_preserves_existing_storage(compose):
    config = yaml.safe_load((ROOT / "docker" / compose).read_text())
    db = config["services"]["db"]
    assert db["image"] == POSTGRES_IMAGE
    assert db["volumes"] == ["db_data:/var/lib/postgresql"]
    assert config["volumes"]["db_data"] is None
    assert "PGDATA" not in db["environment"]
    assert not {"entrypoint", "command"} & db.keys()


def test_fresh_migration_smoke_runs_pinned_postgres(tmp_path):
    # Observe the real shell invocation, stopping at the first container run.
    docker = tmp_path / "docker"
    docker.write_text(
        '#!/bin/bash\nif [[ "$1" == run ]]; then printf "%s\\n" "${!#}" >&2; exit 73; fi\n'
    )
    docker.chmod(0o755)
    result = subprocess.run(
        ["bash", str(ROOT / "tests/run_fresh_postgres_proxy_migrations.sh")],
        env={"PATH": f"{tmp_path}:{Path(sys.executable).parent}:{os.defpath}"},
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert result.returncode == 73, result.stderr
    assert result.stderr.strip() == POSTGRES_IMAGE


def test_backend_comparison_runs_and_reports_pinned_postgres(tmp_path, monkeypatch):
    script = ROOT / "tests/performance/run_backend_comparison.py"
    output = tmp_path / "result"
    calls = []

    def stop_at_first_container(args, **kwargs):
        calls.append(args)
        raise subprocess.CalledProcessError(73, args)

    monkeypatch.setattr(subprocess, "run", stop_at_first_container)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            str(script),
            "--image",
            "synthetic",
            "--source-head",
            "fixture",
            "--output",
            str(output),
        ],
    )
    with pytest.raises(subprocess.CalledProcessError, match="73"):
        runpy.run_path(str(script), run_name="__main__")
    (run,) = calls
    assert run[:2] == ["docker", "run"]
    assert run[-1] == POSTGRES_IMAGE
    assert (
        json.loads((output / "result.json").read_text())["pg_image"] == POSTGRES_IMAGE
    )


@pytest.mark.parametrize("ref_name", ["main", "v2.29.0", "v2.29.0-dev", "develop"])
def test_changelog_tag_visibility_is_isolated_by_release_path(tmp_path, ref_name):
    def git(*args):
        subprocess.run(["git", *args], cwd=tmp_path, check=True, capture_output=True)

    git("init", "-q", "-b", "main")
    git("config", "user.name", "CI Fixture")
    git("config", "user.email", "ci@example.invalid")
    git("-c", "commit.gpgsign=false", "commit", "-qm", "fix: first", "--allow-empty")
    git("tag", "--no-sign", "v2.28.0")
    git("tag", "--no-sign", "v2.28.539-dev")
    git("-c", "commit.gpgsign=false", "commit", "-qm", "fix: second", "--allow-empty")

    # Observe the real Git refs at the generator boundary without a network download.
    cliff = tmp_path / "git-cliff-2.11.0" / "git-cliff"
    cliff.parent.mkdir()
    cliff.write_text("#!/bin/bash\ngit tag --merged HEAD\n")
    steps = jobs("release.yml")["create-release"]["steps"]
    run = next(step["run"] for step in steps if step.get("id") == "changelog")
    run = run.replace("${{ needs.prepare.outputs.version }}", "2.29.0").replace(
        "${{ github.ref_name }}", ref_name
    )
    output = tmp_path / "output"

    def notes():
        output.unlink(missing_ok=True)
        subprocess.run(
            ["bash", "-eo", "pipefail", "-c", "curl() { :; }; tar() { :; }\n" + run],
            cwd=tmp_path,
            env={**os.environ, "GITHUB_OUTPUT": str(output)},
            check=True,
            capture_output=True,
        )
        return output.read_text()

    baseline = notes()
    assert "v2.28.0\n" in baseline and "v2.28.539-dev\n" in baseline
    # Both kinds of dev tag can point to the same commit.
    git("tag", "--no-sign", "v2.28.539-auto-dev", "HEAD^")
    candidate = notes()
    if ref_name == "develop":
        assert "v2.28.539-auto-dev\n" in candidate
    else:
        assert candidate == baseline


def test_develop_release_notes_contain_copyable_registry_refs(tmp_path):
    release = jobs("release.yml")["create-release"]
    notes = next(step for step in release["steps"] if step.get("id") == "notes")
    env = {
        **os.environ,
        "GITHUB_REF": "refs/heads/develop",
        "CHANGELOG_CONTENT": "",
        "VERSION": "2.28.539-auto-dev",
        "REPO_OWNER": "Serph91P",
        "REPO": "Serph91P/StreamVault",
    }
    subprocess.run(
        ["bash", "-eo", "pipefail", "-c", notes["run"]],
        cwd=tmp_path,
        env=env,
        check=True,
        capture_output=True,
        text=True,
    )
    text = (tmp_path / "release_notes.md").read_text()
    for image in ("ghcr.io/serph91p/streamvault", "frequency2098/streamvault"):
        assert f"docker pull {image}:2.28.539-auto-dev" in text
        assert f"docker pull {image}:dev" in text


def test_release_triggers_remain_push_only_and_develop_publishers_queue():
    # BaseLoader preserves the GitHub Actions 'on' key as a string.
    workflow = yaml.load(
        (ROOT / ".github/workflows/release.yml").read_text(), Loader=yaml.BaseLoader
    )
    assert workflow["on"] == {"push": {"branches": ["main", "develop"], "tags": ["v*"]}}
    build = workflow["jobs"]["build-and-push"]
    release = workflow["jobs"]["create-release"]
    assert build["concurrency"] == release["concurrency"]
    assert build["concurrency"]["queue"] == "max"
    assert "cancel-in-progress" not in build["concurrency"]
    names = [step.get("name") for step in build["steps"]]
    assert (
        names.index("Run Trivy vulnerability scanner")
        < names.index("Guard develop publication")
        < names.index("Log in to GitHub Container Registry")
    )


@pytest.mark.parametrize("workflow", ["release.yml", "docker-build.yml"])
def test_migration_configuration_uses_a_real_isolated_postgres_service(workflow):
    test = jobs(workflow)["test"]
    assert test["timeout-minutes"] == 25
    postgres = test["services"]["postgres"]
    assert postgres["image"] == POSTGRES_IMAGE
    assert "pg_isready" in postgres["options"]
    assert postgres["ports"] == ["5432:5432"]
    migration = next(
        step for step in test["steps"] if step.get("name") == "Check migrations"
    )
    assert migration["env"]["DATABASE_URL"].startswith("postgresql://")
    assert migration["env"]["DATABASE_URL"].endswith(
        "localhost:5432/streamvault_cli_migration_test"
    )
    assert migration["run"].splitlines() == [
        'docker exec "${{ job.services.postgres.id }}" createdb -U streamvault_ci streamvault_cli_migration_test',
        "uv run python tests/assert_migration_cli_postgres.py",
    ]
    assert "if" not in migration and not migration.get("continue-on-error")
    fresh = next(
        step
        for step in test["steps"]
        if step.get("name") == "Run fresh PostgreSQL migration sequence"
    )
    assert (
        "uv run python tests/assert_scoped_migration_postgres.py --all" in fresh["run"]
    )
    assert "createdb -U streamvault_ci streamvault_ci_scoped" in fresh["run"]
    assert fresh["env"]["DATABASE_URL"].endswith(
        f"localhost:5432/{postgres['env']['POSTGRES_DB']}"
    )
    assert migration["env"]["DATABASE_URL"] not in (
        fresh["env"]["DATABASE_URL"],
        fresh["env"]["SCOPED_MIGRATION_TEST_URL"],
    )
    assert fresh["env"]["SCOPED_MIGRATION_TEST_URL"].endswith("/streamvault_ci_scoped")


def test_full_head_and_base_measurements_have_separate_unweakened_job_limits():
    workflow = jobs("test.yml")
    head = workflow["backend-tests"]
    baseline = workflow["backend-base-coverage"]
    assert head["name"] == "Backend Tests"
    assert head["timeout-minutes"] == baseline["timeout-minutes"] == 25
    assert head["needs"] == ["backend-base-coverage"]
    # A failed prerequisite must not make the required check merely "skipped".
    assert head["if"] == "always()"
    prerequisite = next(
        step
        for step in head["steps"]
        if step.get("name") == "Require successful base measurement"
    )
    assert prerequisite["if"] == "needs.backend-base-coverage.result != 'success'"
    assert "exit 1" in prerequisite["run"]
    measure = next(
        step
        for step in baseline["steps"]
        if step.get("name") == "Measure actual base repository coverage"
    )
    assert measure["env"]["COVERAGE_BASE_SHA"] == (
        "${{ github.event.pull_request.base.sha || github.event.before }}"
    )
    assert 'git archive "$COVERAGE_BASE_SHA"' in measure["run"]
    upload = next(
        step for step in baseline["steps"] if step.get("name") == "Save base coverage"
    )
    assert upload["with"]["path"] == "base-coverage.json"
    assert upload["with"]["if-no-files-found"] == "error"
    download = next(
        step
        for step in head["steps"]
        if step.get("name") == "Read measured base coverage"
    )
    assert download["with"]["name"] == upload["with"]["name"]
    gate = next(
        step
        for step in head["steps"]
        if step.get("name")
        == "Enforce whole new and rewritten module coverage and no repository regression"
    )
    assert "--coverage coverage.json" in gate["run"]
    assert "--baseline base-coverage.json" in gate["run"]
    assert "--inventory docs/architecture/backend-rewrite-inventory.json" in gate["run"]


@pytest.mark.parametrize(
    ("manifests", "expected_runner", "succeeds"),
    [
        ({"requirements.txt": ""}, "requirements", True),
        (
            {
                "pyproject.toml": '[tool.coverage.run]\nbranch = true\npatch = ["subprocess"]\n',
                "uv.lock": "locked",
                "requirements.txt": "",
            },
            "locked",
            True,
        ),
        ({"requirements.txt": "", "pyproject.toml": ""}, "", False),
        ({"requirements.txt": "", "uv.lock": "locked"}, "", False),
        ({"requirements.txt": "", "uv.lock": None}, "", False),
        ({"requirements.txt": "", "pyproject.toml": None}, "", False),
        (
            {"requirements.txt": "", "pyproject.toml": "", "uv.lock": "broken"},
            "locked",
            False,
        ),
        ({}, "", False),
    ],
    ids=[
        "legacy",
        "locked",
        "missing-lock",
        "missing-project",
        "dangling-lock",
        "dangling-project",
        "broken-lock",
        "missing-manifests",
    ],
)
def test_base_coverage_measures_archived_tests_or_fails_closed(
    tmp_path, manifests, expected_runner, succeeds
):
    repo = tmp_path / "checkout"
    repo.mkdir()
    for path in ("app", "tests"):
        (repo / path).mkdir()
    (repo / "app/__init__.py").write_text("")
    (repo / "app/sample.py").write_text(
        "def classify(value):\n    if value:\n        return 1\n    return 0\n"
    )
    (repo / "tests/test_base.py").write_text(
        "import subprocess\nimport sys\n\n"
        "def test_base():\n"
        "    subprocess.run([sys.executable, '-c', "
        "'from app.sample import classify; assert classify(True) == 1'], check=True)\n"
    )
    for path, content in manifests.items():
        if content is None:
            (repo / path).symlink_to("absent-manifest")
        else:
            (repo / path).write_text(content)

    def git(*args):
        return subprocess.check_output(["git", *args], cwd=repo, text=True).strip()

    git("init", "-q")
    git("add", ".")
    git(
        "-c",
        "user.name=CI fixture",
        "-c",
        "user.email=ci@example.invalid",
        "commit",
        "-qm",
        "base",
    )
    base = git("rev-parse", "HEAD")
    (repo / "tests/test_base.py").write_text(
        "raise AssertionError('not the base suite')\n"
    )

    # Stub only dependency installation; the archive, pytest and report are real.
    uv = tmp_path / "uv"
    uv.write_text(
        """#!/bin/bash
set -eu
case "$*" in
  'sync --locked --all-groups')
    echo locked >> "$INSTALL_LOG"
    test "$(< uv.lock)" = locked ;;
  'venv --python '*) : ;;
  'pip install --python .venv/bin/python -r requirements.txt pytest pytest-asyncio pytest-cov httpx')
    echo requirements >> "$INSTALL_LOG"
    test -f requirements.txt ;;
  *) exit 99 ;;
esac
mkdir -p .venv/bin
printf '#!/bin/bash\\nexec "$TEST_PYTHON" "$@"\\n' > .venv/bin/python
chmod +x .venv/bin/python
"""
    )
    uv.chmod(0o755)
    log = tmp_path / "install.log"
    env = {
        # Do not let the nested pytest combine data into the parent CI report.
        **{
            key: value
            for key, value in os.environ.items()
            if not key.startswith("COVERAGE_")
        },
        "PATH": f"{tmp_path}:{os.environ['PATH']}",
        "TEST_PYTHON": sys.executable,
        "INSTALL_LOG": str(log),
        "RUNNER_TEMP": str(tmp_path),
        "GITHUB_WORKSPACE": str(repo),
        "COVERAGE_BASE_SHA": base,
    }
    measure = next(
        step["run"]
        for step in jobs("test.yml")["backend-base-coverage"]["steps"]
        if step.get("name") == "Measure actual base repository coverage"
    )
    result = subprocess.run(
        ["bash", "-eo", "pipefail", "-c", measure],
        cwd=repo,
        env=env,
        capture_output=True,
        text=True,
    )
    assert (result.returncode == 0) == succeeds, result.stdout + result.stderr
    assert (log.read_text().splitlines() if log.exists() else []) == (
        [expected_runner] if expected_runner else []
    )
    report = repo / "base-coverage.json"
    assert report.is_file() == succeeds
    if succeeds:
        files = json.loads(report.read_text())["files"]
        assert set(files) == {"app/__init__.py", "app/sample.py"}
        assert files["app/sample.py"]["summary"]["num_branches"] == 2
        assert files["app/sample.py"]["summary"]["covered_branches"] == 1
