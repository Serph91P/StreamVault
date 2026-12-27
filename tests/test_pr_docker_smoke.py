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


def test_pr_build_loads_and_smokes_both_image_ids():
    workflow = yaml.load(
        (ROOT / ".github/workflows/docker-build.yml").read_text(),
        Loader=yaml.BaseLoader,
    )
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


@pytest.mark.parametrize("failure", ["", "unhealthy", "volume", "readiness"])
def test_smoke_propagates_failures_and_cleans_up(tmp_path, failure):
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
    result = subprocess.run(
        ["/bin/bash", SCRIPT, RUNTIME, FINAL],
        cwd=ROOT,
        env={
            "PATH": str(tmp_path),
            "CLI_TRACE": str(trace),
            "SMOKE_FAILURE": failure,
        },
        capture_output=True,
        text=True,
        timeout=15,
    )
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
