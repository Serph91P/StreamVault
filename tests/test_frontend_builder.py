import os
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory

import pytest


DOCKERFILE = Path(__file__).resolve().parents[1] / "docker/Dockerfile"
NPM_STUB = """#!/bin/sh
printf '%s\\n' "$*" >> npm-calls
case "$*" in
    'ci --no-audit') exit "$INSTALL_EXIT" ;;
    'run build')
        if [ -f build-attempted ]; then
            status=$RETRY_EXIT
        else
            : > build-attempted
            status=$BUILD_EXIT
            if [ "$status" -ne 0 ]; then mkdir -p node_modules/.cache; fi
        fi
        if [ "$status" -ne 0 ]; then exit "$status"; fi
        mkdir -p dist && printf 'built\\n' > dist/index.html
        ;;
    *) exit 99 ;;
esac
"""


@pytest.mark.parametrize(
    ("build_env", "prebuilt", "exits", "expected_exit", "expected_calls", "index"),
    [
        pytest.param(
            "production",
            False,
            (37, 0, 0),
            37,
            ["ci --no-audit"],
            None,
            id="install-failure",
        ),
        pytest.param(
            "production",
            False,
            (0, 0, 0),
            0,
            ["ci --no-audit", "run build"],
            "built\n",
            id="build-once",
        ),
        pytest.param(
            "production",
            False,
            (0, 42, 0),
            0,
            ["ci --no-audit", "run build", "run build"],
            "built\n",
            id="retry-success",
        ),
        pytest.param(
            "production",
            False,
            (0, 42, 43),
            43,
            ["ci --no-audit", "run build", "run build"],
            None,
            id="retry-failure",
        ),
        pytest.param(
            "production",
            True,
            (37, 42, 43),
            0,
            [],
            "prebuilt\n",
            id="prebuilt",
        ),
        pytest.param(
            "development",
            False,
            (37, 42, 43),
            0,
            [],
            None,
            id="development",
        ),
    ],
)
def test_frontend_builder_run(
    build_env, prebuilt, exits, expected_exit, expected_calls, index
):
    stage = DOCKERFILE.read_text(encoding="utf-8").split(" AS frontend-builder\n", 1)[1]
    stage = stage.split("\nFROM ", 1)[0].replace("\\\n", "")
    # BuildKit consumes --mount; /bin/sh gets the rest without errexit.
    (run,) = (line for line in stage.splitlines() if line.startswith("RUN --mount="))
    command = run.split(maxsplit=2)[2]

    with TemporaryDirectory(prefix="frontend-builder-") as temp_dir:
        workdir = Path(temp_dir)
        npm = workdir / "npm"
        npm.write_text(NPM_STUB)
        npm.chmod(0o700)
        dist = workdir / "dist"
        if prebuilt:
            dist.mkdir()
            (dist / "index.html").write_text("prebuilt\n")

        install_exit, build_exit, retry_exit = exits
        result = subprocess.run(
            ["/bin/sh", "-c", command],
            cwd=workdir,
            env={
                "PATH": f"{workdir}{os.pathsep}{os.defpath}",
                "BUILD_ENV": build_env,
                "INSTALL_EXIT": str(install_exit),
                "BUILD_EXIT": str(build_exit),
                "RETRY_EXIT": str(retry_exit),
            },
            capture_output=True,
            text=True,
            check=False,
        )
        log = workdir / "npm-calls"
        calls = log.read_text().splitlines() if log.exists() else []
        assert (result.returncode, calls) == (expected_exit, expected_calls), (
            result.stdout + result.stderr
        )
        assert not (workdir / "node_modules/.cache").exists()
        if index is not None:
            assert list(dist.iterdir()) == [dist / "index.html"]
            assert (dist / "index.html").read_text() == index
        elif build_env == "development":
            assert list(dist.iterdir()) == []
        else:
            assert not dist.exists()
