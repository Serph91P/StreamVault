"""Exercise the retired entry points without allowing legacy bootstrap."""

import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
MARKER = "synthetic-private-argument"

# Install the guard before loading either tool, with no site hooks or ambient
# configuration. A hard exit also catches attempts hidden by exception handlers.
BOOTSTRAP = """
import os
import runpy
import sys

root, mode, target, *args = sys.argv[1:]
sys.path.insert(0, root)


def blocked(action):
    print(f"Blocked legacy tool side effect: {action}", file=sys.stderr, flush=True)
    os._exit(97)


class ImportGuard:
    def find_spec(self, name, path=None, target=None):
        entry_points = {
            "migrations", "migrations.manage", "tests", "tests.services",
            "tests.services.validate_database",
        }
        if name.split(".", 1)[0] not in sys.stdlib_module_names and name not in entry_points:
            blocked(f"import {name}")


def audit(event, args):
    if event == "open":
        path, _, flags = args
        write_flags = os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND
        if flags & write_flags or not isinstance(path, str) or not path.endswith((".py", ".pyc")):
            blocked(event)
    elif event.startswith(("socket.", "sqlite3.", "subprocess.", "ctypes.", "os.")):
        if event != "os.listdir":  # Python's module discovery
            blocked(event)


sys.meta_path.insert(0, ImportGuard())
sys.addaudithook(audit)
sys.argv = [target, *args]
if mode == "file":
    runpy.run_path(target, run_name="__main__")
elif mode == "module":
    runpy.run_module(target, run_name="__main__", alter_sys=True)
else:
    __import__(target)
"""


@pytest.fixture(
    params=[
        (
            "migrations/manage.py",
            "migrations.manage",
            "migrations/README.md#how-migrations-work",
        ),
        (
            "tests/services/validate_database.py",
            "tests.services.validate_database",
            "tests/test_migration_foundation.py",
        ),
    ],
    ids=["manager", "validator"],
)
def tool(request, tmp_path):
    path, module, guidance = request.param
    sentinel = tmp_path / ".env"
    sentinel.write_text(f"DATABASE_URL={MARKER}\n", encoding="utf-8")

    def invoke(mode, *args):
        target = str(ROOT / path) if mode == "file" else module
        result = subprocess.run(
            [
                sys.executable,
                "-I",
                "-S",
                "-B",
                "-c",
                BOOTSTRAP,
                str(ROOT),
                mode,
                target,
                *args,
            ],
            env={},
            cwd=tmp_path,
            capture_output=True,
            text=True,
            timeout=10,
        )
        output = result.stdout + result.stderr
        assert result.returncode != 97, output
        assert MARKER not in output
        assert "Traceback" not in output
        assert list(tmp_path.iterdir()) == [sentinel]
        assert sentinel.read_text(encoding="utf-8") == f"DATABASE_URL={MARKER}\n"
        return result

    return invoke, guidance


@pytest.mark.parametrize("mode", ["file", "module"])
@pytest.mark.parametrize("help_flag", ["--help", "-h"])
def test_only_standalone_help_succeeds(tool, mode, help_flag):
    invoke, guidance = tool
    result = invoke(mode, help_flag)
    assert result.returncode == 0
    assert result.stderr == ""
    assert "retired" in result.stdout.lower()
    assert guidance in result.stdout


@pytest.mark.parametrize("mode", ["file", "module"])
@pytest.mark.parametrize(
    "args",
    [
        (),
        ("list",),
        ("apply",),
        ("mark", MARKER, "--status", "applied"),
        ("mark", MARKER, "--status", "unapplied"),
        ("run", MARKER),
        ("run", MARKER, "--force"),
        ("run",),
        (MARKER,),
        (f"--{MARKER}",),
        ("--help", "apply"),
        ("list", "--help"),
        ("run", MARKER, "--help"),
        ("-h", MARKER),
        ("-h", "--help"),
    ],
)
def test_all_other_invocations_refuse_to_run(tool, mode, args):
    invoke, guidance = tool
    result = invoke(mode, *args)
    assert result.returncode == 2
    assert result.stdout == ""
    assert "retired" in result.stderr.lower()
    assert guidance in result.stderr


def test_import_is_inert_even_with_a_legacy_command_in_argv(tool):
    invoke, _ = tool
    result = invoke("import", "run", MARKER, "--force")
    assert (result.returncode, result.stdout, result.stderr) == (0, "", "")
