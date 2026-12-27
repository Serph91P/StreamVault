"""Exercise the PR smoke's orchestration without using a Docker daemon locally."""

import json
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = "tests/run_pr_docker_smoke.sh"
RUNTIME = "sha256:" + "a" * 64
FINAL = "sha256:" + "b" * 64


@pytest.fixture
def workflow():
    return yaml.load(
        (ROOT / ".github/workflows/docker-build.yml").read_text(),
        Loader=yaml.BaseLoader,
    )


def test_pr_build_loads_and_smokes_both_image_ids(workflow):
    assert set(workflow["on"]) == {"pull_request"}
    assert SCRIPT in workflow["on"]["pull_request"]["paths"]
    steps = workflow["jobs"]["build"]["steps"]
    (smoke,) = [step for step in steps if SCRIPT in step.get("run", "")]
    assert shlex.split(smoke["run"]) == [
        "bash",
        SCRIPT,
        "$RUNTIME_IMAGE",
        "$FINAL_IMAGE",
    ]
    for target in ("runtime", "final"):
        (build,) = [
            step
            for step in steps[: steps.index(smoke)]
            if step.get("uses", "").startswith("docker/build-push-action@")
            and step["with"].get("target", "runtime") == target
        ]
        assert build["with"]["load"] == "true"
        assert build["with"]["push"] == "false"
        assert smoke["env"][f"{target.upper()}_IMAGE"] == (
            f"${{{{ steps.{build['id']}.outputs.imageid }}}}"
        )


def test_final_build_bypasses_the_apk_base_cache(workflow):
    (final,) = [
        step["with"]
        for step in workflow["jobs"]["build"]["steps"]
        if step.get("with", {}).get("target") == "final"
    ]
    assert final["cache-from"] == "type=gha"
    assert "base" in final.get("no-cache-filters", "").split(",")
    assert "cache-to" not in final
    assert final.get("no-cache", "false") == "false"


@pytest.fixture
def docker_cli(tmp_path):
    assert (ROOT / SCRIPT).is_file(), "PR Docker runtime smoke is missing"
    for command in ("timeout", "sleep"):
        (tmp_path / command).symlink_to(shutil.which(command))
    cli = tmp_path / "docker"
    cli.write_text(
        f"#!{sys.executable}\n"
        """import json, os, sys
args = sys.argv[1:]
failure = os.environ['SMOKE_FAILURE']
with open(os.environ['CLI_TRACE'], 'a') as trace:
    trace.write(json.dumps(args) + '\\n')
match args:
    case ['container', 'inspect', '--format', 'image={{.Config.Image}}', 'test-postgres-id']:
        print('image=' + os.environ['SERVICE_IMAGE'])
    case ['image', 'inspect', '--format', '{{.Config.User}}', _]:
        print('1000:1000')
    case ['network', 'create', '--internal', name] | ['volume', 'create', name]:
        print(name)
    case ['create', '--name', name, *_]:
        print(name + '-id')
    case ['inspect', '--format', _, _]:
        print('running unhealthy' if failure == 'unhealthy' else 'running healthy')
    case ['exec', _, 'curl', *_, url] if '/api/health/' in url:
        print('503' if url.endswith('/ready') and failure == 'readiness' else '200')
    case ['network', 'rm', _] | ['volume', 'rm', _] | ['rm', '-fv', _]:
        pass
    case ['start', *_] | ['exec', _, 'pg_isready', *_] | ['exec', _, 'createdb', *_]:
        pass
    case ['exec', _, 'python', '-m', 'app.healthcheck']:
        pass
    case ['exec', '-i', _, 'python', '-', group]:
        assert group == '23456' and sys.stdin.read()
        if failure == 'volume':
            sys.exit('synthetic volume permission failure')
    case _:
        sys.exit(f'unexpected Docker CLI call: {args[:2]}')
"""
    )
    cli.chmod(0o700)
    trace = tmp_path / "trace.jsonl"
    return trace, {"PATH": str(tmp_path), "CLI_TRACE": str(trace), "SMOKE_FAILURE": ""}


def test_workflow_passes_the_test_service_image_to_smoke(
    workflow, docker_cli, tmp_path
):
    test = workflow["jobs"]["test"]
    build = workflow["jobs"]["build"]
    (capture,) = [
        step
        for step in test["steps"]
        if step.get("env", {}).get("POSTGRES_SERVICE_ID")
        == "${{ job.services.postgres.id }}"
    ]
    (smoke,) = [step for step in build["steps"] if SCRIPT in step.get("run", "")]
    assert "test" in build["needs"]
    assert test["outputs"]["postgres_image"] == (
        f"${{{{ steps.{capture['id']}.outputs.image }}}}"
    )
    assert smoke["env"]["POSTGRES_IMAGE"] == "${{ needs.test.outputs.postgres_image }}"
    trace, env = docker_cli
    output = tmp_path / "github-output"
    service_image = test["services"]["postgres"]["image"]
    subprocess.run(
        ["/bin/bash", "-e", "-c", capture["run"]],
        env={
            **env,
            "POSTGRES_SERVICE_ID": "test-postgres-id",
            "SERVICE_IMAGE": service_image,
            "GITHUB_OUTPUT": str(output),
        },
        check=True,
        timeout=5,
    )
    name, image = output.read_text().rstrip("\n").split("=", 1)
    assert (name, image) == ("image", service_image)
    result = run_smoke({**env, "POSTGRES_IMAGE": image})
    assert result.returncode == 0, result.stderr
    calls = [json.loads(line) for line in trace.read_text().splitlines()]
    assert_postgres_images(calls, service_image, 2)


def run_smoke(env):
    return subprocess.run(
        ["/bin/bash", SCRIPT, RUNTIME, FINAL],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=15,
    )


def assert_postgres_images(calls, image, initializer_count):
    creates = [call for call in calls if call[0] == "create"]
    assert [call[-1] for call in creates if "--network-alias" in call] == [image]
    assert [
        call[call.index("--entrypoint") + 2]
        for call in creates
        if "--entrypoint" in call
    ] == [image] * initializer_count


@pytest.mark.parametrize("image", [None, "", "postgres:latest", "--help"])
def test_smoke_rejects_bad_postgres_image_before_using_docker(docker_cli, image):
    trace, env = docker_cli
    if image is not None:
        env["POSTGRES_IMAGE"] = image
    result = run_smoke(env)
    assert result.returncode != 0
    assert "Expected a versioned PostgreSQL Alpine image" in result.stderr
    assert not trace.exists()


@pytest.mark.parametrize(
    ("image", "failure"),
    [
        ("postgres:18.6-alpine3.23", ""),
        ("postgres:18.7-alpine3.24", ""),
        ("postgres:18.6-alpine3.23", "unhealthy"),
        ("postgres:18.6-alpine3.23", "volume"),
        ("postgres:18.6-alpine3.23", "readiness"),
    ],
)
def test_smoke_propagates_failures_and_cleans_up(docker_cli, image, failure):
    trace, env = docker_cli
    result = run_smoke({**env, "POSTGRES_IMAGE": image, "SMOKE_FAILURE": failure})
    calls = [json.loads(line) for line in trace.read_text().splitlines()]
    created = [call[2] + "-id" for call in calls if call[0] == "create"]
    volumes = [call[2] for call in calls if call[:2] == ["volume", "create"]]
    (network,) = [call[3] for call in calls if call[:2] == ["network", "create"]]
    assert created and volumes
    assert calls[-(len(created) + len(volumes) + 1) :] == [
        *(["rm", "-fv", name] for name in reversed(created)),
        *(["volume", "rm", name] for name in volumes),
        ["network", "rm", network],
    ]
    app_runs = [call for call in calls if call[0] == "create" and "--group-add" in call]
    expected_images = [RUNTIME] if failure else [RUNTIME, FINAL]
    assert_postgres_images(calls, image, len(expected_images))
    assert [call[-1] for call in app_runs] == expected_images
    for call in app_runs:
        assert call[call.index("--network") + 1] == network
        assert {"--user", "--entrypoint", "-p", "--publish", "-v"}.isdisjoint(call)
        assert "target=/recordings,volume-nocopy" in call[call.index("--mount") + 1]
        app = call[2] + "-id"
        assert ["start", app] in calls
        if failure != "unhealthy":
            assert ["exec", "-i", app, "python", "-", "23456"] in calls
        if failure not in {"unhealthy", "volume"}:
            assert ["exec", app, "python", "-m", "app.healthcheck"] in calls
            requests = [c[-1] for c in calls if c[:3] == ["exec", app, "curl"]]
            assert requests == [
                "http://localhost:7000/api/health/live",
                "http://localhost:7000/api/health/ready",
            ]
    if failure:
        assert result.returncode != 0
        assert {
            "unhealthy": "runtime: Docker HEALTHCHECK did not become healthy",
            "volume": "synthetic volume permission failure",
            "readiness": "runtime: /api/health/ready expected HTTP 200, got 503",
        }[failure] in result.stderr
        assert "runtime: smoke passed" not in result.stdout
    else:
        assert result.returncode == 0, result.stderr
        assert "runtime: smoke passed" in result.stdout
        assert "final: smoke passed" in result.stdout
