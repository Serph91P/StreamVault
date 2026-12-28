"""Recording history index contract against the real PostgreSQL migration chain."""

import os
from uuid import uuid4

import psycopg
import pytest
from alembic import command
from sqlalchemy import create_engine, inspect
from sqlalchemy.engine import make_url
from sqlalchemy.exc import ProgrammingError

from app.models import Recording
from app.services.system.migration_service import MigrationService

INDEX = "idx_recordings_status_end_time"
COLUMNS = ["status", "end_time"]
PREDECESSOR = "20261116_eventsub"
REVISION = "20261228_recording_history"


@pytest.fixture
def migrations():
    url = os.environ.get("SV1206_POSTGRES_URL")
    if not url:
        pytest.skip("requires a disposable PostgreSQL cluster via SV1206_POSTGRES_URL")
    admin = create_engine(url, isolation_level="AUTOCOMMIT")
    database = "sv1206_" + uuid4().hex
    try:
        with admin.connect() as connection:
            connection.exec_driver_sql(f'CREATE DATABASE "{database}"')
        engine = create_engine(make_url(url).set(database=database))
        try:
            yield MigrationService.for_engine(engine)
        finally:
            engine.dispose()
            with admin.connect() as connection:
                connection.exec_driver_sql(f'DROP DATABASE "{database}"')
    finally:
        admin.dispose()


def _index_definitions(migrations):
    with migrations._engine().connect() as connection:
        return dict(
            connection.exec_driver_sql(
                "SELECT indexname, indexdef FROM pg_indexes "
                "WHERE schemaname = 'public' AND tablename = 'recordings'"
            ).all()
        )


def _assert_index(migrations):
    indexes = inspect(migrations._engine()).get_indexes("recordings")
    matching = [index for index in indexes if index["name"] == INDEX]
    assert len(matching) == 1, indexes
    index = matching[0]
    assert index["column_names"] == COLUMNS
    assert index["unique"] is False
    assert _index_definitions(migrations)[INDEX] == (
        f"CREATE INDEX {INDEX} ON public.recordings USING btree (status, end_time)"
    )


def test_model_declares_non_unique_recording_history_index():
    index = next((i for i in Recording.__table__.indexes if i.name == INDEX), None)
    assert index is not None
    assert list(index.columns.keys()) == COLUMNS
    assert index.unique is False


def test_fresh_migration_and_restart_create_one_recording_history_index(migrations):
    assert migrations.run_migrations() is True
    _assert_index(migrations)
    assert migrations._alembic_revision() == REVISION
    indexes = _index_definitions(migrations)
    assert migrations.run_migrations() is True
    assert migrations._alembic_revision() == REVISION
    assert _index_definitions(migrations) == indexes


@pytest.fixture
def predecessor(migrations):
    migrations.ensure_migrations_table()
    results = migrations._run_pending_migrations()
    assert len(results) == 48
    assert all(success for _, success, _ in results), results
    with migrations._engine().begin() as connection:
        config = migrations._alembic_config(connection)
        command.stamp(config, migrations.ALEMBIC_LEGACY_BASELINE)
        command.upgrade(config, PREDECESSOR)
        connection.exec_driver_sql(
            "INSERT INTO streamers (id,twitch_id,username) VALUES (1,'sv1206','sv1206')"
        )
        connection.exec_driver_sql(
            "INSERT INTO streams (id,streamer_id,twitch_stream_id) "
            "VALUES (1,1,'sv1206-stream')"
        )
        connection.exec_driver_sql(
            "INSERT INTO recordings (stream_id,start_time,end_time,status,path) VALUES "
            "(1,'2026-01-01','2026-01-02','completed','/synthetic/a.ts'), "
            "(1,'2026-01-01','2026-01-02','completed','/synthetic/b.ts'), "
            "(1,'2026-01-01',NULL,'completed','/synthetic/c.ts'), "
            "(1,'2026-01-01',NULL,'recording','/synthetic/d.ts')"
        )
    assert migrations._alembic_revision() == PREDECESSOR
    return migrations


def _recording_state(migrations):
    with migrations._engine().connect() as connection:
        return (
            connection.exec_driver_sql("SELECT * FROM recordings ORDER BY id").all(),
            connection.exec_driver_sql(
                "SELECT sequencename, last_value FROM pg_sequences "
                "WHERE schemaname = 'public' ORDER BY sequencename"
            ).all(),
            connection.exec_driver_sql(
                "SELECT last_value, is_called FROM recordings_id_seq"
            ).one(),
        )


def test_existing_recordings_and_indexes_survive_upgrade_downgrade_and_reupgrade(
    predecessor,
):
    state = _recording_state(predecessor)
    indexes = _index_definitions(predecessor)
    assert INDEX not in indexes

    def assert_upgraded():
        assert predecessor.run_migrations() is True
        _assert_index(predecessor)
        assert predecessor._alembic_revision() == REVISION
        current_indexes = _index_definitions(predecessor)
        del current_indexes[INDEX]
        assert current_indexes == indexes
        assert _recording_state(predecessor) == state

    assert_upgraded()
    with predecessor._engine().begin() as connection:
        command.downgrade(predecessor._alembic_config(connection), PREDECESSOR)
    assert predecessor._alembic_revision() == PREDECESSOR
    assert _index_definitions(predecessor) == indexes
    assert _recording_state(predecessor) == state
    assert_upgraded()


def test_conflicting_index_prevents_upgrade_until_removed(predecessor):
    indexes = _index_definitions(predecessor)
    state = _recording_state(predecessor)
    with predecessor._engine().begin() as connection:
        connection.exec_driver_sql(f"CREATE INDEX {INDEX} ON recordings (path)")
    with pytest.raises(ProgrammingError) as failure:
        predecessor.run_migrations()
    assert isinstance(failure.value.orig, psycopg.errors.DuplicateTable)
    assert predecessor._alembic_revision() == PREDECESSOR
    assert _index_definitions(predecessor) == {
        **indexes,
        INDEX: f"CREATE INDEX {INDEX} ON public.recordings USING btree (path)",
    }
    assert _recording_state(predecessor) == state

    with predecessor._engine().begin() as connection:
        connection.exec_driver_sql(f"DROP INDEX {INDEX}")
    assert predecessor.run_migrations() is True
    assert predecessor._alembic_revision() == REVISION
    _assert_index(predecessor)
    current_indexes = _index_definitions(predecessor)
    del current_indexes[INDEX]
    assert current_indexes == indexes
    assert _recording_state(predecessor) == state
