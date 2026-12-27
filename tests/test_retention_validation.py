"""Retention safety at real API, SQLite, filesystem and scheduler boundaries."""

import asyncio
from datetime import datetime, timedelta, timezone
import json
import importlib

import pytest
from sqlalchemy import select

from app.database import Base
from app.dependencies import get_retention_service
from app.lifespan import _run_recording_cleanup
from app.models import (
    Recording,
    RecordingSettings,
    Stream,
    StreamerRecordingSettings,
    TwitchUpstreamLease,
)
from tests.test_recording_capabilities import headers, stack  # noqa: F401


@pytest.fixture
def retention(stack):  # noqa: F811
    app, database, settings, client, tmp_path = stack
    media = tmp_path / "recordings" / "synthetic" / "Season 2026"
    media.mkdir(parents=True)
    with database.sync_session_factory() as db:
        for identifier in (1, 2, 3):
            path = media / f"episode-{identifier}.mp4"
            path.write_bytes(b"synthetic recording")
            started = datetime.now(timezone.utc) - timedelta(days=5 - identifier)
            db.add(
                Stream(
                    id=identifier,
                    streamer_id=1,
                    started_at=started,
                    ended_at=started + timedelta(hours=1),
                    recording_path=str(path),
                )
            )
            db.flush()
            db.add(
                Recording(
                    stream_id=identifier,
                    path=str(path),
                    status="completed",
                    start_time=started,
                )
            )
        db.commit()
    return app, database, settings, client, media, headers(stack, "jwt", "admin")


def snapshot(retention):
    _, database, _, _, media, _ = retention
    with database.sync_session_factory() as db:
        rows = {
            table.name: db.execute(select(table)).all()
            for table in Base.metadata.sorted_tables
        }
    return rows, {p.name: p.read_bytes() for p in media.glob("*.mp4")}


def preview_snapshot(retention):
    app = retention[0]
    queue = app.state.background_queue_service
    messages = asyncio.run(app.state.websocket_manager.get_replay_state())
    return (
        snapshot(retention),
        queue.task_queue.qsize(),
        len(queue.active_tasks),
        len(queue.external_tasks),
        messages["latest_event_id"],
    )


@pytest.mark.parametrize("mode", ["jwt", "legacy", "key"])
def test_preview_draft_is_read_only_through_mounted_app(
    stack, retention, mode, monkeypatch
):
    from sqlalchemy.orm import Session

    _, _, _, client, _, _ = retention
    auth = headers(stack, mode, "admin") if mode != "jwt" else retention[-1]
    before = preview_snapshot(retention)

    commits = []

    def forbid_write(*args, **kwargs):
        commits.append(True)
        raise AssertionError("the preview request must not flush or commit")

    with monkeypatch.context() as patch:
        patch.setattr(Session, "commit", forbid_write)
        patch.setattr(Session, "flush", forbid_write)
        response = client.post(
            "/api/recording/cleanup/1/preview",
            json={"policy": {"type": "count", "threshold": 1}},
            headers=auth,
        )
    assert response.status_code == 200, response.text
    assert commits == []
    assert response.json() == {
        "streamer_id": 1,
        "streamer_name": "synthetic",
        "policy_source": "draft",
        "would_delete_count": 2,
    }
    assert preview_snapshot(retention) == before


@pytest.mark.parametrize(
    "target,body,identity,status",
    [
        (1, {}, "anonymous", 401),
        (1, {}, "limited", 403),
        (1, {}, "admin", 200),
        (0, {}, "admin", 422),
        (404, {}, "admin", 404),
        (1, {"policy": {"type": "count", "threshold": 0}}, "admin", 422),
        (1, {"type": "count", "threshold": 1}, "admin", 422),
    ],
)
def test_preview_checks_capability_target_and_policy(
    stack, retention, target, body, identity, status
):
    _, _, _, client, _, admin = retention
    auth = admin if identity == "admin" else headers(stack, "jwt", identity)
    before = snapshot(retention)
    response = client.post(
        f"/api/recording/cleanup/{target}/preview", json=body, headers=auth
    )
    assert response.status_code == status, response.text
    if status == 200:
        assert response.json() == {
            "streamer_id": 1,
            "streamer_name": "synthetic",
            "policy_source": "saved",
            "would_delete_count": 0,
        }
    assert snapshot(retention) == before


def test_preview_rejects_an_expired_legacy_session_without_pruning_it(stack, retention):
    from app.models import Session as LegacySession

    _, database, _, client, _, _ = retention
    auth = headers(stack, "legacy", "admin")
    with database.sync_session_factory() as db:
        db.scalars(select(LegacySession)).one().created_at = datetime.now(
            timezone.utc
        ) - timedelta(days=365)
        db.commit()
    before = preview_snapshot(retention)
    response = client.post("/api/recording/cleanup/1/preview", json={}, headers=auth)
    assert response.status_code == 401, response.text
    assert preview_snapshot(retention) == before


def test_preview_rejects_invalid_effective_policy_without_falling_back(retention):
    _, database, _, client, _, admin = retention
    with database.sync_session_factory() as db:
        db.get(RecordingSettings, 1).cleanup_policy = '{"type":"count","threshold":0}'
        db.commit()
    before = preview_snapshot(retention)
    request_path = "/api/recording/cleanup/1/preview"
    response = client.post(request_path, json={}, headers=admin)
    assert response.status_code == 409, response.text
    assert "Invalid global retention policy" in response.json()["detail"]
    draft = client.post(
        request_path, json={"policy": {"type": "age", "threshold": 1}}, headers=admin
    )
    assert draft.status_code == 200, draft.text
    assert draft.json()["would_delete_count"] == 3
    assert preview_snapshot(retention) == before


def test_retention_rechecks_capture_ownership_after_preview(retention):
    from starlette.requests import HTTPConnection

    app, database, _, client, _, admin = retention
    service = get_retention_service(HTTPConnection({"type": "http", "app": app}))
    policy = {"type": "age", "threshold": 1}
    first_count, _ = asyncio.run(service.simulate_cleanup(1, policy))
    assert first_count == 3
    now = datetime.now(timezone.utc)
    with database.sync_session_factory() as db:
        recording = db.scalar(select(Recording).where(Recording.stream_id == 1))
        db.add(
            TwitchUpstreamLease(
                channel_key="1",
                recording_id=recording.id,
                purpose="RECORDING",
                state="RECOVERING",
                generation=1,
                reserved_at=now,
                heartbeat_at=now,
                expires_at=now - timedelta(minutes=1),
                created_at=now,
                updated_at=now,
            )
        )
        db.commit()
    before = snapshot(retention)
    count, _ = asyncio.run(service.simulate_cleanup(1, policy))
    assert count == 0
    assert snapshot(retention) == before
    response = client.post(
        "/api/recording/cleanup/1/custom", json=policy, headers=admin
    )
    assert response.status_code == 200, response.text
    assert response.json()["deleted_count"] == 0
    assert snapshot(retention) == before


def test_preview_does_not_count_stream_with_protected_required_file(retention):
    from app.models import StreamMetadata

    _, database, _, client, media, admin = retention
    outside = media.parents[2] / "protected.nfo"
    outside.write_bytes(b"outside the recording root")
    with database.sync_session_factory() as db:
        db.add(StreamMetadata(stream_id=1, nfo_path=str(outside)))
        db.commit()
    before = snapshot(retention)
    policy = {"type": "age", "threshold": 1}
    response = client.post(
        "/api/recording/cleanup/1/preview", json={"policy": policy}, headers=admin
    )
    assert response.status_code == 200, response.text
    assert response.json()["would_delete_count"] == 2
    assert snapshot(retention) == before
    response = client.post(
        "/api/recording/cleanup/1/custom", json=policy, headers=admin
    )
    assert response.status_code == 200, response.text
    assert response.json()["deleted_count"] == 2
    assert (media / "episode-1.mp4").read_bytes() == b"synthetic recording"
    assert outside.read_bytes() == b"outside the recording root"
    with database.sync_session_factory() as db:
        assert db.scalars(select(Stream.id)).all() == [1]


def request_policy(retention, entry, policy, **outer):
    _, _, _, client, media, auth = retention
    endpoint, body = {
        "global": (
            "settings",
            {"output_directory": str(media.parent.parent), "cleanup_policy": policy},
        ),
        "channel": ("streamers/1", {"streamer_id": 1, "cleanup_policy": policy}),
        "policy-save": ("streamers/1/cleanup-policy", {"cleanup_policy": policy}),
        "custom": ("cleanup/1/custom", policy),
    }[entry]
    return client.post(
        f"/api/recording/{endpoint}", json={**body, **outer}, headers=auth
    )


@pytest.mark.parametrize("entry", ["global", "channel", "policy-save", "custom"])
@pytest.mark.parametrize(
    "timeframe, error",
    [
        ({"start_date": "2026-02-30"}, "valid ISO dates"),
        ({"end_date": "not-an-iso-date"}, "valid ISO dates"),
        (
            {
                "start_date": "2020-01-08T00:00:00-05:00",
                "end_date": "2020-01-08T03:00:00+01:00",
            },
            "start_date must not be after end_date",
        ),
    ],
    ids=["invalid-start", "invalid-end", "reversed-in-utc"],
)
def test_timeframe_validation_retains_files_rows_and_tasks(
    retention, entry, timeframe, error
):
    policy = {"type": "age", "threshold": 1, "preserve_timeframe": timeframe}
    before = snapshot(retention)
    response = request_policy(retention, entry, policy)
    assert response.status_code == 422, response.text
    assert error in response.text
    assert snapshot(retention) == before


BOUNDS = [("count", 2**31 - 1), ("size", 2**33 - 1), ("age", None)]


@pytest.mark.parametrize("entry", ["global", "channel", "policy-save", "custom"])
@pytest.mark.parametrize("kind,maximum", BOUNDS, ids=["count", "size", "age"])
@pytest.mark.parametrize(
    "case",
    [
        "negative",
        "zero",
        "min",
        "max",
        "overflow",
        "wrong-type",
        "coercible",
        "preservation",
    ],
)
def test_policy_boundaries_and_effects(
    retention, entry, kind, maximum, case, monkeypatch
):
    if kind == "age":
        # Derive the date-sensitive bound at execution, not collection. Give
        # validation and cutoff calculation the same UTC instant even if the
        # test runner crosses midnight while executing this API request.
        now = datetime.now(timezone.utc)

        class FrozenClock(datetime):
            @classmethod
            def now(cls, tz=None):
                return (
                    now.astimezone(tz) if tz is not None else now.replace(tzinfo=None)
                )

        monkeypatch.setattr("app.schemas.recording.datetime", FrozenClock)
        monkeypatch.setattr(
            importlib.import_module("app.services.system.cleanup_service"),
            "datetime",
            FrozenClock,
        )
        maximum = now.toordinal() - 1

    value = {
        "negative": -1,
        "zero": 0,
        "min": 1,
        "max": maximum,
        "overflow": maximum + 1,
        "wrong-type": [],
        "coercible": "1",
        "preservation": 1,
    }[case]
    policy = {
        "type": kind,
        "threshold": value,
        "preserve_favorites": "false" if case == "preservation" else False,
    }
    before = snapshot(retention)
    response = request_policy(retention, entry, policy)
    after = snapshot(retention)
    if case not in {"min", "max"}:
        assert response.status_code == 422, response.text
        assert after == before
    elif entry == "custom":
        assert response.status_code == 200, response.text
        removed = {"age": 3, "count": 2, "size": 0}[kind] if case == "min" else 0
        assert response.json()["deleted_count"] == removed
        assert (
            len(after[1])
            == len(after[0]["streams"])
            == len(after[0]["recordings"])
            == 3 - removed
        )
        assert after[0]["background_tasks"] == before[0]["background_tasks"]
    else:
        assert response.status_code == 200, response.text
        model = RecordingSettings if entry == "global" else StreamerRecordingSettings
        with retention[1].sync_session_factory() as db:
            saved = json.loads(db.get(model, 1).cleanup_policy)
            assert all(saved[key] == expected for key, expected in policy.items())
        assert after[1] == before[1]
        assert after[0]["background_tasks"] == before[0]["background_tasks"]


@pytest.mark.parametrize("entry", ["global", "channel", "raw-channel"])
@pytest.mark.parametrize("value", [-1, 0, 1, 2**31 - 1, 2**31, True, 1.5, "1"])
def test_legacy_count_save_boundary(retention, entry, value):
    before = snapshot(retention)
    _, database, settings, client, _, auth = retention
    if entry == "raw-channel":
        response = client.put(
            "/api/streamers/streamer/1/settings",
            json={"maxStreams": value},
            headers=auth,
        )
    elif entry == "global":
        response = client.post(
            "/api/recording/settings",
            json={
                "output_directory": settings.RECORDING_DIRECTORY,
                "max_streams_per_streamer": value,
            },
            headers=auth,
        )
    else:
        response = client.post(
            "/api/recording/streamers/1",
            json={"streamer_id": 1, "max_streams": value},
            headers=auth,
        )
    if type(value) is not int or not 0 <= value <= 2**31 - 1:
        assert response.status_code == 422, response.text
        assert snapshot(retention) == before
    else:
        assert response.status_code == 200, response.text
        with database.sync_session_factory() as db:
            if entry == "global":
                assert db.get(RecordingSettings, 1).max_streams_per_streamer == value
            else:
                assert db.get(StreamerRecordingSettings, 1).max_streams == value


@pytest.mark.parametrize("source", ["global", "channel"])
@pytest.mark.parametrize("stored", [-1, 2**31, "invalid-integer", 1.5, None, 0])
@pytest.mark.parametrize("operation", ["read", "save-without-count"])
def test_legacy_count_readback_preserves_original_value(
    retention, source, stored, operation
):
    _, database, settings, client, _, auth = retention
    model, field, read_path, save_path, update = (
        (
            RecordingSettings,
            "max_streams_per_streamer",
            "/api/recording/settings",
            "/api/recording/settings",
            {
                "default_quality": "720p",
                "output_directory": settings.RECORDING_DIRECTORY,
            },
        )
        if source == "global"
        else (
            StreamerRecordingSettings,
            "max_streams",
            "/api/recording/streamers",
            "/api/recording/streamers/1",
            {"streamer_id": 1, "quality": "720p"},
        )
    )
    quality = "default_quality" if source == "global" else "quality"
    with database.sync_session_factory() as db:
        setattr(db.get(model, 1), field, stored)
        db.commit()
    before_rows, before_files = snapshot(retention)

    if operation == "read":
        response = client.get(read_path, headers=auth)
    else:
        response = client.post(save_path, json=update, headers=auth)
        # Read committed values in a session distinct from the request's session.
        with database.sync_session_factory() as db:
            row = db.get(model, 1)
            assert (
                response.status_code,
                getattr(row, quality),
                getattr(row, field),
            ) == (
                200,
                "720p",
                stored,
            )
    assert response.status_code == 200, response.text
    body = response.json()
    if source == "channel" and operation == "read":
        body = next(row for row in body if row["streamer_id"] == 1)
    assert body[field] == stored
    assert type(body[field]) is type(stored)
    after_rows, after_files = snapshot(retention)
    if operation == "read":
        assert after_rows == before_rows
    assert after_rows["background_tasks"] == before_rows["background_tasks"]
    assert after_files == before_files


@pytest.mark.parametrize("source", ["global", "channel"])
def test_invalid_legacy_count_can_be_explicitly_repaired(retention, source):
    _, database, settings, client, _, auth = retention
    model, field, path, body = (
        (
            RecordingSettings,
            "max_streams_per_streamer",
            "/api/recording/settings",
            {"output_directory": settings.RECORDING_DIRECTORY},
        )
        if source == "global"
        else (
            StreamerRecordingSettings,
            "max_streams",
            "/api/recording/streamers/1",
            {"streamer_id": 1},
        )
    )
    with database.sync_session_factory() as db:
        setattr(db.get(model, 1), field, -1)
        db.commit()

    before_rows, before_files = snapshot(retention)
    invalid = client.post(path, json={**body, field: -1}, headers=auth)
    assert invalid.status_code == 422, invalid.text
    assert invalid.json()["detail"][0]["loc"] == ["body", field]
    assert snapshot(retention) == (before_rows, before_files)

    repaired = client.post(path, json={**body, field: 1}, headers=auth)
    assert repaired.status_code == 200, repaired.text
    assert repaired.json()[field] == 1
    with database.sync_session_factory() as db:
        assert getattr(db.get(model, 1), field) == 1
    after_rows, after_files = snapshot(retention)
    assert after_rows["background_tasks"] == before_rows["background_tasks"]
    assert after_files == before_files


@pytest.mark.parametrize("source", ["global", "channel"])
@pytest.mark.parametrize(
    "stored",
    [
        "not JSON",
        "null",
        "{}",
        "[]",
        "false",
        '""',
        "",
        '{"type":"count","threshold":-1}',
        '{"type":"size","threshold":-1}',
        '{"type":"age","threshold":-1}',
        '{"type":"age","threshold":0}',
        '{"type":"age","threshold":99999999}',
        '{"type":"count","threshold":true}',
        '{"type":"custom","threshold":1}',
        '{"type":"age","threshold":1,"preserve_favorites":"false"}',
        '{"type":"age","threshold":1,"preserve_timeframe":{"weekdays":[7]}}',
        -1,
        "invalid-integer",
        2**31,
    ],
)
@pytest.mark.asyncio
async def test_invalid_legacy_policy_refuses_manual_and_scheduled_cleanup(
    retention, source, stored, caplog, monkeypatch
):
    _, database, settings, client, _, auth = retention
    with database.sync_session_factory() as db:
        global_settings = db.get(RecordingSettings, 1)
        channel = db.get(StreamerRecordingSettings, 1)
        channel.use_global_cleanup_policy = source == "global"
        global_settings.max_streams_per_streamer = (
            1  # Fail closed, not a destructive fallback.
        )
        if isinstance(stored, int) or stored == "invalid-integer":
            if source == "global":
                global_settings.max_streams_per_streamer = stored
            else:
                channel.max_streams = stored
        elif source == "global":
            global_settings.cleanup_policy = stored
        else:
            channel.cleanup_policy = stored
        db.commit()
    before = snapshot(retention)
    response = await asyncio.to_thread(
        client.post, "/api/recording/cleanup/1", headers=auth
    )
    assert response.status_code == 409, response.text
    assert source in response.json()["detail"]
    assert snapshot(retention) == before

    async def stop_after_one_cycle(_):
        raise asyncio.CancelledError

    monkeypatch.setattr("app.lifespan.asyncio.sleep", stop_after_one_cycle)
    with pytest.raises(asyncio.CancelledError):
        await _run_recording_cleanup(database.sync_session_factory, settings)
    assert snapshot(retention) == before
    assert any(
        "Invalid" in record.message and source in record.message
        for record in caplog.records
    )


@pytest.mark.parametrize(
    "kind,threshold,expected", [("age", 1, {4}), ("count", 1, {4}), ("size", 1, {4, 5})]
)
@pytest.mark.asyncio
async def test_preview_and_execute_agree_with_protection_and_recent_filter(
    retention, kind, threshold, expected
):
    app, database, _, client, media, admin = retention
    from starlette.requests import HTTPConnection
    from app.models import Category, FavoriteCategory, User

    with database.sync_session_factory() as db:
        user = db.query(User).first()
        db.add(Category(id=10, name="Favorite", twitch_id="synthetic-favorite"))
        db.flush()
        db.add(FavoriteCategory(user_id=user.id, category_id=10))
        for i in range(1, 8):
            row = db.get(Stream, i)
            path = media / f"episode-{i}.mp4"
            with path.open("wb") as file:
                file.truncate(512 * 1024 * 1024)
            started = datetime(2020, 1, 5 + i, 10, tzinfo=timezone.utc)
            if not row:
                row = Stream(id=i, streamer_id=1, recording_path=str(path))
                db.add(row)
            row.started_at = (
                started if i != 5 else datetime.now(timezone.utc) - timedelta(hours=2)
            )
            row.ended_at = (
                datetime.now(timezone.utc) - timedelta(minutes=1)
                if i == 6
                else None
                if i == 7
                else row.started_at + timedelta(hours=1)
            )
            row.category_name = {1: "Favorite", 2: "Protected"}.get(i)
        db.commit()
    service = get_retention_service(HTTPConnection({"type": "http", "app": app}))
    policy = {
        "type": kind,
        "threshold": threshold,
        "preserve_favorites": True,
        "preserve_categories": ["Protected"],
        "preserve_timeframe": {"start_date": "2020-01-08", "end_date": "2020-01-09"},
    }
    count, preview = await service.simulate_cleanup(1, policy)
    assert (
        count == len(expected)
        and {item["id"] for item in preview["streams"]} == expected
    )
    response = client.post(
        "/api/recording/cleanup/1/preview", json={"policy": policy}, headers=admin
    )
    assert response.status_code == 200, response.text
    assert response.json()["would_delete_count"] == len(expected)
    assert all((media / f"episode-{i}.mp4").exists() for i in range(1, 8))
    deleted, paths = await service.cleanup_old_recordings(1, policy)
    assert deleted == count
    assert set(paths) == {str(media / f"episode-{i}.mp4") for i in expected}
    with database.sync_session_factory() as db:
        assert set(db.scalars(select(Stream.id))) == set(range(1, 8)) - expected
    assert {
        i for i in range(1, 8) if not (media / f"episode-{i}.mp4").exists()
    } == expected
