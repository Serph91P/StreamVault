"""Exercise the module CLI on a new, dedicated disposable PostgreSQL database."""

import argparse
import os
import subprocess
import sys

from alembic.script import ScriptDirectory
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.engine import make_url

from app.services.system.migration_service import MigrationService


FAILURE_MARKER = "synthetic-cli-database-error-detail"
FAILED_MIGRATION = "027_add_recording_error_tracking.py"


def run_cli(*, import_only=False, url=None):
    args = (
        ["-c", "import app.migrations_init"]
        if import_only
        else ["-m", "app.migrations_init"]
    )
    env = None
    if url is not None:
        env = {**os.environ, "DATABASE_URL": url.render_as_string(hide_password=False)}
    return subprocess.run(
        [sys.executable, *args], env=env, capture_output=True, text=True, timeout=120
    )


def ledger(engine):
    with engine.connect() as connection:
        return connection.execute(
            text(
                "SELECT script_name, success, applied_at FROM migrations ORDER BY script_name"
            )
        ).all()


def assert_current(engine):
    tables = set(inspect(engine).get_table_names())
    assert {
        "users",
        "migrations",
        "alembic_version",
        "video_catalog_entries",
    } <= tables, f"CLI left an incomplete schema: {sorted(tables)}"
    rows = ledger(engine)
    assert {name for name, _, _ in rows} == set(
        MigrationService.LEGACY_MIGRATION_IDENTITIES
    )
    assert all(success is True for _, success, _ in rows)
    with engine.connect() as connection:
        head = ScriptDirectory.from_config(
            MigrationService._alembic_config()
        ).get_current_head()
        assert (
            connection.execute(
                text("SELECT version_num FROM alembic_version")
            ).scalar_one()
            == head
        )
    return rows


def seed_user(engine):
    with engine.begin() as connection:
        return connection.execute(
            text(
                "INSERT INTO users (username, password) VALUES ('cli-fixture', 'not-a-password') RETURNING id"
            )
        ).scalar_one()


def assert_user(engine, user_id):
    with engine.connect() as connection:
        assert connection.execute(
            text("SELECT id, username, password FROM users WHERE id = :id"),
            {"id": user_id},
        ).one() == (user_id, "cli-fixture", "not-a-password")


def assert_cli_succeeds():
    result = run_cli()
    assert result.returncode == 0, f"CLI exited {result.returncode}"


def assert_unambiguous_target(engine, url):
    other_name = "streamvault_cli_conflict_migration_test"
    other = create_engine(engine.url.set(database=other_name))
    try:
        assert not inspect(other).get_table_names(), (
            "Conflict test database must be empty"
        )
        marker = "synthetic-cli-query-marker"
        result = run_cli(
            url=url.update_query_dict(
                {"dbname": other_name, "fallback_application_name": marker}
            )
        )
        counts = [len(inspect(target).get_table_names()) for target in (engine, other)]
        assert result.returncode != 0 and counts == [0, 0], (
            f"Conflicting database names: exit={result.returncode}, tables={counts}"
        )
        assert not result.stdout
        assert "dbname must match" in result.stderr
        for detail in (url.database, other_name, marker, "Traceback"):
            assert detail not in result.stderr
        print(
            f"PASS: conflict rejected (exit={result.returncode}); both databases still empty"
        )

        valid = url.update_query_dict({"dbname": url.database, "sslmode": "disable"})
        result = run_cli(url=valid)
        assert result.returncode == 0, (
            "CLI rejected matching dbname or regular query options"
        )
        assert not inspect(other).get_table_names(), "CLI mutated the other database"
    finally:
        other.dispose()


def fail_one_migration(engine):
    # Migration 027 prints its caught exception and re-raises; the service then
    # logs it and returns False. Exercise both output paths using real SQL.
    with engine.begin() as connection:
        connection.execute(
            text(f"""
            CREATE FUNCTION cli_reject_migration() RETURNS event_trigger
            LANGUAGE plpgsql AS $$
            BEGIN
                IF current_query() ILIKE '%add column if not exists error_message%' THEN
                    RAISE EXCEPTION '{FAILURE_MARKER}';
                END IF;
            END;
            $$
        """)
        )
        connection.execute(
            text("""
            CREATE EVENT TRIGGER cli_reject_migration ON ddl_command_start
            WHEN TAG IN ('ALTER TABLE') EXECUTE FUNCTION cli_reject_migration()
        """)
        )
    try:
        result = run_cli()
        assert result.returncode != 0, "CLI reported success after failed migration"
        assert "migration failed" in result.stderr
        assert FAILURE_MARKER not in result.stdout + result.stderr
        assert "Traceback" not in result.stdout + result.stderr
        assert not inspect(engine).has_table("alembic_version")
        rows = ledger(engine)
        identities = MigrationService.LEGACY_MIGRATION_IDENTITIES
        assert {name for name, _, _ in rows} == set(
            identities[: identities.index(FAILED_MIGRATION)]
        )
        assert all(success is True for _, success, _ in rows)
        return rows
    finally:
        with engine.begin() as connection:
            connection.execute(text("DROP EVENT TRIGGER cli_reject_migration"))
            connection.execute(text("DROP FUNCTION cli_reject_migration()"))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument(
        "--recover",
        action="store_true",
        help="exercise failure and retry (requires event trigger privileges)",
    )
    modes.add_argument(
        "--check-target",
        action="store_true",
        help="verify URL target selection (also requires empty streamvault_cli_conflict_migration_test)",
    )
    args = parser.parse_args()
    database_name = (
        "streamvault_cli_recovery_migration_test"
        if args.recover
        else "streamvault_cli_migration_test"
    )
    url = make_url(os.environ["DATABASE_URL"])
    if not (
        url.drivername in {"postgresql", "postgresql+psycopg"}
        and url.host in {"127.0.0.1", "localhost", "::1"}
        and url.database == database_name
        and not url.query
    ):
        raise SystemExit(
            "The CLI probe requires the dedicated disposable loopback database"
        )

    engine = create_engine(url.set(drivername="postgresql+psycopg"))
    try:
        assert not inspect(engine).get_table_names(), "CLI test database must be empty"
        assert run_cli(import_only=True).returncode == 0
        assert not inspect(engine).get_table_names(), (
            "Import unexpectedly mutated the database"
        )
        if args.recover:
            partial_ledger = fail_one_migration(engine)
            user_id = seed_user(engine)
            assert_cli_succeeds()
            original_ledger = assert_current(engine)
            assert set(partial_ledger) <= set(original_ledger), (
                "Retry rewrote previously applied migrations"
            )
            print(
                f"PASS: CLI failure was sanitized; retry preserved {len(partial_ledger)} prior ledger entries"
            )
        else:
            if args.check_target:
                assert_unambiguous_target(engine, url)
            else:
                assert_cli_succeeds()
            original_ledger = assert_current(engine)
            user_id = seed_user(engine)
        assert_cli_succeeds()
        assert assert_current(engine) == original_ledger
        assert_user(engine, user_id)
        print(
            f"PASS: CLI import, fresh schema, {len(original_ledger)} ledger entries, Alembic head, repeat and data preservation"
        )
    finally:
        engine.dispose()


if __name__ == "__main__":
    main()
