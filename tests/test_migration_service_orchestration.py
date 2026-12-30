import importlib
from types import SimpleNamespace

import pytest

migration_service = importlib.import_module("app.services.system.migration_service")


class _LockConnection:
    def __init__(self, events):
        self.events = events

    def __enter__(self):
        self.events.append("connection_opened")
        return self

    def __exit__(self, exc_type, exc_value, traceback):
        self.events.append("connection_closed")

    def execute(self, statement, parameters):
        sql = str(statement)
        assert parameters == {
            "lock_id": migration_service.MigrationService._POSTGRES_MIGRATION_LOCK_ID
        }
        if "pg_advisory_lock" in sql:
            self.events.append("lock_acquired")
        elif "pg_advisory_unlock" in sql:
            self.events.append("lock_released")
        else:
            raise AssertionError(f"Unexpected lock connection SQL: {sql}")


class _Engine:
    def __init__(self, dialect_name, events):
        self.dialect = SimpleNamespace(name=dialect_name)
        self.events = events

    def connect(self):
        if self.dialect.name != "postgresql":
            raise AssertionError("SQLite must not open a migration lock connection")
        return _LockConnection(self.events)


def test_postgres_lock_wraps_initialization_discovery_and_execution(monkeypatch):
    events = []
    monkeypatch.setattr(migration_service, "engine", _Engine("postgresql", events))
    monkeypatch.setattr(
        migration_service.MigrationService,
        "_alembic_revision",
        classmethod(lambda cls: None),
    )
    monkeypatch.setattr(
        migration_service.MigrationService,
        "_bridge_legacy_history_to_alembic",
        classmethod(lambda cls: events.append("alembic_bridge_stamped")),
    )
    monkeypatch.setattr(
        migration_service.MigrationService,
        "ensure_migrations_table",
        staticmethod(lambda: events.append("migrations_table_initialized")),
    )

    def run_pending(cls):
        events.append("applied_migrations_read")
        events.append("migrations_executed_and_recorded")
        return [("001_example.py", True, "ok")]

    monkeypatch.setattr(
        migration_service.MigrationService,
        "_run_pending_migrations",
        classmethod(run_pending),
    )

    assert migration_service.MigrationService.run_migrations() is True
    assert events == [
        "connection_opened",
        "lock_acquired",
        "migrations_table_initialized",
        "applied_migrations_read",
        "migrations_executed_and_recorded",
        "alembic_bridge_stamped",
        "lock_released",
        "connection_closed",
    ]


def test_postgres_lock_releases_when_migration_orchestration_raises(monkeypatch):
    events = []
    monkeypatch.setattr(migration_service, "engine", _Engine("postgresql", events))
    monkeypatch.setattr(
        migration_service.MigrationService,
        "_alembic_revision",
        classmethod(lambda cls: None),
    )

    def fail_initialization():
        events.append("migrations_table_failed")
        raise RuntimeError("migration initialization failed")

    monkeypatch.setattr(
        migration_service.MigrationService,
        "ensure_migrations_table",
        staticmethod(fail_initialization),
    )

    with pytest.raises(RuntimeError, match="migration initialization failed"):
        migration_service.MigrationService.run_migrations()

    assert events == [
        "connection_opened",
        "lock_acquired",
        "migrations_table_failed",
        "lock_released",
        "connection_closed",
    ]


@pytest.mark.parametrize("stop_at", ["busy", "acquire", "ddl", None])
def test_startup_migration_lock_stops_only_before_ddl(monkeypatch, stop_at):
    events = []
    stopping = False
    grants = iter([False, True])
    service = migration_service.MigrationService

    class Connection(_LockConnection):
        def execute(self, statement, parameters):
            nonlocal stopping
            if str(statement) == "SELECT pg_try_advisory_lock(:lock_id)":
                assert parameters == {"lock_id": service._POSTGRES_MIGRATION_LOCK_ID}
                granted = next(grants)
                events.append("lock_acquired" if granted else "lock_busy")
                stopping = stop_at == ("acquire" if granted else "busy")
                return SimpleNamespace(scalar_one=lambda: granted)
            return super().execute(statement, parameters)

        def rollback(self):
            events.append("rollback_busy_attempt")

    def upgrade(cls):
        nonlocal stopping
        events.append("ddl_started")
        stopping = stop_at == "ddl"
        events.append("ddl_finished")

    engine = SimpleNamespace(
        dialect=SimpleNamespace(name="postgresql"), connect=lambda: Connection(events)
    )
    monkeypatch.setattr(migration_service, "engine", engine)
    monkeypatch.setattr(migration_service, "sleep", lambda seconds: None)
    monkeypatch.setattr(
        service, "_alembic_revision", classmethod(lambda cls: "existing")
    )
    monkeypatch.setattr(service, "_upgrade_alembic", classmethod(upgrade))

    if stop_at in {"busy", "acquire"}:
        with pytest.raises(migration_service.MigrationStartupInterrupted):
            service.run_safe_migrations(should_stop=lambda: stopping)
    else:
        assert service.run_safe_migrations(should_stop=lambda: stopping) is True

    expected = ["connection_opened", "lock_busy", "rollback_busy_attempt"]
    if stop_at != "busy":
        expected += ["lock_acquired"]
        if stop_at != "acquire":
            expected += ["ddl_started", "ddl_finished"]
        expected += ["lock_released"]
    assert events == [*expected, "connection_closed"]


@pytest.mark.parametrize("failed_query", ["acquire", "release"])
def test_startup_lock_query_failure_is_visible_and_connection_is_not_leaked(
    monkeypatch, failed_query
):
    events = []
    service = migration_service.MigrationService

    class Connection(_LockConnection):
        def execute(self, statement, parameters):
            if str(statement) == "SELECT pg_try_advisory_lock(:lock_id)":
                events.append("acquire")
                if failed_query == "acquire":
                    raise OSError("acquire failed")
                return SimpleNamespace(scalar_one=lambda: True)
            assert str(statement) == "SELECT pg_advisory_unlock(:lock_id)"
            events.append("release")
            raise OSError("release failed")

        def invalidate(self):
            events.append("invalidated")

    monkeypatch.setattr(
        migration_service,
        "engine",
        SimpleNamespace(
            dialect=SimpleNamespace(name="postgresql"),
            connect=lambda: Connection(events),
        ),
    )
    monkeypatch.setattr(
        service, "_alembic_revision", classmethod(lambda cls: "existing")
    )
    monkeypatch.setattr(
        service, "_upgrade_alembic", classmethod(lambda cls: events.append("ddl"))
    )

    with pytest.raises(OSError, match=f"{failed_query} failed"):
        service.run_safe_migrations(should_stop=lambda: False)

    after_acquire = (
        [] if failed_query == "acquire" else ["ddl", "release", "invalidated"]
    )
    assert events == [
        "connection_opened",
        "acquire",
        *after_acquire,
        "connection_closed",
    ]


def test_sqlite_migration_orchestration_remains_unlocked(monkeypatch):
    events = []
    monkeypatch.setattr(migration_service, "engine", _Engine("sqlite", events))
    monkeypatch.setattr(
        migration_service.MigrationService,
        "_alembic_revision",
        classmethod(lambda cls: None),
    )
    monkeypatch.setattr(
        migration_service.MigrationService,
        "_bridge_legacy_history_to_alembic",
        classmethod(lambda cls: events.append("alembic_bridge_stamped")),
    )
    monkeypatch.setattr(
        migration_service.MigrationService,
        "ensure_migrations_table",
        staticmethod(lambda: events.append("migrations_table_initialized")),
    )

    def run_pending(cls):
        events.append("migrations_executed")
        return []

    monkeypatch.setattr(
        migration_service.MigrationService,
        "_run_pending_migrations",
        classmethod(run_pending),
    )

    assert migration_service.MigrationService.run_migrations() is True
    assert events == [
        "migrations_table_initialized",
        "migrations_executed",
        "alembic_bridge_stamped",
    ]


def test_existing_alembic_database_skips_legacy_runner(monkeypatch):
    events = []
    monkeypatch.setattr(migration_service, "engine", _Engine("sqlite", events))
    monkeypatch.setattr(
        migration_service.MigrationService,
        "_alembic_revision",
        classmethod(lambda cls: cls.ALEMBIC_LEGACY_BASELINE),
    )
    monkeypatch.setattr(
        migration_service.MigrationService,
        "_upgrade_alembic",
        classmethod(lambda cls: events.append("alembic_upgraded")),
    )
    monkeypatch.setattr(
        migration_service.MigrationService,
        "_run_pending_migrations",
        classmethod(lambda cls: pytest.fail("legacy runner must not be called")),
    )

    assert migration_service.MigrationService.run_migrations() is True
    assert events == ["alembic_upgraded"]
