"""EventSub pagination and deletion contracts against a loopback Helix provider."""

import asyncio
import json
from collections import Counter
from contextlib import suppress
from types import SimpleNamespace

from aiohttp import web
import httpx
import pytest

pytestmark = pytest.mark.asyncio


def subscription(identity, broadcaster="other"):
    return {
        "id": identity,
        "status": "enabled",
        "type": "stream.online",
        "version": "1",
        "condition": {"broadcaster_user_id": broadcaster},
        "created_at": "2026-01-01T00:00:00Z",
        "transport": {
            "method": "webhook",
            "callback": "https://fixture.invalid/eventsub",
        },
        "cost": 1,
    }


class Provider:
    def __init__(self):
        self.rows = [subscription("first"), subscription("last", "target")]
        self.page_size = 1
        self.calls = []
        self.delete_status = 204
        self.sticky_delete = False
        self.arrival = False
        self.failure_page = None
        self.failure_status = 503
        self.invalid_page = None
        self.invalid_payload = None
        self.repeat_cursor = False
        self.hang_page = None
        self.entered = asyncio.Event()
        self.release = asyncio.Event()
        self.complete_reads = 0
        self.complete_reads_before_delete = None
        self.user_filters = []
        self.vanish_before_delete = None
        self.hang_after_delete = None
        self.fail_readback = False
        self.transient_page = None
        self.shift_readback = None
        self.lookup_status = 200
        self.lookups = []

    async def request(self, request):
        if request.headers.get("Client-ID") != "synthetic-eventsub-client":
            return web.Response(status=401)
        if request.headers.get("Authorization") != "Bearer synthetic-eventsub-token":
            return web.Response(status=401)
        cursor = request.query.get("after")
        identity = request.query.get("id")
        self.user_filters.append(request.query.get("user_id"))
        self.calls.append((request.method, cursor, identity))
        if request.method == "DELETE":
            if self.complete_reads_before_delete is None:
                self.complete_reads_before_delete = self.complete_reads
            if self.delete_status != 204:
                return web.Response(status=self.delete_status)
            if identity == self.vanish_before_delete:
                self.rows = [row for row in self.rows if row["id"] != identity]
                return web.Response(status=404)
            if not self.sticky_delete:
                self.rows = [row for row in self.rows if row["id"] != identity]
            if identity == self.hang_after_delete:
                self.entered.set()
                await self.release.wait()
            if self.arrival:
                self.rows.append(subscription("arrived-during-delete"))
                self.arrival = False
            return web.Response(status=204)
        if request.method != "GET":
            return web.Response(status=405)
        if lookup := request.query.get("subscription_id"):
            self.lookups.append(lookup)
            if self.lookup_status != 200:
                return web.Response(status=self.lookup_status)
            return web.json_response(
                {
                    "data": [row for row in self.rows if row["id"] == lookup],
                    "total": len(self.rows),
                    "pagination": {},
                }
            )
        offset = int(cursor or "0")
        if offset == 1 and self.complete_reads_before_delete is not None:
            if self.shift_readback == "shrink":
                self.rows.pop(0)
            elif self.shift_readback == "replace":
                self.rows.pop(0)
                self.rows.append(subscription("newcomer"))
        if self.fail_readback and self.complete_reads_before_delete is not None:
            return web.Response(status=503)
        if self.transient_page == offset:
            self.transient_page = None
            return web.Response(status=503)
        if offset == self.hang_page:
            self.entered.set()
            await self.release.wait()
        if offset == self.failure_page:
            return web.json_response(
                {"error": "synthetic upstream rejection"}, status=self.failure_status
            )
        if offset == self.invalid_page:
            return web.json_response(self.invalid_payload)
        rows = self.rows
        if broadcaster := request.query.get("user_id"):
            rows = [
                row
                for row in rows
                if row["condition"]["broadcaster_user_id"] == broadcaster
            ]
        selected = rows[offset : offset + self.page_size]
        next_offset = offset + self.page_size
        pagination = {}
        if next_offset < len(rows):
            pagination["cursor"] = str(next_offset)
        if self.repeat_cursor:
            pagination["cursor"] = "1"
        if not pagination:
            self.complete_reads += 1
        return web.json_response(
            {
                "data": selected,
                "total": len({row["id"] for row in self.rows}),
                "total_cost": len(rows),
                "max_total_cost": 10000,
                "pagination": pagination,
            }
        )


@pytest.fixture
async def environment(monkeypatch, request, tmp_path):
    from pydantic import SecretStr

    from app import dependencies
    from app.config.settings import Settings
    from app.database import Base, DatabaseLifecycle
    from app.events import handler_registry as registry_module
    from app.main import create_app
    from app.models import User
    from app.services.api.twitch_api import TwitchAPIService, twitch_api as legacy_api
    from app.services.core.auth_service import AuthService
    from app.services.http_client import HTTPPolicy, ManagedHTTPClient
    from tests.auth_helpers import admin_headers

    provider = Provider()
    server = web.Application()
    server.router.add_route("*", "/helix/eventsub/subscriptions", provider.request)
    runner = web.AppRunner(server, shutdown_timeout=0.2)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = runner.addresses[0][1]
    settings = Settings(
        ENVIRONMENT="test",
        TWITCH_APP_ID="synthetic-eventsub-client",
        TWITCH_APP_SECRET="synthetic-not-a-credential",
        BASE_URL="http://fixture.invalid",
        RECORDING_DIRECTORY=str(tmp_path / "recordings"),
        ARTWORK_BASE_PATH=str(tmp_path / "artwork"),
        auth_jwt_secret=SecretStr(
            "synthetic-eventsub-jwt-key-at-least-thirty-two-characters"
        ),
        _env_file=None,
    )
    transport = ManagedHTTPClient(
        HTTPPolicy(
            connect_timeout=0.5,
            read_timeout=0.5,
            write_timeout=0.5,
            pool_timeout=0.5,
            total_timeout=1.0,
        )
    )
    api = TwitchAPIService(settings=settings, http_client=transport)
    api.base_url = f"http://127.0.0.1:{port}/helix"
    api._access_token = "synthetic-eventsub-token"
    api._token_expires_at = float("inf")

    async def no_external_request(*args, **kwargs):
        pytest.fail("Unexpected global client or real token request")

    monkeypatch.setattr(legacy_api, "_request", no_external_request)
    monkeypatch.setattr(api, "_fetch_access_token", no_external_request)
    monkeypatch.setattr(
        registry_module, "ASYNC_DELAYS", SimpleNamespace(HANDLER_REGISTRY_RETRY=0)
    )
    # Recording and notification collaborators are unused in subscription CRUD.
    database = DatabaseLifecycle(f"sqlite:///{tmp_path / 'fixture.db'}")
    Base.metadata.create_all(database.sync_engine)
    app = create_app(settings=settings, database=database)
    registry = registry_module.EventHandlerRegistry(
        app.state.websocket_manager,
        settings=settings,
        recording_manager=object(),
        notification_service=object(),
        twitch_api=api,
    )
    app.dependency_overrides[dependencies.get_application_event_registry] = lambda: (
        registry
    )
    headers = admin_headers(app, database.sync_session_factory)
    with database.sync_session_factory() as db:
        reader = User(
            username="reader", password="unused", is_active=True, is_admin=False
        )
        db.add(reader)
        db.commit()
        reader_token = AuthService(db, app.state.settings).create_access_token(reader)
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://fixture.invalid",
            headers={"Accept": "application/json", **headers},
        ) as client:
            yield SimpleNamespace(
                provider=provider,
                api=api,
                registry=registry,
                client=client,
                reader_token=reader_token,
            )
    finally:
        request.node.user_properties.append(
            (
                "provider_observation",
                json.dumps(
                    {
                        "requests": provider.calls,
                        "remaining_ids": [row["id"] for row in provider.rows],
                        "complete_reads": provider.complete_reads,
                        "complete_reads_before_delete": provider.complete_reads_before_delete,
                    }
                ),
            )
        )
        provider.release.set()
        await api.close()
        await runner.cleanup()
        await app.state.websocket_manager.close_all()
        database.dispose_sync()


async def bounded_rejection(coroutine):
    """An outer watchdog firing is NOT evidence of an application's own budget."""
    from app.utils.retry_decorator import NonRetryableError

    task = asyncio.create_task(coroutine)
    done, _ = await asyncio.wait({task}, timeout=3)
    if not done:
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task
        pytest.fail(
            "Outer watchdog fired; product did not reject within the probe budget"
        )
    with pytest.raises((NonRetryableError, ConnectionError, ValueError)):
        await task


@pytest.mark.parametrize("count,page_size", [(0, 1), (1, 1), (2, 1), (3, 1), (3, 2)])
@pytest.mark.parametrize("consumer", ["adapter", "registry", "route"])
async def test_every_consumer_returns_all_pages(
    environment, count, page_size, consumer
):
    env = environment
    env.provider.rows = [
        subscription(identity) for identity in ("one", "two", "three")[:count]
    ]
    env.provider.page_size = page_size
    if consumer == "route":
        response = await env.client.get("/api/streamers/subscriptions")
        assert response.status_code == 200
        payload = response.json()
        assert "subscriptions" in payload and "total" in payload
        rows = payload["subscriptions"]
    else:
        operation = (
            env.api.list_eventsub_subscriptions
            if consumer == "adapter"
            else env.registry.list_subscriptions
        )
        payload = await operation()
        rows = payload["data"]
    assert [row["id"] for row in rows] == ["one", "two", "three"][:count]
    assert payload["total"] == count
    assert env.provider.complete_reads == 1


async def test_cursor_is_forwarded_and_duplicate_ids_are_emitted_once(environment):
    env = environment
    env.provider.rows = [
        subscription("first"),
        subscription("first"),
        subscription("last"),
    ]
    payload = await env.registry.list_subscriptions()
    assert [row["id"] for row in payload["data"]] == ["first", "last"]
    assert env.provider.calls == [
        ("GET", None, None),
        ("GET", "1", None),
        ("GET", "2", None),
    ]


async def test_verify_finds_enabled_subscription_on_last_page(environment):
    assert (
        await environment.registry.verify_subscription("last", max_attempts=1) is True
    )


async def test_channel_unsubscribe_finds_last_page_and_preserves_other_channel(
    environment,
):
    env = environment
    await env.registry.unsubscribe_from_events("target")
    assert [row["id"] for row in env.provider.rows] == ["first"]
    assert [call[2] for call in env.provider.calls if call[0] == "DELETE"] == ["last"]
    assert env.provider.calls[-1][0] == "GET", (
        "Removal must be confirmed by a subsequent enumeration"
    )


@pytest.mark.parametrize("consumer", ["registry", "route"])
async def test_delete_snapshot_precedes_mutation_and_readback_confirms_empty(
    environment, consumer
):
    env = environment
    env.provider.rows = [
        subscription("one"),
        subscription("two"),
        subscription("three"),
    ]
    if consumer == "route":
        response = await env.client.delete("/api/streamers/subscriptions")
        assert response.status_code == 200
        payload = response.json()
        assert payload["total_deleted"] == 3
        assert payload["total_failed"] == 0
    else:
        payload = await env.registry.delete_all_subscriptions()
    assert payload["success"] is True
    assert env.provider.rows == [], (
        "A successful deletion must not leave later pages active"
    )
    assert env.provider.complete_reads_before_delete >= 1, (
        "Snapshot must finish before deletion shifts pages"
    )
    assert Counter(call[2] for call in env.provider.calls if call[0] == "DELETE") == {
        "one": 1,
        "two": 1,
        "three": 1,
    }
    assert env.provider.calls[-1][0] == "GET", (
        "Success requires a readback, not only DELETE 204"
    )


@pytest.mark.parametrize("consumer", ["registry", "route"])
@pytest.mark.parametrize("case", ["status", "sticky", "arrival"])
async def test_remaining_subscriptions_never_produce_success(
    environment, consumer, case
):
    env = environment
    env.provider.page_size = 10  # Isolate result truth from the pagination defect.
    if case == "status":
        env.provider.delete_status = 503
    elif case == "sticky":
        env.provider.sticky_delete = True
    else:
        env.provider.arrival = True
    if consumer == "route":
        response = await env.client.delete("/api/streamers/subscriptions")
        if response.status_code >= 400:
            assert any(call[0] == "DELETE" for call in env.provider.calls)
            return
        payload = response.json()
        if case == "status":
            assert payload["total_deleted"] == 0
            assert payload["total_failed"] == 2
    else:
        payload = await env.registry.delete_all_subscriptions()
    assert isinstance(payload.get("success"), bool)
    if env.provider.rows:
        assert payload["success"] is False, (
            "Remaining provider rows cannot be reported as a completed deletion"
        )
    else:
        assert payload["success"] is True
    assert env.provider.calls[-1][0] == "GET", (
        "Result must come from a complete readback"
    )


@pytest.mark.parametrize("status", [403, 404, 503])
async def test_single_delete_route_does_not_relabel_failed_provider_status(
    environment, status
):
    env = environment
    env.provider.delete_status = status
    response = await env.client.delete("/api/streamers/subscriptions/first")
    payload = response.json()
    assert ("DELETE", None, "first") in env.provider.calls
    assert response.status_code >= 400 or payload.get("success") is False
    assert [row["id"] for row in env.provider.rows] == ["first", "last"]


async def test_registry_single_delete_reports_failed_status(environment):
    env = environment
    env.provider.delete_status = 503
    result = await env.registry.delete_subscription("first")
    assert result["status"] == "failed"
    assert [row["id"] for row in env.provider.rows] == ["first", "last"]


@pytest.mark.parametrize("page", [0, 1])
@pytest.mark.parametrize("status", [429, 503])
async def test_page_errors_are_not_empty_or_partial_success(environment, page, status):
    env = environment
    env.provider.failure_page = page
    env.provider.failure_status = status
    await bounded_rejection(env.registry.list_subscriptions())
    assert len(env.provider.calls) <= 8


@pytest.mark.parametrize("page", [0, 1])
async def test_public_listing_exposes_upstream_failure(environment, page):
    env = environment
    env.provider.failure_page = page
    response = await env.client.get("/api/streamers/subscriptions")
    assert response.status_code >= 400, (
        "A broken enumeration must not become an empty successful list"
    )


async def test_repeated_cursor_fails_instead_of_returning_incomplete_results(
    environment,
):
    env = environment
    env.provider.repeat_cursor = True
    await bounded_rejection(env.registry.list_subscriptions())
    assert len(env.provider.calls) <= 8


@pytest.mark.parametrize(
    "payload",
    [
        {},
        {"data": {}},
        {"data": [], "pagination": []},
        {"data": [], "pagination": {"cursor": 12}},
    ],
)
@pytest.mark.parametrize("page", [0, 1])
async def test_malformed_page_cannot_claim_a_complete_enumeration(
    environment, payload, page
):
    env = environment
    env.provider.invalid_page = page
    env.provider.invalid_payload = payload
    await bounded_rejection(env.registry.list_subscriptions())


@pytest.mark.parametrize("consumer", ["registry", "route"])
async def test_failed_late_enumeration_performs_no_partial_deletion(
    environment, consumer
):
    env = environment
    env.provider.failure_page = 1
    if consumer == "route":
        response = await env.client.delete("/api/streamers/subscriptions")
        assert response.status_code >= 400 or response.json().get("success") is False
        assert env.provider.calls[:2] == [("GET", None, None), ("GET", "1", None)]
    else:
        await bounded_rejection(env.registry.delete_all_subscriptions())
    assert all(call[0] == "GET" for call in env.provider.calls)
    assert [row["id"] for row in env.provider.rows] == ["first", "last"]


@pytest.mark.parametrize("page", [0, 1])
async def test_cancel_on_page_never_returns_partial_success(environment, page):
    env = environment
    env.provider.hang_page = page
    operation = asyncio.create_task(env.registry.list_subscriptions())
    entered = asyncio.create_task(env.provider.entered.wait())
    try:
        await asyncio.wait(
            {entered, operation}, timeout=2, return_when=asyncio.FIRST_COMPLETED
        )
        assert entered.done() and entered.result() is True, (
            "Pagination returned before reaching the requested page"
        )
        operation.cancel()
        with pytest.raises(asyncio.CancelledError):
            await operation
    finally:
        entered.cancel()
        operation.cancel()
        await asyncio.gather(entered, operation, return_exceptions=True)
        env.provider.release.set()


@pytest.mark.parametrize("page", [0, 1])
async def test_transport_timeout_cannot_be_a_successful_partial_list(environment, page):
    env = environment
    env.provider.hang_page = page
    await bounded_rejection(env.registry.list_subscriptions())


@pytest.mark.parametrize("suffix", ["", "/first"])
async def test_admin_delete_has_independent_empty_readback(environment, suffix):
    env = environment
    env.provider.rows = [subscription("first")]
    response = await env.client.delete(f"/api/streamers/subscriptions{suffix}")
    assert response.status_code == 200 and response.json()["success"] is True
    assert ("DELETE", None, "first") in env.provider.calls
    assert (await env.registry.list_subscriptions())["data"] == []


@pytest.mark.parametrize("suffix", ["", "/first"])
@pytest.mark.parametrize("role, status", [("anonymous", 401), ("reader", 403)])
async def test_delete_requires_admin_before_provider(environment, suffix, role, status):
    env = environment
    env.client.headers.pop("authorization")
    if role == "reader":
        env.client.headers["authorization"] = f"Bearer {env.reader_token}"
    response = await env.client.delete(f"/api/streamers/subscriptions{suffix}")
    assert response.status_code == status
    assert env.provider.calls == []


async def test_channel_filter_is_preserved_through_pagination_and_readback(environment):
    env = environment
    env.provider.rows.append(subscription("target-second", "target"))
    await env.registry.unsubscribe_from_events("target")
    assert env.provider.calls == [
        ("GET", None, None),
        ("GET", "1", None),
        ("DELETE", None, "last"),
        ("DELETE", None, "target-second"),
        ("GET", None, None),
    ]
    assert env.provider.user_filters == ["target", "target", None, None, "target"]
    assert [row["id"] for row in env.provider.rows] == ["first"]


async def test_retry_resumes_the_failed_page_without_restarting(environment):
    env = environment
    env.provider.transient_page = 1
    assert (await env.registry.list_subscriptions())["total"] == 2
    assert [call[1] for call in env.provider.calls] == [None, "1", "1"]


async def test_unique_cursors_cannot_exceed_page_budget(environment, monkeypatch):
    from app.services.api import twitch_api as module

    env = environment
    env.provider.rows.append(subscription("third"))
    monkeypatch.setattr(module, "EVENTSUB_MAX_PAGES", 2, raising=False)
    await bounded_rejection(env.registry.list_subscriptions())
    assert [call[1] for call in env.provider.calls] == [None, "1"]


async def test_operation_deadline_includes_late_page(environment, monkeypatch):
    from app.services.api import twitch_api as module

    env = environment
    env.provider.hang_page = 1
    monkeypatch.setattr(module, "EVENTSUB_FETCH_TIMEOUT", 0.1, raising=False)
    with pytest.raises(TimeoutError):
        await env.registry.list_subscriptions()
    assert env.provider.entered.is_set()


async def test_concurrent_disappearance_is_not_counted_as_our_deletion(environment):
    env = environment
    env.provider.vanish_before_delete = "last"
    response = await env.client.delete("/api/streamers/subscriptions")
    payload = response.json()
    assert env.provider.rows == []
    assert payload["success"] is False
    assert payload["total_deleted"] == 1 and payload["total_failed"] == 1
    assert payload["remaining"] == []


async def test_failed_readback_leaves_deletion_unconfirmed(environment):
    env = environment
    env.provider.fail_readback = True
    response = await env.client.delete("/api/streamers/subscriptions")
    payload = response.json()
    assert env.provider.rows == []
    assert payload["success"] is False
    assert payload["total_deleted"] == 0 and payload["total_failed"] == 2
    assert payload["remaining"] is None


async def test_delete_deadline_stops_mutations_and_rechecks_provider_state(
    environment, monkeypatch
):
    from app.events import handler_registry

    env = environment
    env.provider.hang_after_delete = "first"
    monkeypatch.setattr(handler_registry, "EVENTSUB_DELETE_TIMEOUT", 0.1, raising=False)
    response = await env.client.delete("/api/streamers/subscriptions")
    assert env.provider.entered.is_set()
    assert env.provider.calls == [
        ("GET", None, None),
        ("GET", "1", None),
        ("DELETE", None, "first"),
        ("GET", None, None),
    ]
    assert response.status_code == 200
    payload = response.json()
    assert payload["success"] is False
    assert payload["total_deleted"] == 0 and payload["total_failed"] == 2
    assert payload["remaining"] == ["last"]
    assert [row["id"] for row in env.provider.rows] == ["last"]


async def test_single_delete_checks_provider_state_after_ack(environment):
    env = environment
    env.provider.sticky_delete = True
    response = await env.client.delete("/api/streamers/subscriptions/first")
    assert response.status_code == 500
    assert [row["id"] for row in env.provider.rows] == ["first", "last"]
    assert env.provider.complete_reads_before_delete == 1
    assert env.provider.complete_reads == 2


@pytest.mark.parametrize("suffix", ["", "/target"])
@pytest.mark.parametrize("shift", ["shrink", "replace"])
async def test_shifted_readback_never_confirms_missing_target(
    environment, suffix, shift
):
    env = environment
    env.provider.rows = [subscription("earlier"), subscription("target")]
    env.provider.sticky_delete = True
    env.provider.shift_readback = shift

    response = await env.client.delete(f"/api/streamers/subscriptions{suffix}")

    actual = [row["id"] for row in env.provider.rows]
    assert actual == (["target"] if shift == "shrink" else ["target", "newcomer"])
    assert [call[2] for call in env.provider.calls if call[0] == "DELETE"] == (
        ["target"] if suffix else ["earlier", "target"]
    )
    assert env.provider.lookups == (["target"] if shift == "replace" else [])
    if suffix:
        assert response.status_code == 500
    else:
        assert response.status_code == 200
        payload = response.json()
        assert payload["success"] is False
        assert payload["total_deleted"] == 0
        assert payload["total_failed"] == 2
        assert payload["remaining"] is None


@pytest.mark.parametrize("lookup_status", [200, 503])
async def test_paginated_readback_checks_missing_id_without_retry(
    environment, lookup_status
):
    env = environment
    env.provider.rows.append(subscription("third"))
    env.provider.lookup_status = lookup_status

    response = await env.client.delete("/api/streamers/subscriptions/first")

    assert [row["id"] for row in env.provider.rows] == ["last", "third"]
    assert [call[2] for call in env.provider.calls if call[0] == "DELETE"] == ["first"]
    assert env.provider.lookups == ["first"]
    assert response.status_code == (200 if lookup_status == 200 else 500)


async def test_verify_does_not_turn_failed_enumeration_into_absence(environment):
    env = environment
    env.provider.failure_page = 1
    await bounded_rejection(env.registry.verify_subscription("last", max_attempts=1))


@pytest.mark.parametrize("page,partial", [(0, False), (0, True), (1, False), (1, True)])
@pytest.mark.parametrize("operation", ["GET", "DELETE"])
async def test_unfiltered_count_shortfall_rejects_snapshot_before_mutation(
    environment, page, partial, operation
):
    env = environment
    env.provider.invalid_page = page
    env.provider.invalid_payload = {
        "data": [subscription("first")] if partial else [],
        "pagination": {},
        "total": 2,
    }
    response = await env.client.request(operation, "/api/streamers/subscriptions")
    assert [row["id"] for row in env.provider.rows] == ["first", "last"]
    expected = [("GET", None, None)]
    if page:
        expected.append(("GET", "1", None))
    assert env.provider.calls == expected
    assert response.status_code == 500


@pytest.mark.parametrize(
    "count_fields", [{}, {"total": "0"}, {"total": True}, {"total": -1}]
)
@pytest.mark.parametrize("operation", ["GET", "DELETE"])
async def test_invalid_terminal_count_cannot_confirm_empty_snapshot(
    environment, count_fields, operation
):
    env = environment
    env.provider.invalid_page = 0
    env.provider.invalid_payload = {"data": [], "pagination": {}, **count_fields}
    response = await env.client.request(operation, "/api/streamers/subscriptions")
    assert env.provider.calls == [("GET", None, None)]
    assert [row["id"] for row in env.provider.rows] == ["first", "last"]
    assert response.status_code == 500


@pytest.mark.parametrize(
    "suffix,repeat_first", [("", False), ("/first", False), ("", True), ("/last", True)]
)
async def test_incomplete_readback_cannot_confirm_deletion(
    environment, suffix, repeat_first
):
    env = environment
    env.provider.sticky_delete = True

    class HideReadback(list):
        def append(self, call):
            super().append(call)
            if call[0] == "DELETE":
                env.provider.invalid_page = 1 if repeat_first else 0
                env.provider.invalid_payload = {
                    "data": [subscription("first")] if repeat_first else [],
                    "pagination": {},
                    "total": 2,
                }

    env.provider.calls = HideReadback()
    response = await env.client.delete(f"/api/streamers/subscriptions{suffix}")
    expected = [("GET", None, None), ("GET", "1", None)]
    if not suffix:
        expected.append(("DELETE", None, "first"))
    expected.extend(
        [("DELETE", None, suffix.removeprefix("/") or "last"), ("GET", None, None)]
    )
    if repeat_first:
        expected.append(("GET", "1", None))
    assert env.provider.calls == expected
    assert [row["id"] for row in env.provider.rows] == ["first", "last"]
    if suffix:
        assert response.status_code == 500
    else:
        assert response.status_code == 200
        payload = response.json()
        assert payload["success"] is False
        assert (payload["total_deleted"], payload["total_failed"]) == (0, 2)
        assert payload["remaining"] is None


@pytest.mark.parametrize("terminal", ["shrinking", "filtered", "empty_with_cursor"])
async def test_provider_count_does_not_override_cursor_or_filter(environment, terminal):
    env = environment
    if terminal == "shrinking":
        # The second subscription disappears after the first page was sent.
        env.provider.invalid_page = 1
        env.provider.invalid_payload = {"data": [], "pagination": {}, "total": 0}
        expected = ["first"]
        after = [None, "1"]
        user_id = None
    elif terminal == "filtered":
        # Helix total is app-wide, not the number of matching subscriptions.
        env.provider.invalid_page = 0
        env.provider.invalid_payload = {"data": [], "pagination": {}, "total": 2}
        expected = []
        after = [None]
        user_id = "no-match"
    else:
        env.provider.invalid_page = 0
        env.provider.invalid_payload = {
            "data": [],
            "pagination": {"cursor": "0"},
            "total": 2,
        }

        # Serve normal pages after the leading empty page, even for an opaque
        # cursor that happens to refer back to the first result position.
        class ContinueAfterEmptyPage(list):
            def append(self, call):
                super().append(call)
                if call[1] == "0":
                    env.provider.invalid_page = None

        env.provider.calls = ContinueAfterEmptyPage()
        expected = ["first", "last"]
        after = [None, "0", "1"]
        user_id = None
    snapshot = await env.registry.list_subscriptions(user_id=user_id)
    assert [row["id"] for row in snapshot["data"]] == expected
    assert snapshot["total"] == len(expected)
    assert env.provider.calls == [("GET", cursor, None) for cursor in after]
    assert env.provider.user_filters == [user_id] * len(after)
