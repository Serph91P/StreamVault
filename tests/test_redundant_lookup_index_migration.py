"""PostgreSQL contract for the index cleanup following the history index."""

from concurrent.futures import ThreadPoolExecutor
from time import monotonic, sleep

import pytest
import test_recording_history_index_migration as history_tests
from alembic import command
from alembic.script import ScriptDirectory
from sqlalchemy.exc import DBAPIError

from app.services.system.migration_service import MigrationService

migrations = history_tests.migrations
predecessor = history_tests.predecessor

HISTORY = "20261228_recording_history"
CLEANUP = "20261229_redundant_lookups"
RECEIPT = "sv_20261229_dropped_lookup_indexes"
PAIRS = {
    "ix_api_keys_key_hash": "api_keys_key_hash_key",
    "idx_notification_settings_streamer_id": "notification_settings_streamer_id_key",
    "idx_notification_state_user_id": "notification_state_user_id_key",
    "ix_push_subscriptions_endpoint": "push_subscriptions_endpoint_key",
    "idx_sessions_token": "sessions_token_key",
    "idx_share_tokens_token": "share_tokens_token_key",
    "idx_stream_metadata_stream_id": "stream_metadata_stream_id_key",
    "idx_streamer_recording_settings_streamer_id": (
        "streamer_recording_settings_streamer_id_key"
    ),
    "idx_streamers_twitch_id": "streamers_twitch_id_key",
}


def test_cleanup_is_the_single_immediate_successor():
    scripts = ScriptDirectory.from_config(MigrationService._alembic_config())
    assert scripts.get_heads() == [CLEANUP]
    assert scripts.get_revision(CLEANUP).down_revision == HISTORY


def _migrate(migrations, target):
    with migrations._engine().begin() as connection:
        command.upgrade(migrations._alembic_config(connection), target)


def _indexes(migrations):
    with migrations._engine().connect() as connection:
        return dict(
            connection.exec_driver_sql(
                "SELECT indexname, indexdef FROM pg_indexes WHERE schemaname = 'public'"
            ).all()
        )


def test_fresh_start_and_repeat_run_the_real_legacy_chain(migrations):
    assert migrations.run_migrations() is True
    assert migrations._alembic_revision() == CLEANUP
    assert set(migrations.get_applied_migrations()) == set(
        migrations.LEGACY_MIGRATION_IDENTITIES
    )
    with migrations._engine().connect() as connection:
        assert (
            connection.exec_driver_sql(
                "SELECT count(*) FROM public.global_settings "
                "WHERE proxy_encryption_key IS NOT NULL"
            ).scalar_one()
            >= 1
        )
    indexes = _indexes(migrations)
    assert PAIRS.keys().isdisjoint(indexes)
    assert set(PAIRS.values()) <= indexes.keys()
    assert "idx_recordings_status_end_time" in indexes
    assert migrations.run_migrations() is True
    assert migrations._alembic_revision() == CLEANUP
    assert _indexes(migrations) == indexes


def test_upgrade_removes_only_the_nine_plains_and_downgrade_restores_them(predecessor):
    _migrate(predecessor, HISTORY)
    expected = _indexes(predecessor)
    assert PAIRS.keys() <= expected.keys()
    assert set(PAIRS.values()) <= expected.keys()
    assert predecessor.run_migrations() is True
    assert predecessor._alembic_revision() == CLEANUP
    after = {name: ddl for name, ddl in expected.items() if name not in PAIRS}
    assert _indexes(predecessor) == after
    assert predecessor.run_migrations() is True
    assert _indexes(predecessor) == after
    with predecessor._engine().begin() as connection:
        command.downgrade(predecessor._alembic_config(connection), HISTORY)
    assert predecessor._alembic_revision() == HISTORY
    assert _indexes(predecessor) == expected
    assert predecessor.run_migrations() is True
    assert _indexes(predecessor) == after


def test_drift_is_neither_dropped_nor_recreated(predecessor):
    _migrate(predecessor, HISTORY)
    with predecessor._engine().begin() as connection:
        for ddl in (
            "DROP INDEX public.ix_api_keys_key_hash",
            "CREATE UNIQUE INDEX ix_api_keys_key_hash ON public.api_keys (key_hash)",
            "DROP INDEX public.idx_sessions_token",
            "CREATE INDEX idx_sessions_token ON public.sessions (token DESC)",
            "DROP INDEX public.idx_streamers_twitch_id",
            "CREATE SCHEMA other",
            "CREATE TABLE other.streamers (twitch_id varchar(255) NOT NULL UNIQUE)",
            "CREATE INDEX idx_streamers_twitch_id ON other.streamers (twitch_id)",
            "ALTER TABLE public.push_subscriptions DROP CONSTRAINT push_subscriptions_endpoint_key",
            "COMMENT ON INDEX public.idx_share_tokens_token IS 'customized locally'",
            "CREATE UNIQUE INDEX replica_metadata ON public.stream_metadata (stream_id)",
            "ALTER TABLE public.stream_metadata REPLICA IDENTITY USING INDEX replica_metadata",
        ):
            connection.exec_driver_sql(ddl)
    expected = _indexes(predecessor)
    covers = {
        "idx_notification_settings_streamer_id",
        "idx_notification_state_user_id",
        "idx_streamer_recording_settings_streamer_id",
    }
    assert predecessor.run_migrations() is True
    assert _indexes(predecessor) == {
        name: ddl for name, ddl in expected.items() if name not in covers
    }
    with predecessor._engine().begin() as connection:
        command.downgrade(predecessor._alembic_config(connection), HISTORY)
        assert connection.exec_driver_sql(
            "SELECT to_regclass('other.idx_streamers_twitch_id') IS NOT NULL"
        ).scalar_one()
    assert _indexes(predecessor) == expected


def _schema_indexes(connection):
    return connection.exec_driver_sql(
        "SELECT schemaname, indexname, indexdef FROM pg_catalog.pg_indexes "
        "WHERE schemaname IN ('public', 'streamvault_fixture') ORDER BY 1, 2"
    ).all()


@pytest.mark.parametrize("public_twin", [False, True], ids=["no-public", "public-twin"])
def test_non_public_project_leaves_both_schemas_unchanged(predecessor, public_twin):
    _migrate(predecessor, HISTORY)
    engine = predecessor._engine()
    with engine.begin() as connection:
        connection.exec_driver_sql("ALTER SCHEMA public RENAME TO streamvault_fixture")
        if public_twin:
            connection.exec_driver_sql("CREATE SCHEMA public")
            connection.exec_driver_sql(
                "CREATE TABLE public.sessions (token varchar(255) NOT NULL UNIQUE)"
            )
            connection.exec_driver_sql(
                "CREATE INDEX idx_sessions_token ON public.sessions (token)"
            )
        database = engine.dialect.identifier_preparer.quote(engine.url.database)
        connection.exec_driver_sql(
            f"ALTER DATABASE {database} SET search_path TO streamvault_fixture"
        )
        expected = _schema_indexes(connection)
    engine.dispose()  # Apply the database-default search_path to the startup connection.
    assert predecessor._alembic_revision() == HISTORY
    for _ in range(2):
        assert predecessor.run_migrations() is True
        assert predecessor._alembic_revision() == CLEANUP
        with engine.connect() as connection:
            assert _schema_indexes(connection) == expected
            assert not connection.exec_driver_sql(
                "SELECT EXISTS (SELECT FROM pg_catalog.pg_class "
                "WHERE relname = 'sv_20261229_dropped_lookup_indexes')"
            ).scalar_one()
    with engine.begin() as connection:
        command.downgrade(predecessor._alembic_config(connection), HISTORY)
        assert _schema_indexes(connection) == expected
    assert predecessor._alembic_revision() == HISTORY


def test_shadowed_public_table_is_not_a_cleanup_target(predecessor):
    _migrate(predecessor, HISTORY)
    expected = _indexes(predecessor)
    with predecessor._engine().begin() as connection:
        connection.exec_driver_sql("CREATE SCHEMA streamvault_fixture")
        connection.exec_driver_sql(
            "CREATE TABLE streamvault_fixture.sessions (token varchar(255) NOT NULL UNIQUE)"
        )
        connection.exec_driver_sql(
            "CREATE INDEX idx_sessions_token ON streamvault_fixture.sessions (token)"
        )
        connection.exec_driver_sql(
            "SET LOCAL search_path TO streamvault_fixture, public"
        )
        before = _schema_indexes(connection)
        cfg = predecessor._alembic_config(connection)
        command.upgrade(cfg, CLEANUP)
        assert _schema_indexes(connection) == [
            row
            for row in before
            if row[0] != "public"
            or row[1] == "idx_sessions_token"
            or row[1] not in PAIRS
        ]
        command.downgrade(cfg, HISTORY)
        assert _schema_indexes(connection) == before
    assert _indexes(predecessor) == expected


def test_downgrade_refuses_a_receipt_moved_out_of_the_verified_schema(predecessor):
    _migrate(predecessor, HISTORY)
    assert predecessor.run_migrations() is True
    engine = predecessor._engine()
    with engine.begin() as connection:
        connection.exec_driver_sql("ALTER SCHEMA public RENAME TO streamvault_fixture")
        expected = _schema_indexes(connection)
    with pytest.raises(RuntimeError, match="rollback receipt is outside public"):
        with engine.begin() as connection:
            connection.exec_driver_sql("SET LOCAL search_path TO streamvault_fixture")
            command.downgrade(predecessor._alembic_config(connection), HISTORY)
    with engine.connect() as connection:
        assert _schema_indexes(connection) == expected
        assert (
            connection.exec_driver_sql(
                "SELECT version_num FROM streamvault_fixture.alembic_version"
            ).scalar_one()
            == CLEANUP
        )
        assert (
            set(
                connection.exec_driver_sql(
                    "SELECT dropped_indexes FROM streamvault_fixture.sv_20261229_dropped_lookup_indexes"
                ).scalar_one()
            )
            == PAIRS.keys()
        )
    with engine.begin() as connection:
        connection.exec_driver_sql("ALTER SCHEMA streamvault_fixture RENAME TO public")
        command.downgrade(predecessor._alembic_config(connection), HISTORY)
    assert predecessor._alembic_revision() == HISTORY
    assert PAIRS.keys() <= _indexes(predecessor).keys()


@pytest.mark.parametrize("direction", ["upgrade", "downgrade", "downgrade-with-legacy"])
def test_split_migration_scope_refuses_atomically(predecessor, direction):
    _migrate(predecessor, HISTORY)
    engine = predecessor._engine()
    original_indexes = _indexes(predecessor)
    upgrading = direction == "upgrade"
    moving_legacy = direction == "downgrade-with-legacy"
    search_path = (
        "streamvault_fixture" if moving_legacy else "streamvault_fixture, public"
    )
    if not upgrading:
        _migrate(predecessor, CLEANUP)
    cleaned_indexes = {
        name: ddl for name, ddl in original_indexes.items() if name not in PAIRS
    }
    assert _indexes(predecessor) == (original_indexes if upgrading else cleaned_indexes)

    def snapshot(connection):
        relations = connection.exec_driver_sql(
            "SELECT nspname, relname, c.oid, relfilenode FROM pg_catalog.pg_class c "
            "JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace "
            "WHERE nspname IN ('public', 'streamvault_fixture') ORDER BY 1, 2"
        ).all()
        receipt = (
            connection.exec_driver_sql(
                "SELECT dropped_indexes FROM public.sv_20261229_dropped_lookup_indexes"
            ).scalar_one()
            if not upgrading
            else None
        )
        return (
            relations,
            _schema_indexes(connection),
            receipt,
            connection.exec_driver_sql(
                "SELECT version_num FROM alembic_version"
            ).scalar_one(),
            connection.exec_driver_sql(
                "SELECT * FROM migrations ORDER BY script_name"
            ).all(),
            connection.exec_driver_sql(
                "SELECT * FROM public.recordings ORDER BY id"
            ).all(),
        )

    with engine.begin() as connection:
        connection.exec_driver_sql("CREATE SCHEMA streamvault_fixture")
        connection.exec_driver_sql(
            "ALTER TABLE public.alembic_version SET SCHEMA streamvault_fixture"
        )
        if moving_legacy:
            connection.exec_driver_sql(
                "ALTER TABLE public.migrations SET SCHEMA streamvault_fixture"
            )
        connection.exec_driver_sql(f"SET LOCAL search_path TO {search_path}")
        before = snapshot(connection)
    assert before[3] == (HISTORY if upgrading else CLEANUP)
    if not upgrading:
        assert set(before[2]) == PAIRS.keys()
    assert len(before[4]) == 48 and before[5]

    with pytest.raises(RuntimeError, match="Lookup-index migration scope is ambiguous"):
        with engine.begin() as connection:
            connection.exec_driver_sql(f"SET LOCAL search_path TO {search_path}")
            cfg = predecessor._alembic_config(connection)
            if upgrading:
                command.upgrade(cfg, CLEANUP)
            else:
                command.downgrade(cfg, HISTORY)
    with engine.begin() as connection:
        connection.exec_driver_sql(f"SET LOCAL search_path TO {search_path}")
        assert snapshot(connection) == before
        connection.exec_driver_sql(
            "ALTER TABLE streamvault_fixture.alembic_version SET SCHEMA public"
        )
        if moving_legacy:
            connection.exec_driver_sql(
                "ALTER TABLE streamvault_fixture.migrations SET SCHEMA public"
            )
        if not upgrading:
            connection.exec_driver_sql("SET LOCAL search_path TO public")
            command.downgrade(predecessor._alembic_config(connection), HISTORY)
    assert predecessor._alembic_revision() == HISTORY
    assert _indexes(predecessor) == original_indexes
    _migrate(predecessor, CLEANUP)
    assert predecessor._alembic_revision() == CLEANUP
    assert _indexes(predecessor) == cleaned_indexes


@pytest.mark.parametrize("drift", ["foreign-owner", "wrong-shape", "empty-history"])
def test_upgrade_refuses_legacy_homonym_atomically(predecessor, drift):
    _migrate(predecessor, HISTORY)
    engine = predecessor._engine()

    def snapshot(connection):
        return (
            connection.exec_driver_sql(
                "SELECT 'public.migrations'::regclass::oid, "
                "'public.saved_migrations'::regclass::oid, "
                f"to_regclass('public.{RECEIPT}')"
            ).one(),
            connection.exec_driver_sql("TABLE public.migrations").all(),
            connection.exec_driver_sql(
                "SELECT * FROM public.saved_migrations ORDER BY script_name"
            ).all(),
        )

    with engine.begin() as connection:
        connection.exec_driver_sql(
            "ALTER TABLE public.migrations RENAME TO saved_migrations"
        )
        if drift == "wrong-shape":
            connection.exec_driver_sql("CREATE TABLE public.migrations (other text)")
        else:
            connection.exec_driver_sql(
                "CREATE TABLE public.migrations (LIKE public.saved_migrations INCLUDING ALL)"
            )
            if drift == "foreign-owner":
                connection.exec_driver_sql(
                    "INSERT INTO public.migrations SELECT * FROM public.saved_migrations"
                )
                connection.exec_driver_sql(
                    "ALTER TABLE public.migrations OWNER TO pg_database_owner"
                )
        before = snapshot(connection)
    expected = _indexes(predecessor)
    assert PAIRS.keys() <= expected.keys() and before[0][2] is None
    assert len(before[2]) == 48
    with pytest.raises(RuntimeError, match="legacy history"):
        _migrate(predecessor, CLEANUP)
    assert predecessor._alembic_revision() == HISTORY
    assert _indexes(predecessor) == expected
    with engine.connect() as connection:
        assert snapshot(connection) == before


@pytest.mark.parametrize(
    "foreign_owner", [True, False], ids=["foreign-owner", "unmarked-copy"]
)
def test_downgrade_refuses_receipt_homonym_atomically(predecessor, foreign_owner):
    _migrate(predecessor, CLEANUP)
    engine = predecessor._engine()

    def snapshot(connection):
        return (
            connection.exec_driver_sql(
                f"SELECT 'public.{RECEIPT}'::regclass::oid, "
                "'public.saved_receipt'::regclass::oid"
            ).one(),
            connection.exec_driver_sql(
                f"SELECT dropped_indexes FROM public.{RECEIPT}"
            ).scalar_one(),
            connection.exec_driver_sql(
                "SELECT dropped_indexes FROM public.saved_receipt"
            ).scalar_one(),
            connection.exec_driver_sql(
                "SELECT * FROM public.migrations ORDER BY script_name"
            ).all(),
        )

    with engine.begin() as connection:
        connection.exec_driver_sql(
            f"ALTER TABLE public.{RECEIPT} RENAME TO saved_receipt"
        )
        connection.exec_driver_sql(
            f"CREATE TABLE public.{RECEIPT} (LIKE public.saved_receipt INCLUDING ALL)"
        )
        connection.exec_driver_sql(
            f"INSERT INTO public.{RECEIPT} VALUES (ARRAY[]::text[])"
        )
        if foreign_owner:
            connection.exec_driver_sql(
                f"ALTER TABLE public.{RECEIPT} OWNER TO pg_database_owner"
            )
        before = snapshot(connection)
    expected = _indexes(predecessor)
    assert PAIRS.keys().isdisjoint(expected)
    assert before[1] == [] and set(before[2]) == PAIRS.keys() and len(before[3]) == 48
    with pytest.raises(RuntimeError, match="rollback receipt identity"):
        with engine.begin() as connection:
            command.downgrade(predecessor._alembic_config(connection), HISTORY)
    assert predecessor._alembic_revision() == CLEANUP
    assert _indexes(predecessor) == expected
    with engine.begin() as connection:
        assert snapshot(connection) == before
        connection.exec_driver_sql(f"DROP TABLE public.{RECEIPT}")
        connection.exec_driver_sql(
            f"ALTER TABLE public.saved_receipt RENAME TO {RECEIPT}"
        )
        command.downgrade(predecessor._alembic_config(connection), HISTORY)
    assert predecessor._alembic_revision() == HISTORY
    assert PAIRS.keys() <= _indexes(predecessor).keys()


def test_downgrade_refuses_a_reused_name_without_partial_recreates(predecessor):
    _migrate(predecessor, HISTORY)
    assert predecessor.run_migrations() is True
    with predecessor._engine().begin() as connection:
        connection.exec_driver_sql(
            "CREATE INDEX idx_streamers_twitch_id ON public.streamers (username)"
        )
    expected = _indexes(predecessor)
    with pytest.raises(DBAPIError) as failure:
        with predecessor._engine().begin() as connection:
            command.downgrade(predecessor._alembic_config(connection), HISTORY)
    assert failure.value.orig.sqlstate == "42P07"
    assert predecessor._alembic_revision() == CLEANUP
    assert _indexes(predecessor) == expected


def test_replacement_committed_while_waiting_for_table_lock_is_retained(predecessor):
    _migrate(predecessor, HISTORY)
    expected = _indexes(predecessor)
    with ThreadPoolExecutor(max_workers=1) as pool:
        with predecessor._engine().begin() as blocker:
            blocker.exec_driver_sql("DROP INDEX public.idx_streamers_twitch_id")
            blocker.exec_driver_sql(
                "CREATE INDEX idx_streamers_twitch_id ON public.streamers (twitch_id DESC)"
            )
            pending = pool.submit(predecessor.run_migrations)
            deadline = monotonic() + 5
            while not blocker.exec_driver_sql(
                "SELECT EXISTS (SELECT FROM pg_locks WHERE NOT granted "
                "AND relation = 'public.streamers'::regclass "
                "AND mode = 'AccessExclusiveLock')"
            ).scalar_one():
                assert monotonic() < deadline, "upgrade never queued for the table lock"
                sleep(0.01)
        assert pending.result() is True
    assert predecessor._alembic_revision() == CLEANUP
    changed = "idx_streamers_twitch_id"
    after = {name: ddl for name, ddl in expected.items() if name not in PAIRS}
    after[changed] = expected[changed].replace("(twitch_id)", "(twitch_id DESC)")
    assert _indexes(predecessor) == after
    with predecessor._engine().begin() as connection:
        command.downgrade(predecessor._alembic_config(connection), HISTORY)
    assert _indexes(predecessor) == {**expected, changed: after[changed]}


@pytest.mark.parametrize(
    "hold_lock",
    [
        "SELECT 1 FROM public.streamers LIMIT 1",
        "COMMENT ON INDEX public.idx_streamers_twitch_id IS 'uncommitted comment'",
    ],
    ids=["table-reader", "index-metadata-writer"],
)
def test_failed_lock_rolls_back_index_and_revision_changes(predecessor, hold_lock):
    _migrate(predecessor, HISTORY)
    expected = _indexes(predecessor)
    with predecessor._engine().begin() as blocker:
        blocker.exec_driver_sql(hold_lock)
        with pytest.raises(DBAPIError) as failure:
            with predecessor._engine().begin() as connection:
                connection.exec_driver_sql("SET LOCAL lock_timeout = '250ms'")
                command.upgrade(predecessor._alembic_config(connection), CLEANUP)
        assert failure.value.orig.sqlstate == "55P03"
        assert _indexes(predecessor) == expected
        assert predecessor._alembic_revision() == HISTORY
        blocker.rollback()
    assert predecessor.run_migrations() is True
    assert _indexes(predecessor).keys() == expected.keys() - PAIRS.keys()
