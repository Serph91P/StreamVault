import re
import shlex
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[1]
DOCKERFILE = ROOT / "docker" / "Dockerfile"


def _instructions(dockerfile: str) -> list[tuple[str, str]]:
    instructions: list[tuple[str, str]] = []
    pending = ""

    for raw_line in dockerfile.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue

        pending = f"{pending} {line}".strip()
        if pending.endswith("\\"):
            pending = pending[:-1].rstrip()
            continue

        keyword, separator, value = pending.partition(" ")
        assert separator, f"Invalid Dockerfile instruction: {pending}"
        instructions.append((keyword.upper(), " ".join(value.split())))
        pending = ""

    assert not pending, "Unterminated Dockerfile continuation"
    return instructions


def _stages(dockerfile: str) -> dict[str, list[tuple[str, str]]]:
    stages: list[tuple[str | None, list[tuple[str, str]]]] = []

    for keyword, value in _instructions(dockerfile):
        if keyword == "FROM":
            parts = value.lower().rsplit(" ", 2)
            alias = parts[-1] if len(parts) == 3 and parts[-2] == "as" else None
            stages.append((alias, []))
            continue
        assert stages, "Instruction before first FROM"
        stages[-1][1].append((keyword, value))

    named_stages = {}
    for alias, body in stages:
        if alias is not None:
            assert alias not in named_stages, f"Duplicate stage alias: {alias}"
            named_stages[alias] = body
    assert stages and stages[-1][0] == "runtime", "Last stage must declare AS runtime"
    return named_stages


def _apk_install(run: str) -> tuple[str, list[str]]:
    before, _, install = run.partition("apk add --no-cache ")
    return before, shlex.split(install.split(" && ", 1)[0])


@pytest.mark.parametrize(
    ("stage", "upgrade", "packages"),
    [
        (
            "base",
            "apk update && apk upgrade",
            "curl bash ffmpeg fontconfig ttf-dejavu gcc g++ python3-dev libpq-dev "
            "musl-dev libffi-dev openssl-dev zlib-dev cmake nodejs npm wget git",
        ),
        (
            "runtime",
            "apk upgrade --no-cache",
            "curl bash ffmpeg fontconfig ttf-dejavu libpq",
        ),
    ],
    ids=["base", "runtime"],
)
def test_apk_install_keeps_upgrades_and_allows_newer_packages(stage, upgrade, packages):
    installs = [
        _apk_install(value)
        for keyword, value in _stages(DOCKERFILE.read_text(encoding="utf-8"))[stage]
        if keyword == "RUN" and "apk add --no-cache " in value
    ]
    [(before, specs)] = installs
    assert before == f"{upgrade} && "
    names = []
    for spec in specs:
        # Refuse bare packages and exact pins against the moving Alpine indexes.
        assert re.fullmatch(r"[\w+.-]+>=[1-9]\d*(?:\.\d+)+(?:-r\d+)?", spec), spec
        names.append(spec.split(">=", 1)[0])
    assert sorted(names) == sorted(packages.split())


def _validate_runtime_contract(dockerfile: str) -> None:
    runtime = _stages(dockerfile)["runtime"]

    copy_packages = (
        "--from=python-deps /usr/local/lib/python3.14/site-packages "
        "/usr/local/lib/python3.14/site-packages"
    )
    runtime_dependencies = "curl bash ffmpeg fontconfig ttf-dejavu libpq".split()
    runtime_upgrade = "apk upgrade --no-cache"
    remove_pip = "python -m pip uninstall --yes pip"
    normalize_permissions = (
        "chmod -R a+rX /bin /lib /usr/bin /usr/lib /usr/sbin /usr/share "
        "/usr/local/bin /usr/local/lib/python3.14/site-packages"
    )

    copy_index = runtime.index(("COPY", copy_packages))
    cleanup_indices = [
        index
        for index, (keyword, value) in enumerate(runtime)
        if keyword == "RUN" and remove_pip in value and normalize_permissions in value
    ]
    assert len(cleanup_indices) == 1
    cleanup_index = cleanup_indices[0]

    user_instructions = [
        (index, value)
        for index, (keyword, value) in enumerate(runtime)
        if keyword == "USER"
    ]
    assert user_instructions
    final_user_index, final_user = user_instructions[-1]
    assert final_user == "1000:1000"

    assert copy_index < cleanup_index < final_user_index
    assert all("setuptools==" not in value for _, value in runtime)
    assert all("msgpack==" not in value for _, value in runtime)

    runtime_package_indices = [
        index
        for index, (keyword, value) in enumerate(runtime)
        if keyword == "RUN"
        and [spec.split(">=", 1)[0] for spec in _apk_install(value)[1]]
        == runtime_dependencies
    ]
    assert len(runtime_package_indices) == 1
    runtime_package_index = runtime_package_indices[0]
    assert (
        _apk_install(runtime[runtime_package_index][1])[0] == f"{runtime_upgrade} && "
    )
    assert runtime_package_index < final_user_index


def test_runtime_image_removes_pip_and_normalizes_public_runtime_paths():
    _validate_runtime_contract(DOCKERFILE.read_text(encoding="utf-8"))


@pytest.mark.parametrize(
    "replacement",
    [
        "FROM runtime",
        "FROM python:3.14-alpine AS RUNTIME\nFROM python:3.14-alpine AS runtime",
    ],
    ids=["missing-alias", "duplicate-alias"],
)
def test_contract_rejects_invalid_runtime_alias(replacement):
    dockerfile = DOCKERFILE.read_text(encoding="utf-8")
    runtime = "FROM python:3.14-alpine AS runtime"
    assert dockerfile.count(runtime) == 1

    with pytest.raises(AssertionError):
        _validate_runtime_contract(dockerfile.replace(runtime, replacement, 1))


def test_contract_accepts_case_insensitive_runtime_alias():
    dockerfile = DOCKERFILE.read_text(encoding="utf-8")
    runtime = "FROM python:3.14-alpine AS runtime"
    assert dockerfile.count(runtime) == 1

    _validate_runtime_contract(
        dockerfile.replace(runtime, "FROM python:3.14-alpine aS RUNTIME", 1)
    )


def test_final_image_exposes_numeric_nonroot_user_and_group():
    instructions = _instructions(DOCKERFILE.read_text(encoding="utf-8"))
    final_users = []
    stage = None
    for keyword, value in instructions:
        if keyword == "FROM":
            stage = value.rsplit(" ", 1)[-1]
        elif keyword == "USER" and stage == "final":
            final_users.append(value)
    assert final_users[-1:] == ["1000:1000"]


def test_contract_rejects_commented_out_runtime_cleanup():
    dockerfile = DOCKERFILE.read_text(encoding="utf-8")
    active = (
        "RUN python -m pip uninstall --yes pip && \\\n"
        "    chmod -R a+rX /bin /lib /usr/bin /usr/lib /usr/sbin /usr/share "
        "/usr/local/bin /usr/local/lib/python3.14/site-packages"
    )
    commented = "\n".join(f"# {line}" for line in active.splitlines())
    assert active in dockerfile

    with pytest.raises(AssertionError):
        _validate_runtime_contract(dockerfile.replace(active, commented, 1))


def test_contract_rejects_runtime_package_upgrade_removal():
    dockerfile = DOCKERFILE.read_text(encoding="utf-8")
    runtime_upgrade = "apk upgrade --no-cache && "
    assert dockerfile.count(runtime_upgrade) == 1

    with pytest.raises(AssertionError):
        _validate_runtime_contract(dockerfile.replace(runtime_upgrade, "", 1))


def test_contract_rejects_later_root_user_override():
    dockerfile = DOCKERFILE.read_text(encoding="utf-8")
    marker = "USER 1000:1000\nWORKDIR /app"
    assert marker in dockerfile

    with pytest.raises(AssertionError):
        _validate_runtime_contract(
            dockerfile.replace(marker, "USER 1000:1000\nUSER root\nWORKDIR /app", 1)
        )


def test_contract_rejects_replacement_stage_after_runtime():
    dockerfile = DOCKERFILE.read_text(encoding="utf-8")
    replacement_stage = "\nFROM python-deps AS runtime-reintroduced-pip\nUSER root\n"

    with pytest.raises(AssertionError):
        _validate_runtime_contract(dockerfile + replacement_stage)
