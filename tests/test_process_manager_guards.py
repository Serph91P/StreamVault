"""ProcessManager defensive guards degrade without a child, lease, or loop I/O.

Value: protects=absent process/segment/token inputs return False/None rather than a
manufactured success or a silent exception;
fails_when=an empty registry is reported as running, a missing segment is reported as
captured, or a token-service fault leaks;
why_new=native child/queue/liveness tables cover real processes, not these no-op guards;
seam=none; no_claim=provider capture, media admission or process termination.
"""

import asyncio

import pytest

from app.services.recording.process_manager import ProcessManager


def bare_manager(**attrs):
    manager = object.__new__(ProcessManager)
    manager.lock = asyncio.Lock()
    manager.active_processes = {}
    manager.long_stream_processes = {}
    manager._is_shutting_down = False
    manager.post_processing_callback = None
    for key, value in attrs.items():
        setattr(manager, key, value)
    return manager


@pytest.mark.asyncio
async def test_process_manager_missing_identity_guards_return_false(
    tmp_path, monkeypatch
):
    manager = bare_manager()
    assert (
        ProcessManager._segment_has_recording_data(str(tmp_path / "absent.ts")) is False
    )
    empty = tmp_path / "empty.ts"
    empty.write_bytes(b"")
    assert ProcessManager._segment_has_recording_data(str(empty)) is False
    populated = tmp_path / "populated.ts"
    populated.write_bytes(b"segment bytes")
    assert ProcessManager._segment_has_recording_data(str(populated)) is True

    def raising_stat(self, *args, **kwargs):
        raise OSError("synthetic segment stat denial")

    monkeypatch.setattr("pathlib.Path.stat", raising_stat)
    assert ProcessManager._segment_has_recording_data(str(populated)) is True

    assert manager.get_active_process_count() == 0
    assert manager.is_shutting_down() is False
    assert await manager.is_capture_running(7) is False


@pytest.mark.asyncio
async def test_process_manager_token_resolution_and_callback_guards():
    manager = bare_manager()

    class ExplodingTokenService:
        async def resolve_recording_token(self):
            raise RuntimeError("synthetic token-service fault")

    manager.twitch_token_service = ExplodingTokenService()
    assert await manager._resolve_recording_token() is None

    def callback(recording_id, path):
        raise AssertionError("callback must not be invoked by assignment")

    manager.set_post_processing_callback(callback)
    assert manager.post_processing_callback is callback


@pytest.mark.asyncio
async def test_process_manager_graceful_termination_and_force_kill():
    """SIGTERM-ignoring and already-exited children are terminated without leaks."""
    import sys

    manager = bare_manager()
    graceful = await asyncio.create_subprocess_exec(
        sys.executable,
        "-c",
        "import time;time.sleep(30)",
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    stubborn = await asyncio.create_subprocess_exec(
        sys.executable,
        "-c",
        "import signal,time;signal.signal(signal.SIGTERM,signal.SIG_IGN);print('ready',flush=True);time.sleep(30)",
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        await manager._terminate_process_gracefully(1, graceful, 5)
        assert graceful.returncode is not None

        assert await asyncio.wait_for(stubborn.stdout.readline(), 3) == b"ready\n"
        await manager._terminate_process_gracefully(2, stubborn, 0.2)
        assert stubborn.returncode == -9

        # A second call on an already-terminated child is a no-op, not a failure.
        await manager._terminate_process_gracefully(1, graceful, 5)
    finally:
        for child in (graceful, stubborn):
            if child.returncode is None:
                child.kill()
            await child.wait()


@pytest.mark.asyncio
async def test_segment_rotation_decision_covers_duration_size_and_fault(tmp_path):
    """Rotation decisions key off duration, file size, and a faulted stat, off-loop."""
    from datetime import datetime, timedelta

    manager = bare_manager()
    manager.segment_duration_hours = 1
    manager.max_file_size_gb = 1

    old = {
        "segment_start_time": datetime.now() - timedelta(hours=2),
        "current_segment_path": str(tmp_path / "old.ts"),
    }
    assert await manager._should_rotate_segment(old) is True

    big = tmp_path / "big.ts"
    big.write_bytes(b"x" * (1024 * 1024))  # 1 MB, still under the 1 GB limit
    recent = {
        "segment_start_time": datetime.now(),
        "current_segment_path": str(big),
    }
    assert await manager._should_rotate_segment(recent) is False

    setattr(manager, "max_file_size_gb", 0.0005)  # below 1 MB, triggers size rotation
    assert await manager._should_rotate_segment(recent) is True

    faulted = {"current_segment_path": str(tmp_path / "missing.ts")}
    assert await manager._should_rotate_segment(faulted) is False


@pytest.mark.asyncio
async def test_segmented_post_processing_and_move_guards(tmp_path):
    """Callback admission and missing-concatenated-file degrade without a fake receipt."""
    manager = bare_manager()
    admitted = []

    async def callback(recording_id, output_path):
        admitted.append((recording_id, output_path))

    manager.post_processing_callback = callback
    await manager._trigger_post_processing_for_segmented_recording(
        {
            "stream_id": 5,
            "recording_id": 9,
            "base_output_path": str(tmp_path / "unpublished.ts"),
            "final_output_path": str(tmp_path / "final.ts"),
        }
    )
    assert admitted == [(9, str(tmp_path / "final.ts"))]

    missing = {
        "segment_dir": str(tmp_path / "segments"),
        "base_output_path": str(tmp_path / "segments" / "final.ts"),
    }
    (tmp_path / "segments").mkdir()
    await manager._move_concatenated_file_to_parent(missing)
    assert "final_output_path" not in missing
