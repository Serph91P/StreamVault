"""Run explicitly with pytest and an isolated STREAMVAULT_POSTGRES_TEST_URL."""

import os
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, event
from sqlalchemy.orm import Session

from app.database import Base
from app.models import Recording, RecordingProcessingState, Stream, Streamer
from app.routes.recordings import get_latest_recording, get_recent_recordings


CATALOG_SIZE = 100_000


def catalog_rows(plan, relation):
    own = 0
    if plan.get("Relation Name") == relation:
        own = (plan["Actual Rows"] + plan.get("Rows Removed by Filter", 0)) * plan[
            "Actual Loops"
        ]
    return own + sum(catalog_rows(child, relation) for child in plan.get("Plans", ()))


@pytest.mark.parametrize("alias", [False, True], ids=["direct", "alias"])
def test_history_catalog_work_does_not_scale_with_page_size(tmp_path, alias):
    published_dir = "/synthetic"
    source_dir = published_dir
    if alias:
        canonical = tmp_path / "canonical"
        canonical.mkdir()
        linked = tmp_path / "linked"
        linked.symlink_to(canonical, target_is_directory=True)
        published_dir, source_dir = str(canonical), str(linked)
        for i in range(CATALOG_SIZE, CATALOG_SIZE - 50, -1):
            (canonical / f"{i}.mp4").touch()
    engine = create_engine(os.environ["STREAMVAULT_POSTGRES_TEST_URL"])
    try:
        with engine.connect() as conn, conn.begin() as transaction:
            schema = f"history_probe_{uuid4().hex}"
            conn.exec_driver_sql(f"CREATE SCHEMA {schema}")
            conn.exec_driver_sql(f"SET LOCAL search_path TO {schema}")
            Base.metadata.create_all(
                conn,
                tables=[
                    model.__table__
                    for model in (Streamer, Stream, Recording, RecordingProcessingState)
                ],
                checkfirst=False,
            )
            conn.exec_driver_sql(
                "INSERT INTO streamers (id, username, twitch_id, is_test_data) "
                "VALUES (1, 'sample', 'sample', false)"
            )
            conn.exec_driver_sql(
                "INSERT INTO streams (id, streamer_id, recording_path) "
                f"SELECT n, 1, %s || '/' || n || '.mp4' FROM generate_series(1, {CATALOG_SIZE}) n",
                (published_dir,),
            )
            conn.exec_driver_sql(
                "INSERT INTO recordings (id, stream_id, start_time, end_time, status, path) "
                f"SELECT id, CASE WHEN id <= 50 THEN id + {CATALOG_SIZE - 50} ELSE id END, "
                "timestamp '2020-01-01', timestamp '2020-01-01' + id * interval '1 minute', "
                "'completed', %s || '/' || id || '.ts' FROM streams",
                (source_dir,),
            )
            conn.exec_driver_sql(
                "INSERT INTO recording_processing_state "
                "(recording_id, stream_id, streamer_id, mp4_remux_status, mp4_validation_status, "
                "metadata_status, chapters_status, thumbnail_status, cleanup_status) "
                "SELECT recordings.id, stream_id, streamer_id, 'completed', 'completed', "
                "'completed', 'completed', 'completed', 'completed' FROM recordings "
                "JOIN streams ON streams.id = stream_id"
            )
            for table in (
                "streamers",
                "streams",
                "recordings",
                "recording_processing_state",
            ):
                conn.exec_driver_sql(f"ANALYZE {table}")

            for limit in (1, 10, 50):
                statements = []

                def capture(_conn, _cursor, sql, params, context, _executemany):
                    assert context.compiled.statement.is_select
                    statements.append((sql, params))

                event.listen(conn, "before_cursor_execute", capture)
                try:
                    with Session(conn) as session:
                        if limit == 1:
                            rows = [get_latest_recording(session, str(tmp_path))["recording"]]
                        else:
                            rows = get_recent_recordings(limit, session, str(tmp_path))["recordings"]
                finally:
                    event.remove(conn, "before_cursor_execute", capture)
                assert [(r["id"], r["file_path"]) for r in rows] == [
                    (i, f"{published_dir}/{i}.mp4")
                    for i in range(CATALOG_SIZE, CATALOG_SIZE - limit, -1)
                ]
                ((sql, params),) = statements
                plan = conn.exec_driver_sql(
                    "EXPLAIN (ANALYZE, FORMAT JSON, TIMING OFF) " + sql, params
                ).scalar_one()[0]["Plan"]
                # Count visited rows, not planner node types or elapsed time.
                # Allow one streams pass, two recordings passes (page + claims),
                # plus ample room for keyed lookups, including missing siblings.
                assert catalog_rows(plan, "streams") <= CATALOG_SIZE + 10 * limit
                assert catalog_rows(plan, "recordings") <= 2 * CATALOG_SIZE + 10 * limit
            if alias:
                # The older sibling is outside every page. A different alias
                # of the same directory now makes its claim indistinguishable.
                peer_alias = tmp_path / "other-link"
                peer_alias.symlink_to(canonical, target_is_directory=True)
                conn.exec_driver_sql(
                    "UPDATE recordings SET path = %s WHERE id = 50",
                    (str(peer_alias / f"{CATALOG_SIZE}.ts"),),
                )
                with Session(conn) as session:
                    latest = get_latest_recording(session, str(tmp_path))["recording"]
                    recent = get_recent_recordings(50, session, str(tmp_path))["recordings"]
                assert latest == recent[0]
                assert latest["file_path"] == f"{source_dir}/{CATALOG_SIZE}.ts"
            transaction.rollback()
    finally:
        engine.dispose()
