"""A reaped capture is not a published recording; retries use only its segments."""

import asyncio
import errno
import json
import os
import shutil
import subprocess
import sys
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from importlib import import_module
from pathlib import Path
from threading import Event

import pytest
from sqlalchemy import select

from app.config.settings import Settings
from app.models import Recording, Stream
from app.models.background_task import BackgroundTask
from app.services.background_queue_service import BackgroundQueueService
from app.services.communication.websocket_manager import ConnectionManager

from app.services.recording.recording_manager import RecordingManager
from app.services.recording.recording_orchestrator import RecordingOrchestrator
from app.services.recording.startup_recovery import recover_startup_recordings
from app.services.recording.unified_recovery_service import UnifiedRecoveryService
from app.utils.media_process import media_process
from tests.test_recording_completion_notifications import (
    completion_state as completion_state,
)

process_manager = import_module("app.services.recording.process_manager")


def ff(*args, binary="ffmpeg"):
    return subprocess.check_output([binary, "-v", "error", *map(str, args)])


def render_clip(path, color):
    ff(
        "-f",
        "lavfi",
        "-i",
        f"color={color}:s=160x96:r=10",
        "-f",
        "lavfi",
        "-i",
        "sine=frequency=440",
        "-t",
        1,
        "-c:v",
        "mpeg2video",
        "-c:a",
        "aac",
        path,
    )


def video_frames(path):
    ff("-xerror", "-i", path, "-map", "0:v:0", "-map", "0:a:0", "-f", "null", "-")
    return [
        line.rsplit(",", 1)[-1].strip()
        for line in ff(
            "-xerror",
            "-i",
            path,
            "-map",
            "0:v:0",
            "-fps_mode",
            "passthrough",
            "-f",
            "framemd5",
            "-",
        )
        .decode()
        .splitlines()
        if not line.startswith("#")
    ]


def owned(state):
    class ObservedConnection(ConnectionManager):
        async def send_notification(self, message):
            state.events.append(message)
            await super().send_notification(message)

    websocket = ObservedConnection()
    queue = BackgroundQueueService.for_application(
        websocket, session_factory=state.sessions
    )
    settings = Settings(
        ENVIRONMENT="test", RECORDING_DIRECTORY=str(state.root), _env_file=None
    )
    orchestrator = RecordingOrchestrator(
        settings=settings,
        session_factory=state.sessions,
        connection_manager=websocket,
        queue_service=queue,
    )
    facade = RecordingManager(
        orchestrator,
        upstream_coordinator=orchestrator.process_manager.upstream_coordinator,
    )
    return orchestrator, facade, queue, settings


class NoProvider:
    async def get_streams(self, **kwargs):
        pytest.fail("recovery of an exited capture must not consult the provider")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("entry", "failure", "scenario"),
    [
        (entry, failure, "ordinary")
        for failure in ("concat", "move")
        for entry in ("monitor", "terminate", "manual", "race")
    ]
    + [
        pytest.param("monitor", "move", "concurrent_scan", id="scan-after-child-exit"),
        pytest.param(
            "monitor", "move", "catalog_write", id="retry-catalog-write-error"
        ),
        pytest.param(
            "monitor", "move", "long_capture", id="recently-ended-long-capture"
        ),
    ],
)
async def test_failed_publication_recovers_only_its_own_segments(
    completion_state, monkeypatch, entry, failure, scenario
):
    state = completion_state
    state.events = []
    # A resumed capture can own a directory not derivable from Recording.path.
    name = (
        "resumed_segments"
        if entry == "manual" or scenario == "concurrent_scan"
        else "capture_segments"
    )
    folder = state.root / "synthetic963" / "Season 01" / name
    folder.mkdir(parents=True)
    old = folder.parent / "capture.ts"
    target = folder.parent / "capture_copy1.ts"
    prior, current = (folder / f"capture_part{index:03d}.ts" for index in range(2))
    for path, color in [(prior, "red"), (current, "blue"), (old, "green")]:
        render_clip(path, color)
    before = {source: source.read_bytes() for source in (old, prior, current)}
    frames = video_frames(prior) + video_frames(current)
    assert len(frames) == 20 and frames[:10] != frames[10:]
    now = datetime.now(timezone.utc)
    with state.sessions.begin() as db:
        db.get(Stream, state.stream_id).recording_path = str(old)
        started = now - timedelta(hours=73) if scenario == "long_capture" else now
        recording = Recording(
            stream_id=state.stream_id,
            path=str(old),
            start_time=started,
            status="recording",
        )
        db.add(recording)
        db.flush()
        rid = recording.id

    orch, facade, active_queue, active_settings = owned(state)
    processes = orch.process_manager
    key = f"stream_{state.stream_id}"
    orch.state_manager.add_active_recording(
        rid,
        {
            "stream_id": state.stream_id,
            "streamer_id": state.stream_id,
            "file_path": str(old),
        },
    )
    entered, finish = asyncio.Event(), asyncio.Event()
    fault = True
    attempts = []

    @asynccontextmanager
    async def concat(*command, **kwargs):
        assert command[0] == "ffmpeg" and "concat" in command
        attempts.append(command)
        if entry == "race" and len(attempts) == 1:
            entered.set()
            await finish.wait()
        if fault and failure == "concat":
            output = Path(command[-1])
            assert output.parent == folder
            # A bounded, failed child can leave a non-empty but invalid output.
            command = (
                sys.executable,
                "-I",
                "-S",
                "-c",
                "import pathlib,sys; "
                "pathlib.Path(sys.argv[1]).write_bytes(b'partial TS'); "
                "sys.stderr.write('No space left on device'); sys.exit(1)",
                str(output),
            )
        async with media_process(*command, **kwargs) as result:
            yield result

    def fail_publication(original):
        def publish(src, dst, *args, **kwargs):
            if (
                fault
                and failure == "move"
                and Path(src).parent == folder
                and Path(dst) == target
            ):
                raise OSError(errno.ENOSPC, "synthetic publication failure", str(dst))
            return original(src, dst, *args, **kwargs)

        return publish

    monkeypatch.setattr(process_manager, "media_process", concat)
    monkeypatch.setattr(shutil, "move", fail_publication(shutil.move))
    monkeypatch.setattr(os, "link", fail_publication(os.link))
    child = await asyncio.create_subprocess_exec(
        sys.executable,
        "-I",
        "-S",
        "-c",
        "pass" if entry in {"monitor", "race"} else "import time; time.sleep(20)",
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    processes.active_processes[key] = child
    processes.long_stream_processes[key] = {
        "segment_dir": str(folder),
        "base_output_path": str(old),
        "stream_id": state.stream_id,
        "recording_id": rid,
        "monitor_task": None,
        "total_segments": [{"path": str(current)}],
    }
    try:
        if entry == "manual":
            outcome = await facade.stop_recording(rid, "manual")
        elif entry == "terminate":
            outcome = await processes.terminate_process(key, recording_id=rid)
        elif entry == "race":
            async with asyncio.TaskGroup() as group:
                monitored = group.create_task(processes.monitor_process(child))
                await entered.wait()
                stopped = group.create_task(facade.stop_recording(rid, "manual"))
                await asyncio.sleep(0)
                finish.set()
            assert stopped.result() is False
            outcome = monitored.result()
        elif scenario == "concurrent_scan":
            collect = processes._collect_streamlink_output

            async def hold_after_drain(process):
                result = await collect(process)
                entered.set()
                await finish.wait()
                return result

            monkeypatch.setattr(
                processes, "_collect_streamlink_output", hold_after_drain
            )
            async with asyncio.TaskGroup() as group:
                monitored = group.create_task(processes.monitor_process(child))
                await entered.wait()
                assert child.returncode == 0
                try:
                    active_scan = UnifiedRecoveryService(
                        session_factory=state.sessions,
                        settings=active_settings,
                        recording_manager=facade,
                        queue_service=active_queue,
                        twitch_api=NoProvider(),
                    )
                    stats = await active_scan.comprehensive_recovery_scan()
                    with state.sessions() as db:
                        observed = (
                            db.get(Recording, rid).status,
                            len(db.scalars(select(BackgroundTask)).all()),
                            stats.updated_database_entries,
                            stats.orphaned_segments,
                        )
                finally:
                    finish.set()
            assert observed == ("recording", 0, 0, 0)
            outcome = monitored.result()
        else:
            outcome = await processes.monitor_process(child)
        if entry in {"monitor", "race"}:
            # This is the independent lifecycle completion safety net.
            await orch.lifecycle_manager._handle_recording_completion(rid)
    finally:
        if child.returncode is None:
            child.kill()
        await child.wait()

    if entry in {"monitor", "race"}:
        assert outcome != 0
    else:
        assert outcome is False
    assert (
        len(attempts) == 1
        and key not in processes.active_processes
        and key not in processes.long_stream_processes
    )
    assert not await facade.stop_recording(rid, "manual")

    def unpublished():
        assert not target.exists() and not state.delivered
        assert not any(event["type"] == "recording_completed" for event in state.events)
        assert {file: file.read_bytes() for file in before} == before
        with state.sessions() as db:
            recording = db.get(Recording, rid)
            assert recording.status == "failed" and not Path(recording.path).is_file()
            assert not db.scalars(select(BackgroundTask)).all()

    unpublished()
    cold_orch, cold, queue, settings = owned(state)
    recovery = UnifiedRecoveryService(
        session_factory=state.sessions,
        settings=settings,
        recording_manager=cold,
        queue_service=queue,
        twitch_api=NoProvider(),
    )
    await recover_startup_recordings(state.sessions, cold, NoProvider())
    assert not await recovery._scan_orphaned_segments(72)
    assert await recovery.retry_failed_recordings() == 0
    unpublished()
    fault = False
    if scenario == "catalog_write":
        update = cold_orch.database_service.update_recording_status
        catalog_faults = []

        async def fail_completion_write(recording_id, status, path=None, **kwargs):
            if status == "completed" and not catalog_faults:
                assert (
                    path is not None
                    and Path(path) == target
                    and video_frames(target) == frames
                )
                catalog_faults.append(recording_id)
                raise OSError(errno.EIO, "synthetic catalog write failure")
            return await update(recording_id, status, path, **kwargs)

        monkeypatch.setattr(
            cold_orch.database_service, "update_recording_status", fail_completion_write
        )
        assert await recovery.retry_failed_recordings() == 0
        assert catalog_faults == [rid]
        unpublished()
        _, restarted, queue, settings = owned(state)
        recovery = UnifiedRecoveryService(
            session_factory=state.sessions,
            settings=settings,
            recording_manager=restarted,
            queue_service=queue,
            twitch_api=NoProvider(),
        )
    assert sorted(
        await asyncio.gather(
            recovery.retry_failed_recordings(), recovery.retry_failed_recordings()
        )
    ) == [0, 1]
    assert await recovery.retry_failed_recordings() == 0
    assert not folder.exists()
    assert sorted(folder.parent.glob("*.ts")) == [old, target]
    assert old.read_bytes() == before[old]
    assert video_frames(target) == frames
    probe = json.loads(
        ff(
            "-show_entries",
            "stream=codec_type",
            "-of",
            "json",
            target,
            binary="ffprobe",
        )
    )
    assert {stream["codec_type"] for stream in probe["streams"]} == {"audio", "video"}
    assert len(state.delivered) == 1
    with state.sessions() as db:
        recording = db.get(Recording, rid)
        assert recording.status == "completed" and Path(recording.path) == target
        tasks = db.scalars(select(BackgroundTask)).all()
        assert sorted(task.task_type for task in tasks) == [
            "chapters_generation",
            "cleanup",
            "metadata_generation",
            "mp4_remux",
            "mp4_validation",
            "thumbnail_generation",
        ]
        assert {task.payload["ts_file_path"] for task in tasks} == {str(target)}


@pytest.mark.asyncio
async def test_cancellation_of_stop_after_atomic_publication_does_not_readmit(
    completion_state, monkeypatch
):
    state = completion_state
    state.events = []
    folder = state.root / "capture_segments"
    folder.mkdir()
    part = folder / "capture_part001.ts"
    render_clip(part, "red")
    target = state.root / "capture.ts"
    with state.sessions.begin() as db:
        recording = Recording(
            stream_id=state.stream_id,
            path=str(target),
            start_time=datetime.now(timezone.utc),
            status="recording",
        )
        db.add(recording)
        db.flush()
        rid = recording.id

    orch, facade, queue, settings = owned(state)
    processes = orch.process_manager
    key = f"stream_{state.stream_id}"
    child = await asyncio.create_subprocess_exec(
        sys.executable, "-I", "-S", "-c", "pass"
    )
    await child.wait()
    processes.active_processes[key] = child
    processes.long_stream_processes[key] = {
        "segment_dir": str(folder),
        "base_output_path": str(target),
        "stream_id": state.stream_id,
        "recording_id": rid,
        "monitor_task": None,
        "total_segments": [{"path": str(part)}],
    }
    entered, release = asyncio.Event(), Event()
    loop = asyncio.get_running_loop()
    link = os.link

    def held_link(src, dst, *args, **kwargs):
        link(src, dst, *args, **kwargs)
        if Path(dst) == target:
            loop.call_soon_threadsafe(entered.set)
            assert release.wait(5)

    monkeypatch.setattr(os, "link", held_link)
    stop = asyncio.create_task(processes.terminate_process(key, recording_id=rid))
    publication = asyncio.create_task(entered.wait())
    try:
        done, _ = await asyncio.wait(
            {stop, publication}, return_when=asyncio.FIRST_COMPLETED
        )
        assert publication in done, "Stop returned before attempting publication"
        stop.cancel()
        await asyncio.sleep(0)
    finally:
        release.set()
        publication.cancel()
        await asyncio.gather(publication, return_exceptions=True)
    with pytest.raises(asyncio.CancelledError):
        await stop
    assert video_frames(target) and not folder.exists()
    assert len(state.delivered) == 1
    with state.sessions() as db:
        assert db.get(Recording, rid).status == "completed"
        assert db.get(Recording, rid).path == str(target)
        assert len(db.scalars(select(BackgroundTask)).all()) == 6
    recovery = UnifiedRecoveryService(
        session_factory=state.sessions,
        settings=settings,
        recording_manager=facade,
        queue_service=queue,
        twitch_api=NoProvider(),
    )
    assert await recovery.retry_failed_recordings() == 0
