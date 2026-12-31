"""Recording history projects only a verified publication for that capture."""

from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from secrets import token_urlsafe
import subprocess

import httpx
import pytest
from pydantic import SecretStr
from sqlalchemy import event

from app.config.settings import Settings
from app.database import Base, DatabaseLifecycle
from app.lifespan import _close_application_images
from app.main import create_app
from app.models import Recording, RecordingProcessingState, Stream, Streamer
from app.services.processing.post_processing_task_handlers import (
    PostProcessingTaskHandlers,
)
from app.services.processing.recording_task_factory import RecordingTaskFactory

LATEST = "/api/recordings/latest"
RECENT = "/api/recordings/recent"
START = datetime(2026, 1, 2, 3, 4, 5, tzinfo=timezone.utc)


@asynccontextmanager
async def history_app(root):
    root.mkdir()
    database = DatabaseLifecycle("sqlite:///:memory:")
    app = create_app(
        settings=Settings(
            ENVIRONMENT="test",
            auth_jwt_secret=SecretStr(token_urlsafe(48)),
            RECORDING_DIRECTORY=str(root),
            _env_file=None,
        ),
        database=database,
    )
    statements = []

    def record_statement(conn, cursor, statement, params, context, executemany):
        compiled = context.compiled
        is_read = (
            compiled.statement.is_select
            if compiled is not None
            else statement.lstrip().startswith("SELECT")
        )
        statements.append((statement, is_read))

    try:
        Base.metadata.create_all(database.sync_engine)
        event.listen(database.sync_engine, "before_cursor_execute", record_statement)
        event.listen(
            database.async_engine.sync_engine, "before_cursor_execute", record_statement
        )
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport, base_url="https://localhost:8000"
        ) as client:
            credentials = {"username": "history-admin", "password": token_urlsafe(32)}
            for endpoint in ("/auth/setup", "/auth/login"):
                status = (await client.post(endpoint, json=credentials)).status_code
                assert status == 200
            yield client, database.sync_session_factory, statements, transport
    finally:
        await _close_application_images(app)
        await app.state.websocket_manager.close_all()
        await database.adispose()


def capture(recording_id, stream_id, path, *, status="completed"):
    return Recording(
        id=recording_id,
        stream_id=stream_id,
        path=path,
        status=status,
        start_time=START,
        end_time=START + timedelta(seconds=recording_id),
        duration=recording_id,
    )


def processing(recording_id, stream_id=1, streamer_id=1, **overrides):
    return RecordingProcessingState(
        recording_id=recording_id,
        stream_id=stream_id,
        streamer_id=streamer_id,
        **(
            {"mp4_remux_status": "completed", "mp4_validation_status": "completed"}
            | overrides
        ),
    )


async def read_history(client, statements, path):
    statements.clear()
    response = await client.get(path)
    assert response.status_code == 200
    assert all(is_read for _, is_read in statements), statements
    assert sum("FROM recordings" in sql for sql, _ in statements) == 1, statements
    return response.json(), len(statements)


@pytest.mark.parametrize("linked_directory", [False, True], ids=["direct", "alias"])
@pytest.mark.parametrize("sibling_id", [None, 6, 8], ids=["alone", "older", "newer"])
async def test_history_reports_the_mp4_after_real_remux_and_cleanup(
    tmp_path, linked_directory, sibling_id
):
    root = tmp_path / "recordings"
    async with history_app(root) as (client, sessions, statements, transport):
        disk = root / "disk"
        disk.mkdir()
        directory = disk
        if linked_directory:
            directory = root / "mount"
            directory.symlink_to(disk, target_is_directory=True)
        source = directory / "episode.ts"
        published = disk / "episode.mp4"
        sibling = directory / "other-episode.ts"
        subprocess.run(
            [
                "ffmpeg",
                "-v",
                "error",
                "-f",
                "lavfi",
                "-i",
                "testsrc2=s=640x360:r=25",
                "-f",
                "lavfi",
                "-i",
                "anullsrc",
                "-t",
                "8",
                "-c:v",
                "mpeg2video",
                "-b:v",
                "8M",
                "-minrate",
                "8M",
                "-maxrate",
                "8M",
                "-bufsize",
                "16M",
                "-threads",
                "1",
                "-c:a",
                "aac",
                str(source),
            ],
            check=True,
            timeout=30,
        )
        if sibling_id is not None:
            sibling.write_bytes(source.read_bytes())
        with sessions.begin() as db:
            db.add(Streamer(id=1, username="sample", twitch_id="sample"))
            db.flush()
            db.add(
                Stream(
                    id=1,
                    streamer_id=1,
                    title="Episode",
                    started_at=START,
                    recording_path=str(source),
                )
            )
            db.flush()
            db.add(capture(7, 1, str(source)))
            if sibling_id is not None:
                db.add(capture(sibling_id, 1, str(sibling)))

        async def assert_history_paths(episode):
            latest, _ = await read_history(client, statements, LATEST)
            recent, _ = await read_history(client, statements, RECENT)
            expected = {7: str(episode)}
            if sibling_id is not None:
                expected[sibling_id] = str(sibling)
            assert latest["recording"] == recent["recordings"][0]
            assert [
                (row["id"], row["file_path"]) for row in recent["recordings"]
            ] == sorted(expected.items(), reverse=True)

        await assert_history_paths(source)
        tasks = RecordingTaskFactory.create_post_processing_chain(
            1,
            7,
            str(source),
            str(directory),
            "sample",
            START.isoformat(),
            settings=Settings(RECORDING_DIRECTORY=str(root), _env_file=None),
            session_factory=sessions,
        )
        payloads = {task.type: task.payload for task in tasks}
        handlers = PostProcessingTaskHandlers(
            session_factory=sessions,
            connection_manager=transport.app.state.websocket_manager,
            recordings_root_provider=lambda: root,
        )
        try:
            await handlers.handle_mp4_remux(payloads["mp4_remux"])
            await handlers.handle_mp4_validation(payloads["mp4_validation"])
            await handlers.handle_cleanup(payloads["cleanup"])
        finally:
            await handlers.cleanup()
        assert not source.exists()
        if sibling_id is not None:
            assert sibling.is_file()
        with sessions() as db:
            state = db.query(RecordingProcessingState).one()
            assert (
                state.mp4_remux_status
                == state.mp4_validation_status
                == state.cleanup_status
                == "completed"
            )
            assert db.get(Recording, 7).path == str(source)
            assert db.get(Stream, 1).recording_path == str(published)
        response = await client.get(
            "/api/videos/1/stream", headers={"Range": "bytes=0-63"}
        )
        assert response.status_code == 206
        with published.open("rb") as media:
            assert len(response.content) == 64
            assert response.content == media.read(64)
        for _ in range(2):
            await assert_history_paths(published)


@pytest.mark.parametrize("endpoint", [LATEST, RECENT])
async def test_history_switches_only_the_completed_capture_path(tmp_path, endpoint):
    root = tmp_path / "owner"
    source = str(root / "episode.ts")
    published = str(root / "episode.mp4")
    async with history_app(root) as (client, sessions, statements, _):
        with sessions.begin() as db:
            db.add(Streamer(id=1, username="sample", twitch_id="sample"))
            db.flush()
            db.add(Stream(id=1, streamer_id=1, title="Episode", recording_path=source))
            db.flush()
            db.add(capture(7, 1, source))

        expected = {
            "id": 7,
            "stream_id": 1,
            "streamer_name": "sample",
            "title": "Episode",
            "started_at": "2026-01-02T03:04:05",
            "ended_at": "2026-01-02T03:04:12",
            "duration": 7,
            "file_path": source,
            "status": "completed",
        }
        before, before_count = await read_history(client, statements, endpoint)
        assert before == (
            {"recording": expected}
            if endpoint == LATEST
            else {"recordings": [expected]}
        )

        with sessions.begin() as db:
            db.get(Stream, 1).recording_path = published
            db.add(processing(7, cleanup_status="completed"))

        expected["file_path"] = published
        for _ in range(2):
            after, after_count = await read_history(client, statements, endpoint)
            assert after_count == before_count
            row = after["recording"] if endpoint == LATEST else after["recordings"][0]
            assert row["file_path"] == published
            assert after == (
                {"recording": expected}
                if endpoint == LATEST
                else {"recordings": [expected]}
            )
        with sessions() as db:
            assert db.get(Recording, 7).path == source

        alternate = str(root / "newer.ts")
        with sessions.begin() as db:
            db.add_all(
                [capture(8, 1, alternate), capture(9, 1, None, status="recording")]
            )
            db.flush()
            db.add(processing(8))
        latest, _ = await read_history(client, statements, LATEST)
        one, one_count = await read_history(client, statements, f"{RECENT}?limit=1")
        all_rows, all_count = await read_history(
            client, statements, f"{RECENT}?limit=50"
        )
        assert latest["recording"] == one["recordings"][0]
        assert one_count == all_count == before_count
        assert [(row["id"], row["file_path"]) for row in all_rows["recordings"]] == [
            (8, alternate),
            (7, published),
        ]
        assert one["recordings"] == all_rows["recordings"][:1]
        assert (await client.get(f"{RECENT}?limit=0")).status_code == 422
        assert (await client.get(f"{RECENT}?limit=51")).status_code == 422


@pytest.mark.parametrize("tie_count", [3, 60])
async def test_history_ties_have_stable_descending_id_prefixes(tmp_path, tie_count):
    root = tmp_path / "owner"
    async with history_app(root) as (client, sessions, statements, _):
        with sessions.begin() as db:
            db.add(Streamer(id=1, username="sample", twitch_id="sample"))
            db.flush()
            db.add(Stream(id=1, streamer_id=1))
            db.flush()
            tied_end = START + timedelta(minutes=2)
            for i in range(1, tie_count + 1):
                tied = capture(i, 1, str(root / f"{i}.ts"))
                tied.end_time = tied_end
                db.add(tied)
            older = capture(70, 1, str(root / "older.ts"))
            without_end = capture(71, 1, str(root / "without-end.ts"))
            without_end.end_time = None
            failed = capture(72, 1, str(root / "failed.ts"), status="failed")
            failed.end_time = tied_end
            db.add_all([older, without_end, failed])

        # SQLite sorts NULL last for DESC; the larger IDs don't outrank newer ends.
        expected = [*range(tie_count, 0, -1), 70, 71]
        for _ in range(2):
            latest, _ = await read_history(client, statements, LATEST)
            pages = {}
            for limit in (1, 10, 50):
                payload, _ = await read_history(
                    client, statements, f"{RECENT}?limit={limit}"
                )
                pages[limit] = payload["recordings"]
                assert [row["id"] for row in pages[limit]] == expected[:limit]

            assert latest["recording"] == pages[1][0]
            assert pages[1] == pages[50][:1]
            assert pages[10] == pages[50][:10]

        # SQLite can happen to preserve the inner order. Assert the order at
        # both SQL boundaries so the regression doesn't rely on a query plan.
        (sql,) = (sql for sql, _ in statements if "FROM recordings" in sql)
        sql = " ".join(sql.split())
        assert "ORDER BY recordings.end_time DESC, recordings.id DESC LIMIT " in sql
        assert sql.endswith("ORDER BY history_page.end_time DESC, history_page.id DESC")


async def test_history_catalog_work_is_bounded_for_a_wider_page(tmp_path):
    root = tmp_path / "owner"
    async with history_app(root) as (client, sessions, statements, _):
        with sessions.begin() as db:
            db.add(Streamer(id=1, username="sample", twitch_id="sample"))
            db.flush()
            db.add_all(
                Stream(id=i, streamer_id=1, recording_path=str(root / f"{i}.mp4"))
                for i in range(1, 1001)
            )
            db.flush()
            db.add_all(capture(i, i, str(root / f"{i}.ts")) for i in range(1, 1001))
            db.flush()
            db.add_all(processing(i, stream_id=i) for i in range(951, 1001))

        # Count SQLite VM work instead of timing a request on a shared runner.
        steps = 0

        def tick():
            nonlocal steps
            steps += 1
            return 0

        with sessions() as db:
            connection = db.connection().connection.driver_connection
        connection.set_progress_handler(tick, 100)
        try:
            latest, _ = await read_history(client, statements, LATEST)
            single = steps
            steps = 0
            recent, _ = await read_history(client, statements, f"{RECENT}?limit=50")
        finally:
            connection.set_progress_handler(None, 0)

        assert latest["recording"] == recent["recordings"][0]
        assert [(row["id"], row["file_path"]) for row in recent["recordings"]] == [
            (i, str(root / f"{i}.mp4")) for i in range(1000, 950, -1)
        ]
        # Allow ample work for a few passes over the catalog, but not one per row.
        assert 0 < single < 2000 and 0 < steps < 2000, (single, steps)


@pytest.mark.parametrize(
    "case",
    [
        "remux-failed",
        "validation-failed",
        "validation-pending",
        "no-state",
        "wrong-stream",
        "wrong-streamer",
        "no-source",
        "no-publication",
        "different-directory",
        "other-recording-state",
        "shared-source",
        "unstored-peer-source",
        "foreign-capture",
        "foreign-stream",
        "already-mp4",
    ],
)
async def test_ambiguous_or_unpublished_history_keeps_own_path(tmp_path, case):
    root = tmp_path / "owner"
    source = str(root / "episode.ts")
    published = str(root / "episode.mp4")
    original = {
        "no-source": None,
        "already-mp4": str(root / "existing.mp4"),
    }.get(case, source)
    stream_path = {
        "no-publication": None,
        "different-directory": str(root / "other" / "episode.mp4"),
    }.get(case, published)

    async with history_app(root) as (client, sessions, statements, _):
        # A similarly named file alone must not make any fallback eligible.
        (root / "episode.mp4").write_bytes(b"not a publication proof")
        with sessions.begin() as db:
            db.add_all(
                [
                    Streamer(id=1, username="sample", twitch_id="sample"),
                    Streamer(id=2, username="foreign", twitch_id="foreign"),
                ]
            )
            db.flush()
            db.add_all(
                [
                    Stream(id=1, streamer_id=1, recording_path=stream_path),
                    Stream(
                        id=2,
                        streamer_id=2,
                        recording_path=published if case == "foreign-stream" else None,
                    ),
                ]
            )
            db.flush()
            db.add(capture(7, 1, original))
            if case == "shared-source":
                db.add(capture(6, 1, source))
            elif case == "unstored-peer-source":
                db.add(capture(6, 1, None))
            elif case == "foreign-capture":
                db.add(capture(6, 2, published, status="failed"))
            elif case == "other-recording-state":
                db.add(capture(6, 1, str(root / "older.ts")))
            db.flush()
            if case == "unstored-peer-source":
                db.add(processing(6))
            if case != "no-state":
                db.add(
                    processing(
                        6 if case == "other-recording-state" else 7,
                        stream_id=2 if case == "wrong-stream" else 1,
                        streamer_id=2 if case == "wrong-streamer" else 1,
                        mp4_remux_status="failed"
                        if case == "remux-failed"
                        else "completed",
                        mp4_validation_status={
                            "validation-failed": "failed",
                            "validation-pending": "pending",
                        }.get(case, "completed"),
                    )
                )

        latest, _ = await read_history(client, statements, LATEST)
        recent, _ = await read_history(client, statements, f"{RECENT}?limit=1")
        assert latest["recording"] == recent["recordings"][0]
        assert latest["recording"]["id"] == 7
        assert latest["recording"]["file_path"] == original


async def test_history_auth_and_publication_are_bound_to_the_application_owner(
    tmp_path,
):
    first, second = tmp_path / "first", tmp_path / "second"
    async with (
        history_app(first) as (a, a_sessions, a_sql, _),
        history_app(second) as (b, b_sessions, b_sql, b_transport),
    ):
        for root, sessions in ((first, a_sessions), (second, b_sessions)):
            with sessions.begin() as db:
                db.add(Streamer(id=1, username=root.name, twitch_id=root.name))
                db.flush()
                db.add(
                    Stream(
                        id=1, streamer_id=1, recording_path=str(root / "episode.mp4")
                    )
                )
                db.flush()
                db.add(capture(7, 1, str(root / "episode.ts")))
                db.flush()
                if root == first:
                    db.add(processing(7))

        for endpoint in (LATEST, RECENT):
            async with httpx.AsyncClient(
                transport=b_transport,
                base_url="https://localhost:8000",
                headers={"Accept": "application/json"},
            ) as anonymous:
                assert (await anonymous.get(endpoint)).status_code == 401
                anonymous.cookies.update(a.cookies)
                assert (await anonymous.get(endpoint)).status_code == 401
            for client, statements, expected in (
                (a, a_sql, first / "episode.mp4"),
                (b, b_sql, second / "episode.ts"),
            ):
                data, _ = await read_history(client, statements, endpoint)
                row = data["recording"] if endpoint == LATEST else data["recordings"][0]
                assert row["file_path"] == str(expected)
                assert row["streamer_name"] == expected.parent.name


@pytest.mark.parametrize(
    "conflict",
    [
        "sibling",
        "direct-sibling",
        "sibling-mp4",
        "unknown-sibling",
        "different-directory-sibling",
        "canonical-claim",
        "outside-root",
        "linked-ts",
        "linked-mp4",
        "missing-mp4",
        "broken-directory",
    ],
)
async def test_history_requires_an_unambiguous_publication_with_directory_aliases(
    tmp_path, conflict
):
    root = tmp_path / "recordings"
    async with history_app(root) as (client, sessions, statements, _):
        disk = (tmp_path if conflict == "outside-root" else root) / "disk"
        if conflict != "broken-directory":
            disk.mkdir()
        mount = root / "mount"
        mount.symlink_to(disk, target_is_directory=True)
        canonical_source = disk / 'episode_"%.ts'
        source = (
            disk if conflict == "direct-sibling" else mount
        ) / canonical_source.name
        published = canonical_source.with_suffix(".mp4")
        if conflict == "linked-mp4":
            other = disk / "other.mp4"
            other.touch()
            published.symlink_to(other)
        elif conflict not in {"missing-mp4", "broken-directory"}:
            published.touch()
        if conflict == "linked-ts":
            source.symlink_to(disk / "other.ts")
        with sessions.begin() as db:
            db.add(Streamer(id=1, username="sample", twitch_id="sample"))
            db.flush()
            db.add(Stream(id=1, streamer_id=1, recording_path=str(published)))
            db.add(Stream(id=2, streamer_id=1))
            db.flush()
            db.add(capture(7, 1, str(source)))
            if conflict in {"sibling", "direct-sibling", "sibling-mp4"}:
                other_mount = root / "other-mount"
                other_mount.symlink_to(disk, target_is_directory=True)
                peer = other_mount / (
                    published.name if conflict == "sibling-mp4" else source.name
                )
                db.add(capture(6, 1, str(peer)))
            elif conflict == "unknown-sibling":
                db.add(capture(6, 1, None, status="recording"))
            elif conflict == "different-directory-sibling":
                other_directory = root / "different-disk"
                other_directory.mkdir()
                db.add(capture(6, 1, str(other_directory / source.name)))
            elif conflict == "canonical-claim":
                db.add(capture(6, 2, str(canonical_source)))
            db.flush()
            db.add(processing(7))

        latest, _ = await read_history(client, statements, LATEST)
        recent, _ = await read_history(client, statements, RECENT)
        expected = published if conflict == "different-directory-sibling" else source
        assert latest["recording"]["file_path"] == str(expected)
        assert recent["recordings"][0] == latest["recording"]
