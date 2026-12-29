"""Finite writers must finish the same recording on either side of startup."""

import asyncio
import subprocess
import sys
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from importlib import import_module
from pathlib import Path
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

from app.config.settings import get_settings
from app.database import Base
from app.models import Recording, Stream, Streamer
from app.models.background_task import BackgroundTask
from app.models.upstream import TwitchUpstreamLease
from app.services.background_queue_service import BackgroundQueueService
from app.services.communication.websocket_manager import ConnectionManager
from app.services.init.startup_init import (
    recover_active_recordings,
    unified_recovery_scan,
)
from app.services.processing.post_processing_task_handlers import (
    PostProcessingTaskHandlers,
)
from app.services.recording.recording_manager import RecordingManager
from app.services.recording.recording_orchestrator import RecordingOrchestrator
from app.services.recording.recording_service import RecordingService
from app.services.recording.recording_values import SEGMENT_PUBLICATION_FAILED
from app.services.recording.unified_recovery_service import UnifiedRecoveryService


RECORDING_JOBS = [
    "chapters_generation",
    "cleanup",
    "metadata_generation",
    "mp4_remux",
    "mp4_validation",
    "thumbnail_generation",
]


def decoded_frames(path):
    return int(
        subprocess.check_output(
            [
                "ffprobe",
                "-v",
                "error",
                "-count_frames",
                "-select_streams",
                "v:0",
                "-show_entries",
                "stream=nb_read_frames",
                "-of",
                "csv=p=0",
                str(path),
            ],
            text=True,
            timeout=10,
        ).split()[0]
    )


@pytest.fixture(scope="module")
def source_ts(tmp_path_factory):
    path = tmp_path_factory.mktemp("finite-source") / "fixture.ts"
    subprocess.run(
        [
            "ffmpeg",
            "-nostdin",
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            "testsrc2=size=128x72:rate=25",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=997:sample_rate=48000",
            "-t",
            "2",
            "-c:v",
            "libx264",
            "-threads:v",
            "1",
            "-preset",
            "ultrafast",
            "-c:a",
            "aac",
            "-f",
            "mpegts",
            str(path),
        ],
        check=True,
    )
    return path


async def offline(*args, **kwargs):
    return None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "mode",
    [
        "early",
        "early_observed",
        "early_unleased",
        "early_stop",
        "shutdown",
        "shutdown_finalizing",
        "shutdown_finalizing_unleased",
        "shutdown_unleased",
        "live_stop",
        "live_stop_with_media",
        "early_resume_foreign",
        "early_collision",
        "late",
        "exit1",
        "empty",
        "missing",
        "invalid",
        "stale",
        "foreign",
        "stale_sibling",
    ],
)
async def test_finite_writer_admission(tmp_path, monkeypatch, source_ts, mode):
    """Place the writer's actual exit deterministically on either side of startup."""
    engine = create_engine(f"sqlite:///{tmp_path / 'catalog.db'}")
    sessions = sessionmaker(engine)
    Base.metadata.create_all(engine)
    with sessions.begin() as session:
        session.add(
            Streamer(
                id=1,
                twitch_id="" if mode.endswith("_unleased") else "42",
                username="finite",
            )
        )
        session.add(
            Stream(
                id=1,
                streamer_id=1,
                title="Finite",
                started_at=datetime.now(timezone.utc),
            )
        )

    settings = get_settings().model_copy(
        update={"RECORDING_DIRECTORY": str(tmp_path / "recordings")}
    )
    queue = BackgroundQueueService.for_application(None, session_factory=sessions)
    connections = ConnectionManager()
    orchestrator = RecordingOrchestrator(
        settings=settings,
        session_factory=sessions,
        queue_service=queue,
        connection_manager=connections,
    )
    manager = orchestrator.process_manager
    lifecycle = orchestrator.lifecycle_manager
    notifications = []
    websocket_events = []
    status_writes = []
    started, release_start = asyncio.Event(), asyncio.Event()
    finalizing, release_finalization = asyncio.Event(), asyncio.Event()
    shutdown_before_move = mode.startswith("shutdown_finalizing")

    async def websocket(message):
        websocket_events.append(message["type"])
        if (
            mode
            in {
                "early_stop",
                "shutdown",
                "shutdown_unleased",
                "live_stop",
                "live_stop_with_media",
            }
            and message["type"] == "recording_started"
        ):
            started.set()
            await release_start.wait()

    async def completed(stream_id, **kwargs):
        published = Path(kwargs["output_path"])
        assert published.is_file() and published.suffix == ".ts"
        notifications.append(stream_id)

    process_module = import_module("app.services.recording.process_manager")
    real_media_process = process_module.media_process

    @asynccontextmanager
    async def pause_before_move(*args, **kwargs):
        async with real_media_process(*args, **kwargs) as result:
            yield result
        if (
            (mode == "early_stop" or shutdown_before_move)
            and "concat" in args
            and not finalizing.is_set()
        ):
            stage = Path(args[-1])
            assert stage.is_file() and decoded_frames(stage) == 50
            assert not notifications
            finalizing.set()
            await release_finalization.wait()

    monkeypatch.setattr(process_module, "media_process", pause_before_move)

    database_update = orchestrator.database_service.update_recording_status

    async def update_status(recording_id, status, **kwargs):
        await database_update(recording_id, status, **kwargs)
        status_writes.append(status)

    manager.logging_service = None
    lifecycle.recording_logger = None
    monkeypatch.setattr(connections, "send_notification", websocket)
    monkeypatch.setattr(
        orchestrator.database_service, "update_recording_status", update_status
    )
    monkeypatch.setattr(manager, "_resolve_recording_token", offline)
    monkeypatch.setattr(
        manager,
        "_get_external_notification_service",
        lambda: SimpleNamespace(
            send_recording_notification=offline,
            send_recording_completion=completed,
        ),
    )

    launches = []
    writer = """
import sys
from pathlib import Path
mode, source, target = sys.argv[1:]
if mode == 'live_stop_with_media':
    Path(target).write_bytes(Path(source).read_bytes())
if mode in ('late', 'early_observed', 'live_stop', 'live_stop_with_media'):
    assert sys.stdin.buffer.read(1) == b'x'
if mode.startswith(('early', 'shutdown')) or mode in ('late', 'exit1', 'stale_sibling'):
    Path(target).write_bytes(Path(source).read_bytes())
elif mode == 'empty':
    Path(target).touch()
elif mode == 'invalid':
    Path(target).write_bytes(b'invalid transport stream' * 188)
elif mode == 'foreign':
    Path(target).symlink_to(source)
sys.exit(1 if mode == 'exit1' else 0)
"""

    segment = None
    old_target = None
    create_process = asyncio.create_subprocess_exec

    def command(*, output_path, **kwargs):
        nonlocal segment, old_target
        segment = Path(output_path)
        if mode == "stale":
            segment.write_bytes(source_ts.read_bytes())
        if mode == "stale_sibling":
            segment.with_name("unrelated_part002.ts").write_bytes(
                source_ts.read_bytes()
            )
        if mode == "early_collision":
            old_target = (
                segment.parent.parent
                / f"{segment.parent.name.removesuffix('_segments')}.ts"
            )
            old_target.write_bytes(b"not the current capture")
        return [sys.executable, "-S", "-c", writer, mode, str(source_ts), output_path]

    async def launch(*args, **kwargs):
        if len(args) < 4 or args[3] != writer:
            return await create_process(*args, **kwargs)
        child = await create_process(*args, stdin=asyncio.subprocess.PIPE, **kwargs)
        launches.append(child)
        if mode not in {"late", "early_observed", "live_stop", "live_stop_with_media"}:
            await child.wait()
        if mode == "live_stop_with_media":
            expected = source_ts.read_bytes()
            async with asyncio.timeout(5):
                while (
                    segment is None
                    or not segment.exists()
                    or segment.read_bytes() != expected
                ):
                    await asyncio.sleep(0.01)
        return child

    inspect_process = manager.upstream_coordinator.inspect_process_identity

    async def inspect_then_exit(pid):
        identity = await inspect_process(pid)
        launches[0].stdin.write(b"x")
        await launches[0].wait()
        return identity

    if mode == "early_observed":
        monkeypatch.setattr(
            manager.upstream_coordinator, "inspect_process_identity", inspect_then_exit
        )

    monkeypatch.setattr(process_module, "get_streamlink_command", command)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", launch)

    def catalog():
        with sessions() as session:
            return (
                session.scalars(select(Recording)).one(),
                session.scalars(
                    select(BackgroundTask).order_by(BackgroundTask.id)
                ).all(),
                session.scalars(select(TwitchUpstreamLease.state)).all(),
            )

    if mode == "early_resume_foreign":
        folder = Path(settings.RECORDING_DIRECTORY) / "finite_interrupted_segments"
        folder.mkdir(parents=True)
        owned = folder / "finite_interrupted_part001.ts"
        foreign = folder / "unrelated_part002.ts"
        for path in (owned, foreign):
            path.write_bytes(source_ts.read_bytes())
        prior = await orchestrator.database_service.create_recording(
            1, str(folder.parent / "finite_interrupted.ts")
        )
        assert prior is not None
        reservation = await manager.upstream_coordinator.reserve(
            channel_key="42", auth_key=None, purpose="RECORDING", recording_id=prior.id
        )
        assert await manager.upstream_coordinator.release(
            channel_key="42",
            generation=reservation.generation,
            reason="reconciled_stale_process",
        )
        with sessions.begin() as session:
            session.scalars(select(TwitchUpstreamLease)).one().expires_at = (
                datetime.now(timezone.utc) - timedelta(minutes=1)
            )
        recovery = UnifiedRecoveryService(
            session_factory=sessions,
            settings=settings,
            recording_manager=orchestrator,
            queue_service=queue,
        )
        start = asyncio.create_task(
            recovery._resume_live_recording(prior.id, folder, "finite")
        )
    else:
        start = asyncio.create_task(orchestrator.start_recording(1, 1, quality="best"))
    try:
        if mode == "early_resume_foreign":
            admitted = await start
            monitor = orchestrator.state_manager.get_recording_task(2)
            if monitor is not None:
                await asyncio.wait_for(asyncio.shield(monitor), timeout=15)
            assert not admitted
            with sessions() as session:
                rows = session.scalars(select(Recording).order_by(Recording.id)).all()
                assert [(row.id, row.status) for row in rows] == [
                    (1, "recording"),
                    (2, "failed"),
                ]
                assert not any(Path(row.path).is_file() for row in rows)
                assert not session.scalars(select(BackgroundTask)).all()
                assert (
                    session.scalars(select(TwitchUpstreamLease.state)).one()
                    == "RELEASED"
                )
            assert len(launches) == 1 and launches[0].returncode == 0
            assert segment is not None and len({segment, owned, foreign}) == 3
            assert all(
                path.read_bytes() == source_ts.read_bytes()
                for path in (segment, owned, foreign)
            )
            assert not manager.active_processes and not manager.long_stream_processes
            assert not orchestrator.state_manager.active_recordings
            return
        if mode.startswith("live_stop"):
            await asyncio.wait_for(started.wait(), timeout=10)
            assert launches[0].returncode is None
            has_media = mode == "live_stop_with_media"
            assert await orchestrator.stop_recording(1) is has_media
            release_start.set()
            await start
            row, jobs, leases = catalog()
            assert launches[0].returncode is not None
            assert leases == ["RELEASED"]
            if has_media:
                assert row.status == "stopped"
                assert sorted(job.task_type for job in jobs) == RECORDING_JOBS
                assert decoded_frames(Path(row.path)) == 50 and notifications == [1]
            else:
                assert (
                    row.status == "failed"
                    and row.failure_reason == SEGMENT_PUBLICATION_FAILED
                )
                assert not jobs and not notifications
            assert not orchestrator.state_manager.active_recordings
            return
        if mode.startswith("shutdown"):
            if shutdown_before_move:
                assert await start == 1
                await asyncio.wait_for(finalizing.wait(), timeout=10)
            else:
                await asyncio.wait_for(started.wait(), timeout=10)
            await lifecycle.graceful_shutdown()
            assert catalog()[2] == ([] if mode.endswith("_unleased") else ["RELEASED"])
            assert not manager.active_processes and not manager.long_stream_processes
            assert not manager._segment_completion_tasks
            assert not manager._supervised_process_names
            assert not orchestrator.state_manager.recording_tasks
            assert not catalog()[1]
            assert not notifications
            assert not orchestrator.state_manager.active_recordings
            assert (
                "recording_1" not in queue.queue_manager.progress_tracker.external_tasks
            )
            assert (
                segment is not None and segment.read_bytes() == source_ts.read_bytes()
            )
            assert len(launches) == 1 and launches[0].returncode == 0
            interrupted = catalog()[0]
            assert interrupted.id == 1 and not Path(interrupted.path).exists()
            release_start.set()
            if not shutdown_before_move:
                assert await start is None
            assert not orchestrator.state_manager.active_recordings
            assert (
                "recording_1" not in queue.queue_manager.progress_tracker.external_tasks
            )

            async def no_live_streams(*args, **kwargs):
                return []

            previous = None
            for attempt in range(1, 3):
                # Restart with fresh runtime actors but the same persisted catalog.
                connections = ConnectionManager()
                restarted_queue = BackgroundQueueService.for_application(
                    connections, session_factory=sessions
                )
                restarted = RecordingOrchestrator(
                    settings=settings,
                    session_factory=sessions,
                    queue_service=restarted_queue,
                    connection_manager=connections,
                )
                restart_manager = RecordingManager(
                    RecordingService(orchestrator=restarted),
                    upstream_coordinator=restarted.process_manager.upstream_coordinator,
                )
                twitch = SimpleNamespace(get_streams=no_live_streams)
                recovery = UnifiedRecoveryService(
                    session_factory=sessions,
                    settings=settings,
                    recording_manager=restart_manager,
                    queue_service=restarted_queue,
                    twitch_api=twitch,
                )
                handler = PostProcessingTaskHandlers(
                    session_factory=sessions,
                    connection_manager=connections,
                    recovery_service_factory=lambda: recovery,
                )
                try:
                    await restart_manager.reconcile_leases()
                    await recover_active_recordings(
                        session_factory=sessions,
                        recording_manager=restart_manager,
                        twitch_api=twitch,
                    )
                    # Admit the real startup scan and run its worker handler,
                    # without allowing workers to consume the six follow-up jobs.
                    restarted_queue.is_running = True
                    await unified_recovery_scan(queue_service=restarted_queue)
                    with sessions() as session:
                        scheduled = session.scalars(
                            select(BackgroundTask)
                            .where(BackgroundTask.task_type == "unified_recovery")
                            .order_by(BackgroundTask.id)
                        ).all()
                    assert len(scheduled) == attempt
                    await handler.handle_unified_recovery(scheduled[-1].payload)
                    row, jobs, _ = catalog()
                    jobs = [job for job in jobs if job.task_type != "unified_recovery"]
                    assert row.id == interrupted.id and row.status == "completed", (
                        f"startup {attempt} did not recover recording {interrupted.id} "
                        f"(shutdown status: {interrupted.status})"
                    )
                    assert sorted(job.task_type for job in jobs) == RECORDING_JOBS
                    assert all(job.payload["recording_id"] == 1 for job in jobs)
                    final = Path(row.path)
                    if previous is None:
                        assert decoded_frames(final) == decoded_frames(source_ts) == 50
                    assert final.read_bytes() == source_ts.read_bytes()
                    assert segment.read_bytes() == source_ts.read_bytes()
                    assert not list(segment.parent.glob(".early-completion-*"))
                    snapshot = row.path, row.end_time, [job.id for job in jobs]
                    if previous is not None:
                        assert snapshot == previous
                    previous = snapshot
                finally:
                    await handler.cleanup()
                    await restarted.graceful_shutdown()
                    await restarted_queue.queue_manager.progress_tracker.cleanup_background_tasks()
            return
        if mode == "early_stop":
            await asyncio.wait_for(started.wait(), timeout=10)
            assert catalog()[0].status == "recording" and not notifications
            assert not await orchestrator.stop_recording(1)
            assert not await manager.terminate_process("stream_1", recording_id=1)
            assert segment is not None
            late_sibling = segment.with_name("unrelated_part002.ts")
            late_sibling.write_bytes(source_ts.read_bytes())
            foreign_list = segment.with_name("concat_list.txt")
            foreign_list.write_bytes(b"not this writer's concat list")
            release_start.set()
        rid = await start
        if mode.startswith("early") or mode == "late":
            assert rid == 1
            if mode == "early_stop":
                await asyncio.wait_for(finalizing.wait(), timeout=10)
                assert not await orchestrator.stop_recording(1, reason="automatic")
                release_finalization.set()
            if mode == "late":
                assert catalog()[0].status == "recording"
                assert launches[0].returncode is None
                launches[0].stdin.write(b"x")
                await launches[0].stdin.drain()
            monitor = orchestrator.state_manager.get_recording_task(rid)
            if monitor is not None:
                await asyncio.wait_for(asyncio.shield(monitor), timeout=15)
            row, jobs, leases = catalog()
            assert (
                row.id == rid and row.status == "completed" and row.end_time is not None
            )
            assert row.error_message is None
            final = Path(row.path)
            assert final.read_bytes() == source_ts.read_bytes()
            if mode == "early_stop":
                assert late_sibling.read_bytes() == source_ts.read_bytes()
                assert foreign_list.read_bytes() == b"not this writer's concat list"
            if old_target is not None:
                assert final != old_target
                assert old_target.read_bytes() == b"not the current capture"
            subprocess.run(
                [
                    "ffmpeg",
                    "-nostdin",
                    "-v",
                    "error",
                    "-xerror",
                    "-err_detect",
                    "explode",
                    "-i",
                    str(final),
                    "-map",
                    "0:v:0",
                    "-map",
                    "0:a:0",
                    "-f",
                    "null",
                    "-",
                ],
                check=True,
            )
            assert segment is not None and not segment.exists()
            assert notifications == [1]
            assert [
                event
                for event in websocket_events
                if event in {"recording_started", "recording_completed"}
            ] == ["recording_started", "recording_completed"]
            if mode.startswith("early"):
                assert status_writes == ["completed"]
            assert sorted(job.task_type for job in jobs) == RECORDING_JOBS
            assert all(job.payload["recording_id"] == rid for job in jobs)
            assert next(
                job.payload["ts_file_path"]
                for job in jobs
                if job.task_type == "mp4_remux"
            ) == str(final)
            assert (
                queue.queue_manager.progress_tracker.external_tasks[
                    "recording_1"
                ].status.value
                == "completed"
            )
            for _ in range(2):
                recovery = UnifiedRecoveryService(
                    session_factory=sessions,
                    settings=settings,
                    recording_manager=orchestrator,
                    queue_service=queue,
                )
                stats = await recovery.comprehensive_recovery_scan()
                assert stats.orphaned_segments == stats.recovered_recordings == 0
            recovered_row, recovered_jobs, leases = catalog()
            assert recovered_row.status == "completed" and recovered_row.path == str(
                final
            )
            assert recovered_row.end_time == row.end_time
            assert [job.id for job in recovered_jobs] == [job.id for job in jobs]
            assert not await orchestrator.stop_recording(rid)
        else:
            assert rid is None
            row, jobs, leases = catalog()
            assert row.id == 1 and row.status == "failed" and row.end_time is not None
            assert row.error_message == "Failed to start recording process"
            assert not Path(row.path).exists()
            assert not jobs and not notifications
            assert not queue.queue_manager.progress_tracker.external_tasks
            if mode in {"exit1", "stale"}:
                assert (
                    segment is not None
                    and segment.read_bytes() == source_ts.read_bytes()
                )
        assert len(launches) == 1 and launches[0].returncode == (
            1 if mode == "exit1" else 0
        )
        assert leases == ([] if mode == "early_unleased" else ["RELEASED"])
        assert not manager.active_processes and not manager.long_stream_processes
        assert not manager._segment_completion_tasks
        assert not orchestrator.state_manager.active_recordings
        assert not orchestrator.state_manager.recording_tasks
        assert not lifecycle._starting_recordings
        assert not manager._supervised_process_names
        assert not await orchestrator.database_service.has_capture_owner(1)
    finally:
        release_start.set()
        release_finalization.set()
        if not start.done():
            start.cancel()
            await asyncio.gather(start, return_exceptions=True)
        for child in launches:
            if child.returncode is None:
                child.kill()
                await child.wait()
            await manager._release_tracked_process(child, already_reaped=True)
        tasks = orchestrator.state_manager.get_active_tasks().values()
        orchestrator.state_manager.cancel_all_tasks()
        await asyncio.gather(*tasks, return_exceptions=True)
        await lifecycle._postprocessing_supervisor.shutdown()
        await manager._get_task_supervisor().shutdown()
        await queue.queue_manager.progress_tracker.cleanup_background_tasks()
        engine.dispose()
