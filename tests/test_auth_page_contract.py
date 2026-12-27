"""Auth page operations must be stable in the published schema and over HTTP."""

from collections import Counter

import httpx
import pytest
from pydantic import SecretStr
from sqlalchemy import event

from app.config.settings import get_settings
from app.database import Base
from app.main import create_app


def test_raw_openapi_has_unique_auth_page_operation_ids():
    paths = create_app().openapi()["paths"]
    auth_ids = {
        (path, method): paths[path][method]["operationId"]
        for path in ("/auth/login", "/auth/setup")
        for method in ("get", "head")
    }
    counts = Counter(
        operation["operationId"]
        for path_item in paths.values()
        for operation in path_item.values()
        if isinstance(operation, dict) and "operationId" in operation
    )
    duplicates = {identifier for identifier, count in counts.items() if count > 1}
    assert (auth_ids, duplicates) == (
        {
            ("/auth/login", "get"): "login_page_auth_login_get",
            ("/auth/login", "head"): "login_page_auth_login_head",
            ("/auth/setup", "get"): "setup_page_auth_setup_get",
            ("/auth/setup", "head"): "setup_page_auth_setup_head",
        },
        set(),
    )


@pytest.mark.asyncio
async def test_auth_pages_preserve_head_and_get_before_and_after_setup(
    tmp_path, monkeypatch
):
    monkeypatch.chdir(tmp_path)
    shell = b"<!doctype html><title>Synthetic auth shell</title>"
    index = tmp_path / "app/frontend/dist/index.html"
    (index.parent / "assets").mkdir(parents=True)
    index.write_bytes(shell)
    settings = get_settings().model_copy(
        update={
            "database_url": SecretStr(f"sqlite:///{tmp_path / 'auth.db'}"),
            "auth_jwt_secret": SecretStr("synthetic-auth-page-contract-test-key"),
            "RECORDING_DIRECTORY": str(tmp_path / "recordings"),
        }
    )
    application = create_app(settings=settings)
    database = application.state.database_lifecycle
    json_headers = {"Accept": "application/json"}
    html_headers = {"Accept": "text/html"}
    credentials = {"username": "page-contract", "password": "synthetic-page-password"}
    writes = []

    def record_writes(_conn, _cursor, statement, *_args):
        if statement.split()[0].upper() in {"INSERT", "UPDATE", "DELETE"}:
            writes.append(statement)

    try:
        with database.sync_engine.begin() as connection:
            Base.metadata.create_all(connection)
        event.listen(database.sync_engine, "before_cursor_execute", record_writes)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=application),
            base_url="https://localhost:8000",
            follow_redirects=False,
        ) as client:
            for configured in (False, True):
                openapi = await client.get("/api/openapi.json")
                assert openapi.status_code == 200
                assert openapi.headers["content-type"] == "application/json"
                assert openapi.json() == application.openapi()

                setup_payload = {
                    "setup_required": not configured,
                    "welcome_completed": False,
                }
                login_payload = (
                    {"login_required": True}
                    if configured
                    else {"redirect": "/auth/setup"}
                )
                # The setup JSON GET lazily initializes the singleton on first read.
                setup_json = await client.get("/auth/setup", headers=json_headers)
                assert setup_json.status_code == 200
                assert setup_json.json() == setup_payload
                assert len(writes) == (0 if configured else 1)
                writes.clear()
                for path, headers, status, body, location, cache in (
                    ("/auth/login", html_headers, 200, shell, None, "no-store"),
                    ("/auth/login", json_headers, 200, login_payload, None, None),
                    ("/auth/setup", json_headers, 200, setup_payload, None, None),
                    ("/auth/setup", html_headers, 307, b"", "/auth/login", None)
                    if configured
                    else ("/auth/setup", html_headers, 200, shell, None, None),
                ):
                    head = await client.head(path, headers=headers)
                    get = await client.get(path, headers=headers)
                    assert head.status_code == get.status_code == status
                    assert head.content == b""
                    assert "set-cookie" not in head.headers
                    assert "set-cookie" not in get.headers
                    for name in (
                        "content-type",
                        "etag",
                        "last-modified",
                        "location",
                        "cache-control",
                    ):
                        assert head.headers.get(name) == get.headers.get(name)
                    assert (
                        head.headers["content-length"]
                        == get.headers["content-length"]
                        == str(len(get.content))
                    )
                    assert get.headers.get("location") == location
                    assert get.headers.get("cache-control") == cache
                    if headers == json_headers:
                        assert get.headers["content-type"] == "application/json"
                        assert get.json() == body
                    else:
                        assert get.content == body
                        if status == 200:
                            assert get.headers["content-type"].startswith("text/html")
                for path, allowed in (
                    ("/auth/login", {"POST"}),
                    ("/auth/setup", {"GET", "HEAD"}),
                ):
                    for method in ("PUT", "OPTIONS", "DELETE", "PATCH"):
                        unsupported = await client.request(method, path)
                        assert unsupported.status_code == 405
                        assert unsupported.json() == {"detail": "Method Not Allowed"}
                        assert {
                            value.strip()
                            for value in unsupported.headers["allow"].split(",")
                        } == allowed
                assert not writes
                protected = await client.get("/api/categories", headers=json_headers)
                assert protected.status_code == (401 if configured else 307)

                setup = await client.post("/auth/setup", json=credentials)
                assert setup.status_code == (400 if configured else 200)
                if not configured:
                    assert setup.json()["success"] is True
                    client.cookies.clear()
                writes.clear()

            login = await client.post("/auth/login", json=credentials)
            assert login.status_code == 200
            assert (await client.get("/auth/check")).json() == {"authenticated": True}
    finally:
        await database.adispose()
