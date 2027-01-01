"""Exercise the channel-list contract with a real SQLAlchemy session."""

from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import MetaData, UniqueConstraint, create_engine, event, null
from sqlalchemy.orm import Session

from app.models import Recording, Stream, Streamer, StreamerRecordingSettings
from app.services.streamers.streamer_repository import StreamerRepository


@pytest.fixture
def catalog_engine(request):
    engine = create_engine("sqlite://")
    metadata = MetaData()
    for model in (Streamer, Stream, Recording, StreamerRecordingSettings):
        model.__table__.to_metadata(metadata)
    # Exercise rows from legacy schemas that allowed a NULL test-data flag.
    metadata.tables["streamers"].c.is_test_data.nullable = True
    if getattr(request, "param", None) == "legacy_duplicate_settings":
        # Only the historical duplicate fixture opts out of per-streamer uniqueness.
        settings = metadata.tables[StreamerRecordingSettings.__tablename__]
        for constraint in tuple(settings.constraints):
            if isinstance(
                constraint, UniqueConstraint
            ) and constraint.columns.keys() == ["streamer_id"]:
                settings.constraints.remove(constraint)
    metadata.create_all(engine)
    try:
        yield engine
    finally:
        engine.dispose()


def channel(channel_id, test_data=False):
    return Streamer(
        id=channel_id,
        twitch_id=str(channel_id),
        username=f"channel-{channel_id}",
        is_test_data=test_data,
    )


def test_channel_list_has_constant_select_budget(catalog_engine):
    now = datetime(2026, 1, 1, tzinfo=timezone.utc)
    counts = {}
    previous_size = 0
    for size in (5, 20, 100):
        with Session(catalog_engine) as db, db.begin():
            for i in range(previous_size + 1, size + 1):
                db.add(channel(i))
                db.add(Stream(id=i, streamer_id=i, started_at=now))
                db.add(Recording(stream_id=i, start_time=now, status="recording"))
                db.add(StreamerRecordingSettings(streamer_id=i, enabled=False))
        previous_size = size

        statements = []

        def count(_conn, _cursor, statement, *_args):
            statements.append(statement)

        event.listen(catalog_engine, "after_cursor_execute", count)
        try:
            with Session(catalog_engine) as db:
                rows = StreamerRepository(db).get_all_streamers()
                assert len(rows) == size
                assert {row.id for row in rows} == set(range(1, size + 1))
                assert all(
                    row.is_recording
                    and row.active_stream_id == row.id
                    and not row.recording_enabled
                    for row in rows
                )
        finally:
            event.remove(catalog_engine, "after_cursor_execute", count)
        assert all(sql.startswith("SELECT ") for sql in statements)
        counts[size] = len(statements)

    assert len(set(counts.values())) == 1 and 0 < counts[100] <= 4, counts


def test_channel_list_checks_unfinished_recordings_on_only_the_latest_open_stream(
    catalog_engine,
):
    now = datetime(2026, 1, 1, tzinfo=timezone.utc)
    later = now + timedelta(hours=1)
    with Session(catalog_engine) as db, db.begin():
        db.add_all(
            [channel(1), channel(2, null()), channel(3), channel(4, True), channel(5)]
        )
        db.add_all(
            [
                Stream(id=11, streamer_id=1, started_at=now),
                Stream(id=12, streamer_id=1, started_at=later),
                Stream(id=21, streamer_id=2, started_at=now),
                Stream(id=22, streamer_id=2, started_at=now),
                Stream(id=23, streamer_id=2, started_at=later, ended_at=later),
                Stream(id=31, streamer_id=3, started_at=now, ended_at=later),
                Stream(id=41, streamer_id=4, started_at=now),
                Stream(id=51, streamer_id=5, started_at=now),
                Stream(id=52, streamer_id=5, started_at=later),
            ]
        )
        db.add_all(
            [
                Recording(stream_id=11, start_time=now, status="recording"),
                Recording(
                    stream_id=12, start_time=now, status="recording", end_time=later
                ),
                # end_time, not the broader ORM snapshot's status, is authoritative.
                Recording(stream_id=21, start_time=now, status="queued"),
                Recording(stream_id=21, start_time=now, status="queued"),
                Recording(stream_id=22, start_time=now, status="queued"),
                Recording(stream_id=22, start_time=now, status="queued"),
                Recording(stream_id=31, start_time=now, status="recording"),
                Recording(stream_id=41, start_time=now, status="recording"),
                Recording(stream_id=51, start_time=now, status="recording"),
            ]
        )
        db.add(StreamerRecordingSettings(id=1, streamer_id=2, enabled=False))

    with Session(catalog_engine) as db:
        rows = StreamerRepository(db).get_all_streamers()

    assert len(rows) == 4
    by_id = {row.id: row for row in rows}
    assert by_id.keys() == {1, 2, 3, 5}
    for channel_id in (1, 3, 5):
        assert not by_id[channel_id].is_recording
        assert by_id[channel_id].active_stream_id is None
    assert by_id[1].recording_enabled is True
    assert by_id[2].is_recording and by_id[2].active_stream_id in {21, 22}
    assert by_id[2].recording_enabled is False


@pytest.mark.parametrize("catalog_engine", ["legacy_duplicate_settings"], indirect=True)
def test_legacy_duplicate_settings_keep_one_channel_with_first_value(catalog_engine):
    with Session(catalog_engine) as db, db.begin():
        db.add(channel(2))
        db.add_all(
            [
                StreamerRecordingSettings(id=1, streamer_id=2, enabled=False),
                StreamerRecordingSettings(id=2, streamer_id=2, enabled=True),
            ]
        )
    with Session(catalog_engine) as db:
        rows = StreamerRepository(db).get_all_streamers()

    assert [(row.id, row.recording_enabled) for row in rows] == [(2, False)]


def test_empty_channel_list(catalog_engine):
    with Session(catalog_engine) as db:
        assert StreamerRepository(db).get_all_streamers() == []


@pytest.mark.parametrize(
    "stored_enabled, expected_enabled", [(False, False), (None, True)]
)
def test_single_channel_list_recording_enabled(
    catalog_engine, stored_enabled, expected_enabled
):
    with Session(catalog_engine) as db, db.begin():
        db.add(channel(1))
        if stored_enabled is not None:
            db.add(StreamerRecordingSettings(streamer_id=1, enabled=stored_enabled))

    with Session(catalog_engine) as db:
        rows = StreamerRepository(db).get_all_streamers()

    assert [(row.id, row.recording_enabled) for row in rows] == [(1, expected_enabled)]


def test_channel_list_uses_default_if_settings_cannot_be_read(catalog_engine):
    with Session(catalog_engine) as db, db.begin():
        db.add_all([channel(1), channel(2)])
    StreamerRecordingSettings.__table__.drop(catalog_engine)
    with Session(catalog_engine) as db:
        rows = StreamerRepository(db).get_all_streamers()

    assert {row.id: row.recording_enabled for row in rows} == {1: True, 2: True}


@pytest.mark.parametrize("visible_channels", [1, 2])
def test_channel_list_does_not_default_settings_in_unusable_transaction(
    catalog_engine, visible_channels
):
    with Session(catalog_engine) as db, db.begin():
        db.add_all([channel(1), channel(2, test_data=visible_channels == 1)])
    StreamerRecordingSettings.__table__.drop(catalog_engine)

    def invalidate_on_error(context):
        # SQLite's missing-table error alone leaves the transaction usable.
        context.is_disconnect = True

    event.listen(catalog_engine, "handle_error", invalidate_on_error, once=True)
    with Session(catalog_engine) as db:
        assert StreamerRepository(db).get_all_streamers() == []
