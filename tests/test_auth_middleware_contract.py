"""End-to-end compatibility contracts for JWT and legacy authentication."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import jwt
import pytest
from fastapi import Depends, FastAPI, WebSocket
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool
from starlette.websockets import WebSocketDisconnect

from app.database import Base
from app.models import ApiKey, RefreshToken, Session, User
from app.services.core.auth_service import AuthService
from app.services.core.api_key_service import ApiKeyService
from app.dependencies import (
    get_application_session_factory,
    get_auth_service,
    get_current_user,
    get_db,
    get_video_catalog_service,
    get_websocket_manager,
    require_scopes,
)
from app.middleware.auth import AuthMiddleware
from app.routes import admin as admin_routes
from app.routes import api_keys as api_key_routes
from app.routes import auth as auth_routes
from app.routes import settings as settings_routes
from app.routes import videos as video_routes


@pytest.fixture
def auth_stack(monkeypatch):
    settings = SimpleNamespace(
        AUTH_JWT_SECRET="middleware-test-secret-which-is-long-enough-to-be-secure-123456",
        AUTH_JWT_ALGORITHM="HS256",
        AUTH_JWT_ISSUER="streamvault-test",
        AUTH_JWT_AUDIENCE="streamvault-test-api",
        AUTH_ACCESS_TOKEN_MINUTES=15,
        AUTH_REFRESH_TOKEN_HOURS=24,
        AUTH_REFRESH_FAMILY_MAX_HOURS=168,
        USE_SECURE_COOKIES=False,
    )
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(
        engine,
        tables=[
            User.__table__,
            RefreshToken.__table__,
            Session.__table__,
            ApiKey.__table__,
        ],
    )
    SessionFactory = sessionmaker(bind=engine, expire_on_commit=False)

    with SessionFactory() as db:
        service = AuthService(db, settings=settings)
        user = User(
            username="middleware-admin",
            password=service.hash_password("correct horse"),
            is_admin=True,
            is_active=True,
        )
        db.add(user)
        db.commit()
        user_id = user.id
        legacy_token = asyncio.run(service.create_session(user.id))
        _, api_key = ApiKeyService(db).create(user.id, "middleware contract")

    def get_test_db():
        db = SessionFactory()
        try:
            yield db
        finally:
            db.close()

    def get_test_auth_service():
        return AuthService(SessionFactory(), settings=settings)

    import app.middleware.auth as auth_middleware

    monkeypatch.setattr(auth_middleware, "SessionLocal", SessionFactory)
    monkeypatch.setattr(
        auth_middleware,
        "AuthService",
        lambda db: AuthService(db, settings=settings),
    )

    app = FastAPI(openapi_url="/api/openapi.json")
    app.state.settings = settings
    app.dependency_overrides[get_application_session_factory] = lambda: SessionFactory
    app.include_router(auth_routes.router, prefix="/auth")
    app.include_router(api_key_routes.router)
    app.include_router(video_routes.router)

    @app.get("/api/settings")
    async def settings_endpoint(
        user=Depends(get_current_user),
        _identity=Depends(require_scopes("settings:read")),
    ):
        return {"user_id": user.id}

    @app.get("/api/api-key-compatible")
    async def api_key_compatible_endpoint():
        return {"ok": True}

    @app.get("/api/openapi.json-suffix")
    async def protected_openapi_lookalike():
        return {"protected": True}

    @app.websocket("/ws")
    async def websocket_endpoint(websocket: WebSocket):
        await websocket.accept()
        await websocket.send_json({"ok": True})
        await websocket.close()

    app.include_router(settings_routes.router)
    app.include_router(admin_routes.router)
    app.dependency_overrides[get_db] = get_test_db
    app.dependency_overrides[get_auth_service] = get_test_auth_service
    app.dependency_overrides[get_video_catalog_service] = lambda: SimpleNamespace(
        list_all_videos=lambda: []
    )
    app.dependency_overrides[get_websocket_manager] = lambda: SimpleNamespace(
        send_notification=lambda _notification: asyncio.sleep(0)
    )
    app.add_middleware(AuthMiddleware)

    try:
        yield app, settings, SessionFactory, user_id, legacy_token, api_key
    finally:
        Base.metadata.drop_all(
            engine,
            tables=[
                ApiKey.__table__,
                Session.__table__,
                RefreshToken.__table__,
                User.__table__,
            ],
        )
        engine.dispose()


def _access_token(
    settings,
    user_id: int,
    *,
    expires_at: datetime | None = None,
    scopes: list[str] | None = None,
) -> str:
    now = datetime.now(timezone.utc)
    return jwt.encode(
        {
            "sub": str(user_id),
            "typ": "access",
            "jti": "middleware-contract",
            "iat": now,
            "nbf": now,
            "exp": expires_at or now + timedelta(minutes=5),
            "iss": settings.AUTH_JWT_ISSUER,
            "aud": settings.AUTH_JWT_AUDIENCE,
            "roles": ["admin"],
            "scp": ["settings:read"] if scopes is None else scopes,
        },
        settings.AUTH_JWT_SECRET,
        algorithm="HS256",
    )


def _set_jwt_auth(client: TestClient, settings, user_id: int, mode: str) -> dict:
    token = _access_token(settings, user_id)
    if mode == "cookie":
        client.cookies.set("access_token", token)
        return {"accept": "application/json"}
    return {
        "accept": "application/json",
        "Authorization": f"Bearer {token}",
    }


def test_rate_limit_budget_binds_to_verified_owner_across_credentials(
    auth_stack, monkeypatch
):
    from app.config.settings import settings as limiter_settings
    from app.middleware_all import AdaptiveLimiter, rate_limit_middleware

    _, token_settings, session_factory, user_id, legacy, api_key = auth_stack
    with session_factory() as db:
        service = AuthService(db, settings=token_settings)
        another = User(
            username="second-limiter-user",
            password=service.hash_password("other horse"),
            is_admin=True,
            is_active=True,
        )
        db.add(another)
        db.commit()
        _, another_key = ApiKeyService(db).create(another.id, "second owner")

    monkeypatch.setattr(limiter_settings, "RATE_LIMIT_ENABLED", True)
    monkeypatch.setattr(limiter_settings, "RATE_LIMIT_MAX_WAIT_MS", 0)

    app = FastAPI()

    @app.get("/api/rate-limit-probe")
    async def probe():
        return {"ok": True}

    limiter = AdaptiveLimiter()
    monkeypatch.setattr(limiter, "_route_params", lambda path, method: (1, 0.001))
    app.state.rate_limiter = limiter
    app.middleware("http")(rate_limit_middleware)
    app.add_middleware(AuthMiddleware)

    with TestClient(app, client=("198.51.100.8", 50000)) as client:
        assert (
            client.get(
                "/api/rate-limit-probe", headers={"X-API-Key": api_key}
            ).status_code
            == 200
        )
        assert (
            client.get(
                "/api/rate-limit-probe",
                headers={
                    "Authorization": f"Bearer {_access_token(token_settings, user_id)}"
                },
            ).status_code
            == 429
        )
        assert (
            client.get(
                "/api/rate-limit-probe", headers={"Authorization": f"Bearer {legacy}"}
            ).status_code
            == 429
        )
        assert (
            client.get(
                "/api/rate-limit-probe",
                headers={"Authorization": f"ApiKey {another_key}"},
            ).status_code
            == 200
        )

    assert len(limiter._buckets) == 2


@pytest.mark.parametrize("mode", ["cookie", "bearer"])
def test_jwt_can_list_api_keys(auth_stack, mode):
    app, settings, _SessionFactory, user_id, _legacy_token, _api_key = auth_stack

    with TestClient(app) as client:
        response = client.get(
            "/api/api-keys", headers=_set_jwt_auth(client, settings, user_id, mode)
        )

    assert response.status_code == 200
    assert [record["name"] for record in response.json()] == ["middleware contract"]
    assert all("key" not in record for record in response.json())


@pytest.mark.parametrize("mode", ["cookie", "bearer"])
def test_jwt_can_create_api_key_without_leaking_it_in_list(auth_stack, mode):
    app, settings, _SessionFactory, user_id, _legacy_token, _api_key = auth_stack

    with TestClient(app) as client:
        headers = _set_jwt_auth(client, settings, user_id, mode)
        created = client.post(
            "/api/api-keys", headers=headers, json={"name": "new contract key"}
        )
        listed = client.get("/api/api-keys", headers=headers)

    assert created.status_code == 201
    raw_key = created.json()["key"]
    assert raw_key.startswith("sv_")
    assert "key_hash" not in created.json()
    assert listed.status_code == 200
    assert all("key" not in record for record in listed.json())
    assert raw_key not in listed.text


@pytest.mark.parametrize("mode", ["cookie", "bearer"])
def test_jwt_owner_can_revoke_api_key(auth_stack, mode):
    app, settings, SessionFactory, user_id, _legacy_token, _api_key = auth_stack
    with SessionFactory() as db:
        key_id = db.query(ApiKey.id).filter_by(user_id=user_id).scalar()

    with TestClient(app) as client:
        response = client.delete(
            f"/api/api-keys/{key_id}",
            headers=_set_jwt_auth(client, settings, user_id, mode),
        )

    assert response.status_code == 204
    with SessionFactory() as db:
        assert db.query(ApiKey).filter_by(id=key_id).one().revoked_at is not None


@pytest.mark.parametrize(
    ("header_name", "header_prefix", "revoked"),
    [
        ("X-API-Key", "", False),
        ("Authorization", "ApiKey ", False),
        ("X-API-Key", "", True),
        ("Authorization", "ApiKey ", True),
    ],
)
def test_api_key_credentials_cannot_manage_api_keys(
    auth_stack, header_name, header_prefix, revoked
):
    app, _settings, SessionFactory, user_id, _legacy_token, active_key = auth_stack
    presented_key = active_key
    if revoked:
        with SessionFactory() as db:
            record, presented_key = ApiKeyService(db).create(user_id, "revoked key")
            assert ApiKeyService(db).revoke(record.id, user_id=user_id)

    with TestClient(app) as client:
        response = client.get(
            "/api/api-keys",
            headers={
                "accept": "application/json",
                header_name: f"{header_prefix}{presented_key}",
            },
        )

    assert response.status_code == 401


def test_disabled_jwt_owner_cannot_manage_api_keys(auth_stack):
    app, settings, SessionFactory, user_id, _legacy_token, _api_key = auth_stack
    with SessionFactory() as db:
        db.query(User).filter_by(id=user_id).update({User.is_active: False})
        db.commit()

    with TestClient(app) as client:
        response = client.get(
            "/api/api-keys",
            headers=_set_jwt_auth(client, settings, user_id, "bearer"),
        )

    assert response.status_code == 401


def test_jwt_owner_cannot_revoke_another_users_api_key(auth_stack):
    app, settings, SessionFactory, user_id, _legacy_token, _api_key = auth_stack
    with SessionFactory() as db:
        other_user = User(
            username="other-api-key-owner",
            password="not-used",
            is_admin=False,
            is_active=True,
        )
        db.add(other_user)
        db.commit()
        other_key, _raw_key = ApiKeyService(db).create(other_user.id, "other key")
        other_key_id = other_key.id

    with TestClient(app) as client:
        response = client.delete(
            f"/api/api-keys/{other_key_id}",
            headers=_set_jwt_auth(client, settings, user_id, "bearer"),
        )

    assert response.status_code == 404
    with SessionFactory() as db:
        assert db.query(ApiKey).filter_by(id=other_key_id).one().revoked_at is None


def test_login_access_cookie_and_bearer_jwt_reach_protected_settings(auth_stack):
    app, settings, _SessionFactory, user_id, _legacy_token, _api_key = auth_stack

    with TestClient(app) as client:
        login = client.post(
            "/auth/login",
            json={"username": "middleware-admin", "password": "correct horse"},
        )
        cookie_response = client.get(
            "/api/settings", headers={"accept": "application/json"}
        )

    assert login.status_code == 200
    assert "access_token" in login.cookies
    assert cookie_response.status_code == 200
    assert cookie_response.json() == {"user_id": user_id}

    with TestClient(app) as client:
        bearer_response = client.get(
            "/api/settings",
            headers={
                "accept": "application/json",
                "Authorization": f"Bearer {_access_token(settings, user_id)}",
            },
        )

    assert bearer_response.status_code == 200
    assert bearer_response.json() == {"user_id": user_id}


def test_fresh_jwt_login_can_check_session_list_library_and_keepalive(auth_stack):
    app, _settings, _SessionFactory, _user_id, _legacy_token, _api_key = auth_stack

    with TestClient(app) as client:
        login = client.post(
            "/auth/login",
            json={"username": "middleware-admin", "password": "correct horse"},
        )
        checked = client.get("/auth/check", headers={"accept": "application/json"})
        library = client.get("/api/videos", headers={"accept": "application/json"})
        keepalive = client.post(
            "/auth/keepalive", headers={"accept": "application/json"}
        )

    assert login.status_code == 200
    assert "access_token" in login.cookies
    assert "session" not in login.cookies
    assert checked.status_code == 200
    assert checked.json() == {"authenticated": True}
    assert library.status_code == 200
    assert library.json() == []
    assert keepalive.status_code == 200
    assert keepalive.json() == {"ok": True}


def test_fresh_jwt_login_reaches_authenticated_media_contract(
    auth_stack, monkeypatch, tmp_path
):
    """JWT cookies must work for every player route without minting a legacy session."""
    app, _settings, _SessionFactory, _user_id, _legacy_token, _api_key = auth_stack
    media_file = tmp_path / "recording.mp4"
    media_file.write_bytes(b"synthetic-media")
    thumbnail = tmp_path / "recording-thumb.jpg"
    thumbnail.write_bytes(b"synthetic-thumbnail")
    chapters = tmp_path / "recording.vtt"
    chapters.write_text(
        "WEBVTT\n\n00:00:00.000 --> 00:00:04.000\nOpening\n",
        encoding="utf-8",
    )
    from app.models import Stream, Streamer, StreamMetadata

    Base.metadata.create_all(_SessionFactory.kw["bind"])
    with _SessionFactory() as db:
        channel = Streamer(username="synthetic-media", twitch_id="synthetic-media")
        db.add(channel)
        db.flush()
        db.add(
            Stream(
                id=1,
                streamer_id=channel.id,
                title="Synthetic recording",
                recording_path=str(media_file),
            )
        )
        db.flush()
        db.add(StreamMetadata(stream_id=1, chapters_vtt_path=str(chapters)))
        db.commit()
    _settings.BASE_URL = "https://test.invalid"
    _settings.RECORDING_DIRECTORY = str(tmp_path)
    monkeypatch.setattr(
        video_routes,
        "validate_path_security",
        lambda path, _mode, *, recording_directory=None: path,
    )
    monkeypatch.setattr(video_routes, "validate_file_type", lambda *_args: None)
    monkeypatch.setattr(video_routes, "get_recordings_directory", lambda: str(tmp_path))

    with TestClient(app) as client:
        login = client.post(
            "/auth/login",
            json={"username": "middleware-admin", "password": "correct horse"},
        )
        thumbnail_response = client.get("/api/videos/1/thumbnail")
        chapters_response = client.get("/api/videos/1/chapters")
        share_response = client.post("/api/videos/1/share-token")
        stream_response = client.get(
            "/api/videos/1/stream", headers={"Range": "bytes=0-8"}
        )

    assert login.status_code == 200
    assert "access_token" in login.cookies
    assert "refresh_token" in login.cookies
    assert "session" not in login.cookies
    assert thumbnail_response.status_code == 200
    assert thumbnail_response.content == b"synthetic-thumbnail"
    assert chapters_response.status_code == 200
    assert chapters_response.json() == [
        {
            "id": 1,
            "start": 0.0,
            "end": 4.0,
            "title": "Opening",
            "category_name": None,
        }
    ]
    assert share_response.status_code == 200
    assert share_response.json()["share_url"].startswith(
        "https://test.invalid/api/videos/public/1?token="
    )
    assert stream_response.status_code == 206
    assert stream_response.content == b"synthetic"


def test_library_keeps_missing_invalid_expired_and_api_key_auth_fail_closed(auth_stack):
    app, settings, _SessionFactory, user_id, _legacy_token, api_key = auth_stack

    with TestClient(app) as client:
        missing = client.get("/api/videos", headers={"accept": "application/json"})
        client.cookies.set("access_token", "not-a-jwt")
        invalid = client.get("/api/videos", headers={"accept": "application/json"})
        client.cookies.set(
            "access_token",
            _access_token(
                settings,
                user_id,
                expires_at=datetime.now(timezone.utc) - timedelta(seconds=1),
            ),
        )
        expired = client.get("/api/videos", headers={"accept": "application/json"})

    with TestClient(app) as client:
        api_key_only = client.get(
            "/api/videos",
            headers={"accept": "application/json", "X-API-Key": api_key},
        )
        no_scope = client.get(
            "/api/settings",
            headers={
                "accept": "application/json",
                "Authorization": f"Bearer {_access_token(settings, user_id, scopes=[])}",
            },
        )

    assert missing.status_code == 401
    assert invalid.status_code == 401
    assert expired.status_code == 401
    assert api_key_only.status_code == 401
    assert no_scope.status_code == 403


def test_invalid_expired_and_disabled_jwts_fail_closed(auth_stack):
    app, settings, SessionFactory, user_id, _legacy_token, _api_key = auth_stack

    with TestClient(app) as client:
        client.cookies.set("access_token", "not-a-jwt")
        malformed = client.get("/api/settings", headers={"accept": "application/json"})
        malformed_bearer = client.get(
            "/api/settings",
            headers={"accept": "application/json", "Authorization": "Bearer not-a-jwt"},
        )
        client.cookies.set(
            "access_token",
            _access_token(
                settings,
                user_id,
                expires_at=datetime.now(timezone.utc) - timedelta(seconds=1),
            ),
        )
        expired = client.get("/api/settings", headers={"accept": "application/json"})

    with SessionFactory() as db:
        db.query(User).filter_by(id=user_id).update({User.is_active: False})
        db.commit()

    with TestClient(app) as client:
        disabled = client.get(
            "/api/settings",
            headers={
                "accept": "application/json",
                "Authorization": f"Bearer {_access_token(settings, user_id)}",
            },
        )

    assert malformed.status_code == 401
    assert malformed_bearer.status_code == 401
    assert expired.status_code == 401
    assert disabled.status_code == 401


def test_legacy_session_and_api_key_remain_compatible(auth_stack):
    app, _settings, _SessionFactory, user_id, legacy_token, api_key = auth_stack

    with TestClient(app) as client:
        client.cookies.set("session", legacy_token)
        legacy = client.get("/api/settings", headers={"accept": "application/json"})
        legacy_library = client.get(
            "/api/videos", headers={"accept": "application/json"}
        )
        legacy_management = client.get(
            "/api/api-keys", headers={"accept": "application/json"}
        )

    with TestClient(app) as client:
        legacy_bearer = client.get(
            "/api/settings",
            headers={
                "accept": "application/json",
                "Authorization": f"Bearer {legacy_token}",
            },
        )
        legacy_bearer_management = client.get(
            "/api/api-keys",
            headers={
                "accept": "application/json",
                "Authorization": f"Bearer {legacy_token}",
            },
        )

    with TestClient(app) as client:
        api_key_response = client.get(
            "/api/api-key-compatible",
            headers={"accept": "application/json", "X-API-Key": api_key},
        )
        invalid_api_key_response = client.get(
            "/api/api-key-compatible",
            headers={
                "accept": "application/json",
                "X-API-Key": "sv_invalid_middleware_contract",
            },
        )

    assert legacy.status_code == 200
    assert legacy.json() == {"user_id": user_id}
    assert legacy_library.status_code == 200
    assert legacy_library.json() == []
    assert legacy_management.status_code == 200
    assert legacy_bearer.status_code == 200
    assert legacy_bearer.json() == {"user_id": user_id}
    assert legacy_bearer_management.status_code == 200
    assert api_key_response.status_code == 200
    assert api_key_response.json() == {"ok": True}
    assert invalid_api_key_response.status_code == 401
    assert invalid_api_key_response.json() == {
        "error": "Authentication required",
        "redirect": "/auth/login",
    }


def test_api_keys_bind_current_owner_policy_for_sensitive_settings_routes(auth_stack):
    app, _settings, SessionFactory, user_id, _legacy_token, admin_key = auth_stack

    with SessionFactory() as db:
        service = AuthService(
            db,
            settings=SimpleNamespace(
                AUTH_JWT_SECRET="middleware-test-secret-which-is-long-enough-to-be-secure-123456",
                AUTH_JWT_ALGORITHM="HS256",
                AUTH_JWT_ISSUER="streamvault-test",
                AUTH_JWT_AUDIENCE="streamvault-test-api",
                AUTH_ACCESS_TOKEN_MINUTES=15,
            ),
        )
        standard_user = User(
            username="middleware-user",
            password=service.hash_password("correct horse"),
            is_admin=False,
            is_active=True,
        )
        db.add(standard_user)
        db.commit()
        _, standard_key = ApiKeyService(db).create(standard_user.id, "standard key")

    headers = {"accept": "application/json"}
    with TestClient(app) as client:
        admin = client.post(
            "/api/settings/test-websocket-notification",
            headers=headers | {"X-API-Key": admin_key},
        )
        non_admin = client.post(
            "/api/settings/test-websocket-notification",
            headers=headers | {"X-API-Key": standard_key},
        )

    with SessionFactory() as db:
        db.query(User).filter_by(id=user_id).update({User.is_active: False})
        db.commit()

    with TestClient(app) as client:
        disabled_owner = client.post(
            "/api/settings/test-websocket-notification",
            headers=headers | {"X-API-Key": admin_key},
        )

    assert admin.status_code == 200
    assert non_admin.status_code == 403
    assert disabled_owner.status_code == 401


def test_api_key_service_rejects_expired_records(auth_stack):
    _app, _settings, SessionFactory, user_id, _legacy_token, _api_key = auth_stack

    with SessionFactory() as db:
        record, expired_key = ApiKeyService(db).create(user_id, "expired key")
        record.expires_at = datetime.now(timezone.utc) - timedelta(seconds=1)
        db.commit()

        assert ApiKeyService(db).validate(expired_key) is None


def test_openapi_is_public_json_without_a_login_redirect(auth_stack):
    app, _settings, _SessionFactory, _user_id, _legacy_token, _api_key = auth_stack

    with TestClient(app) as client:
        response = client.get("/api/openapi.json", follow_redirects=False)

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("application/json")
    assert "location" not in response.headers
    assert "openapi" in response.json()


def test_only_the_exact_openapi_document_path_is_public(auth_stack):
    app, _settings, _SessionFactory, _user_id, _legacy_token, _api_key = auth_stack

    with TestClient(app) as client:
        response = client.get(
            "/api/openapi.json-suffix",
            headers={"accept": "application/json"},
            follow_redirects=False,
        )

    assert response.status_code == 401
    assert response.json() == {
        "error": "Authentication required",
        "redirect": "/auth/login",
    }


def test_api_key_admin_routes_require_an_active_admin_owner(auth_stack):
    app, _settings, SessionFactory, user_id, _legacy_token, admin_key = auth_stack

    with SessionFactory() as db:
        service = AuthService(
            db,
            settings=SimpleNamespace(
                AUTH_JWT_SECRET="middleware-test-secret-which-is-long-enough-to-be-secure-123456",
                AUTH_JWT_ALGORITHM="HS256",
                AUTH_JWT_ISSUER="streamvault-test",
                AUTH_JWT_AUDIENCE="streamvault-test-api",
                AUTH_ACCESS_TOKEN_MINUTES=15,
            ),
        )
        standard_user = User(
            username="middleware-admin-route-user",
            password=service.hash_password("correct horse"),
            is_admin=False,
            is_active=True,
        )
        db.add(standard_user)
        db.commit()
        _, standard_key = ApiKeyService(db).create(
            standard_user.id, "standard admin key"
        )

    headers = {"accept": "application/json"}
    with TestClient(app) as client:
        admin = client.get(
            "/api/admin/tests/available",
            headers=headers | {"X-API-Key": admin_key},
        )
        non_admin = client.get(
            "/api/admin/tests/available",
            headers=headers | {"X-API-Key": standard_key},
        )

    with SessionFactory() as db:
        db.query(User).filter_by(id=user_id).update({User.is_active: False})
        db.commit()

    with TestClient(app) as client:
        disabled_owner = client.get(
            "/api/admin/tests/available",
            headers=headers | {"X-API-Key": admin_key},
        )

    assert admin.status_code == 200
    assert non_admin.status_code == 403
    assert disabled_owner.status_code == 401


def test_websocket_accepts_access_cookie_or_bearer_and_rejects_invalid_jwt(auth_stack):
    app, settings, _SessionFactory, user_id, legacy_token, _api_key = auth_stack
    token = _access_token(settings, user_id)

    with TestClient(app) as client:
        with client.websocket_connect(
            "/ws", headers={"Cookie": f"access_token={token}"}
        ) as websocket:
            assert websocket.receive_json() == {"ok": True}

    with TestClient(app) as client:
        with client.websocket_connect(
            "/ws", headers={"Authorization": f"Bearer {token}"}
        ) as websocket:
            assert websocket.receive_json() == {"ok": True}

    with TestClient(app) as client:
        with client.websocket_connect(
            "/ws", headers={"Authorization": f"Bearer {legacy_token}"}
        ) as websocket:
            assert websocket.receive_json() == {"ok": True}

    with TestClient(app) as client:
        with pytest.raises(WebSocketDisconnect) as rejected:
            with client.websocket_connect(
                "/ws", headers={"Authorization": "Bearer invalid"}
            ) as websocket:
                websocket.receive_json()

    assert rejected.value.code == 4001


def test_expired_access_cookie_can_reach_refresh_endpoint(auth_stack):
    app, settings, _SessionFactory, user_id, _legacy_token, _api_key = auth_stack

    with TestClient(app) as client:
        login = client.post(
            "/auth/login",
            json={"username": "middleware-admin", "password": "correct horse"},
        )
        client.cookies.set(
            "access_token",
            _access_token(
                settings,
                user_id,
                expires_at=datetime.now(timezone.utc) - timedelta(seconds=1),
            ),
        )
        refresh = client.post("/auth/refresh", headers={"accept": "application/json"})

    assert login.status_code == 200
    assert refresh.status_code == 200
    assert "access_token" in refresh.cookies


def test_auth_check_rejects_a_disabled_jwt_subject(auth_stack):
    app, settings, SessionFactory, user_id, _legacy_token, _api_key = auth_stack

    with SessionFactory() as db:
        db.query(User).filter_by(id=user_id).update({User.is_active: False})
        db.commit()

    with TestClient(app) as client:
        client.cookies.set("access_token", _access_token(settings, user_id))
        checked = client.get("/auth/check", headers={"accept": "application/json"})

    assert checked.status_code == 200
    assert checked.json() == {"authenticated": False}
