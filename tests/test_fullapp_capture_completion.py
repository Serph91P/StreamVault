"""Exercise the full-app capture wait predicate without Docker or media tools."""

from datetime import datetime, timezone

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.database import Base
from app.models import Recording, RecordingProcessingState, Stream, Streamer
from app.models.background_task import BackgroundTask
from test_fullapp_queue_restart import _capture_chain_completed


@pytest.mark.parametrize(
    "incomplete",
    [
        "running_task",
        "running_domain",
        "missing_mapping",
        "duplicate_id",
        "extra_duplicate_id",
        "missing_row",
        "failed_task",
        "unrelated_completed_row",
    ],
)
def test_capture_wait_requires_all_six_mapped_tasks(tmp_path, incomplete):
    engine = create_engine(f"sqlite:///{tmp_path / 'capture.db'}")
    try:
        Base.metadata.create_all(
            engine,
            tables=[model.__table__ for model in (
                Streamer, Stream, Recording, RecordingProcessingState, BackgroundTask,
            )],
        )
        sessions = sessionmaker(engine)
        now = datetime.now(timezone.utc)
        task_ids = {
            step: f"capture-{step}"
            for step in ("metadata", "chapters", "mp4_remux", "mp4_validation", "thumbnail", "cleanup")
        }
        cleanup_id = task_ids["cleanup"]
        with sessions() as db:
            streamer = Streamer(username="capture-fixture", twitch_id="capture-fixture")
            db.add(streamer)
            db.flush()
            stream = Stream(streamer_id=streamer.id, started_at=now)
            db.add(stream)
            db.flush()
            recording = Recording(stream_id=stream.id, start_time=now, status="completed")
            db.add(recording)
            db.flush()
            recording_id = recording.id
            state = RecordingProcessingState(
                recording_id=recording_id, stream_id=stream.id, streamer_id=streamer.id,
                cleanup_status="running",
            )
            mapping = task_ids.copy()
            if incomplete == "missing_mapping":
                del mapping["cleanup"]
            elif incomplete == "duplicate_id":
                mapping["cleanup"] = mapping["thumbnail"]
            elif incomplete == "extra_duplicate_id":
                mapping["extra"] = cleanup_id
            state.set_task_ids(mapping)
            db.add(state)
            for step, task_id in task_ids.items():
                status = "completed"
                owner_id = recording_id
                if task_id == cleanup_id:
                    if incomplete == "missing_row":
                        continue
                    if incomplete == "unrelated_completed_row":
                        task_id = "other-capture-cleanup"
                        owner_id = recording_id + 1
                    if incomplete == "running_task":
                        status = "running"
                    elif incomplete == "failed_task":
                        status = "failed"
                db.add(BackgroundTask(
                    id=task_id, task_type=step, status=status,
                    payload={"recording_id": owner_id}, streamer_key="capture-fixture",
                    priority=0, created_at=now, ready_at=now, max_retries=0,
                ))
            db.commit()

        if incomplete != "running_domain":
            with sessions() as handler:
                state = handler.query(RecordingProcessingState).filter_by(recording_id=recording_id).one()
                state.cleanup_status = "completed"
                handler.commit()

        assert not _capture_chain_completed(sessions, recording_id)

        if incomplete == "running_task":
            # The worker's separate durable finish commits after the domain status.
            with sessions() as worker:
                worker.get(BackgroundTask, cleanup_id).status = "completed"
                worker.commit()
            assert _capture_chain_completed(sessions, recording_id)
    finally:
        engine.dispose()
