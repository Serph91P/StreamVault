"""Process-level checks for safe migration CLI exits without PostgreSQL."""

import os
from pathlib import Path
import subprocess
import sys

import pytest


ROOT = Path(__file__).resolve().parents[1]
SECRET = "synthetic-cli-connection-marker"


@pytest.mark.parametrize(
    ("config", "message"),
    [
        ({}, "DATABASE_URL"),
        ({"DATABASE_URL": " "}, "DATABASE_URL"),
        ({"DATABASE_URL": f"malformed-{SECRET}"}, "DATABASE_URL"),
        ({"DATABASE_URL": "postgresql://"}, "DATABASE_URL"),
        ({"DATABASE_URL": "sqlite:///should-not-exist.db"}, "DATABASE_URL"),
        ({"BASE_URL": f"invalid-{SECRET}"}, "configuration"),
        (
            {
                "DATABASE_URL": f"postgresql:///expected?host=/nonexistent-sv-cli&dbname={SECRET}"
            },
            "dbname must match",
        ),
        (
            {
                "DATABASE_URL": f"postgresql://{SECRET}:{SECRET}@/{SECRET}?host=/nonexistent-sv-cli"
            },
            "migration",
        ),
    ],
)
def test_cli_rejects_bad_configuration_or_connection(tmp_path, config, message):
    # No inherited DATABASE_URL, PG defaults, .env, or test SQLite configuration.
    env = {
        **{
            key: value
            for key, value in os.environ.items()
            if key.startswith("COVERAGE_")
        },
        "PYTHONPATH": str(ROOT),
        "TWITCH_APP_ID": "cli-fixture",
        "TWITCH_APP_SECRET": "synthetic",
        "BASE_URL": "http://localhost:7000",
        "POSTGRES_USER": "never-use-defaults",
        "POSTGRES_PASSWORD": SECRET,
        "POSTGRES_DB": "never-use-defaults",
        **config,
    }
    result = subprocess.run(
        [sys.executable, "-m", "app.migrations_init"],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    output = result.stdout + result.stderr
    assert result.returncode != 0, "CLI reported success with unusable configuration"
    assert message in result.stderr
    assert SECRET not in output
    assert "Traceback" not in output
    assert "/nonexistent-sv-cli" not in output
    assert not list(tmp_path.iterdir()), "CLI unexpectedly created a local database"


def test_import_does_not_even_require_configuration(tmp_path):
    result = subprocess.run(
        [sys.executable, "-c", "import app.migrations_init"],
        cwd=tmp_path,
        env={"PYTHONPATH": str(ROOT)},
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0
    assert not result.stdout and not result.stderr
    assert not list(tmp_path.iterdir())
