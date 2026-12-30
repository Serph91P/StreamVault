"""Opt-in recording contract on an empty, owned loopback PostgreSQL database.

Use a role and database with the same ``streamvault_test_*`` name, and confirm
that name with ``STREAMVAULT_POSTGRES_TEST_DISPOSABLE``.
"""

from __future__ import annotations

import asyncio
import os
from datetime import datetime, timedelta, timezone

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import ArgumentError
from sqlalchemy.orm import sessionmaker

from app.database import Base, get_db
from app.models import (
    Recording,
    Stream,
    Streamer,
    StreamerRecordingSettings,
    TwitchUpstreamLease,
    User,
)
from app.routes import recording as recording_routes
from tests.auth_helpers import admin_headers


class _MemoryCache:
    def __init__(self) -> None:
        self.values: dict[str, object] = {}

    def get(self, key: str):
        return self.values.get(key)

    def set(self, key: str, value: object, ttl: int | None = None) -> None:
        self.values[key] = value

    def delete(self, key: str) -> None:
        self.values.pop(key, None)


def _disposable_postgres_url(raw_url):
    try:
        url = make_url(raw_url)
    except ArgumentError, ValueError:
        pytest.fail("Expected a valid disposable PostgreSQL test URL", pytrace=False)
    if (
        url.get_backend_name() != "postgresql"
        or url.host not in {"127.0.0.1", "::1"}
        or url.query
        or not (url.database or "").startswith("streamvault_test_")
        or url.username != url.database
        or os.environ.get("STREAMVAULT_POSTGRES_TEST_DISPOSABLE") != url.database
    ):
        pytest.fail(
            "Expected an explicitly confirmed loopback PostgreSQL test URL without query options",
            pytrace=False,
        )
    return url.set(drivername="postgresql+psycopg", port=url.port or 5432)


@pytest.fixture
def recording_application(monkeypatch, tmp_path, request):
    raw_url = os.environ.get("STREAMVAULT_POSTGRES_TEST_URL")
    if not raw_url:
        pytest.skip("requires isolated STREAMVAULT_POSTGRES_TEST_URL")

    target = _disposable_postgres_url(raw_url)
    engine = create_engine(
        target,
        connect_args={"hostaddr": target.host, "options": "-c search_path=public"},
    )
    request.addfinalizer(engine.dispose)
    tables = [
        User.__table__,
        Streamer.__table__,
        Stream.__table__,
        Recording.__table__,
        StreamerRecordingSettings.__table__,
        TwitchUpstreamLease.__table__,
    ]
    with engine.begin() as connection:
        is_empty_owned_database = connection.execute(
            text("""
                SELECT pg_get_userbyid(datdba) = current_user
                  AND NOT EXISTS (
                      SELECT 1 FROM pg_namespace
                      WHERE nspname NOT IN ('information_schema', 'public')
                        AND left(nspname, 3) <> 'pg_'
                  )
                  AND NOT EXISTS (
                      SELECT 1 FROM pg_class WHERE relnamespace = 'public'::regnamespace
                  )
                FROM pg_database WHERE datname = current_database() AND datname = :name
            """),
            {"name": target.database},
        ).scalar_one_or_none()
        if not is_empty_owned_database:
            pytest.fail(
                "Recording contract requires an empty, owned PostgreSQL test database",
                pytrace=False,
            )
        # Never adopt pre-existing tables, including on a racing fixture setup.
        Base.metadata.create_all(connection, tables=tables, checkfirst=False)
    request.addfinalizer(lambda: Base.metadata.drop_all(engine, tables=tables))
    Session = sessionmaker(bind=engine, expire_on_commit=False)
    cache = _MemoryCache()
    application = FastAPI()
    application.include_router(recording_routes.router)

    def override_get_db():
        with Session() as db:
            yield db

    application.dependency_overrides[get_db] = override_get_db
    application.dependency_overrides[
        recording_routes.get_application_session_factory
    ] = lambda: Session
    application.dependency_overrides[recording_routes.get_recording_status_cache] = (
        lambda: cache
    )
    from app.config.settings import Settings
    from app.services.unified_image_service import UnifiedImageService
    from app.services.system.logging_service import LoggingService

    configuration = Settings(
        _env_file=None,
        ENVIRONMENT="test",
        DATABASE_URL=target.render_as_string(hide_password=False),
        RECORDING_DIRECTORY=str(tmp_path / "recordings"),
    )
    application.state.settings = configuration
    images = UnifiedImageService(settings=configuration, session_factory=Session)
    logs = LoggingService(logs_base_dir=str(tmp_path / "logs"), isolated=True)
    application.dependency_overrides[recording_routes.get_image_service] = lambda: images
    application.dependency_overrides[recording_routes.get_logging_service] = lambda: logs
    monkeypatch.setattr(recording_routes, "SessionLocal", Session)
    from app.utils import cache as cache_module

    monkeypatch.setattr(cache_module, "app_cache", cache)
    try:
        yield application, Session
    finally:
        asyncio.run(images.close())
        logs.close()


def test_postgres_priority_stays_compatible_without_activating_pending_handoff(
    recording_application,
):
    """The public wire value persists while legacy priority markers stay dormant."""
    application, Session = recording_application
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    with Session() as db:
        streamer = Streamer(twitch_id="postgres-contract-id", username="postgres-contract")
        db.add(streamer)
        db.flush()
        stream = Stream(
            streamer_id=streamer.id,
            title="Synthetic PostgreSQL recording",
            twitch_stream_id="postgres-contract-stream",
            started_at=now,
        )
        db.add(stream)
        db.flush()
        recording = Recording(
            stream_id=stream.id,
            start_time=now,
            status="recording",
            path="/synthetic/postgres-contract.ts",
        )
        db.add(recording)
        db.flush()
        db.add(
            TwitchUpstreamLease(
                channel_key="postgres-contract",
                recording_id=recording.id,
                purpose="RECORDING",
                state="ROTATING",
                generation=1,
                auth_key="synthetic-auth-key",
                auth_requested=True,
                anonymous_available=True,
                handoff_reason="awaiting_higher_priority_handoff",
                partial_recording_warning=True,
                reserved_at=now,
                heartbeat_at=now,
                expires_at=now + timedelta(minutes=5),
                created_at=now,
                updated_at=now,
            )
        )
        db.commit()
        streamer_id = streamer.id

    path = f"/api/recording/streamers/{streamer_id}"
    payload = {"streamer_id": streamer_id, "enabled": True, "twitch_auth_priority": -25}
    settings_for_streamer = select(StreamerRecordingSettings).where(
        StreamerRecordingSettings.streamer_id == streamer_id
    )
    with TestClient(application) as client:
        denied = client.post(path, json=payload)
        assert denied.status_code == 401
        with Session() as db:
            assert db.scalars(settings_for_streamer).one_or_none() is None

        headers = admin_headers(application, Session)
        saved = client.post(path, json=payload, headers=headers)
        active = client.get("/api/recording/active")

    assert saved.status_code == 200
    assert saved.json()["twitch_auth_priority"] == -25
    with Session() as db:
        assert db.scalars(settings_for_streamer).one().twitch_auth_priority == -25
    assert active.status_code == 200
    assert len(active.json()) == 1
    active_recording = active.json()[0]
    assert active_recording["duration"] == pytest.approx(0, abs=5)
    assert active_recording["started_at"] == now.replace(tzinfo=timezone.utc).isoformat()
    assert {key: value for key, value in active_recording.items() if key not in {"duration", "started_at"}} == {
        "id": 1,
        "stream_id": 1,
        "streamer_id": streamer_id,
        "streamer_name": "postgres-contract",
        "title": "Synthetic PostgreSQL recording",
        "file_path": "/synthetic/postgres-contract.ts",
        "status": "recording",
        "twitch_auth_priority": -25,
        "effective_auth_mode": "authenticated",
        "pending_handoff": False,
        "handoff_reason": "awaiting_higher_priority_handoff",
        "partial_recording_warning": True,
    }
