"""Post-processing sidecars follow the published capture, not its old name."""

import asyncio
import errno
import json
import os
import subprocess
import sys
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import uuid4
from xml.etree import ElementTree

import pytest
import pytest_asyncio
from sqlalchemy import event, select
from sqlalchemy.orm import Session

from app.config.settings import Settings
from app.database import Base, DatabaseLifecycle
from app.models import (
    Recording,
    RecordingProcessingState,
    RecordingSettings,
    Stream,
    Streamer,
    StreamMetadata,
)
from app.services.communication.websocket_manager import ConnectionManager
from app.services.processing.post_processing_task_handlers import (
    PostProcessingTaskHandlers,
)
from app.services.processing.recording_task_factory import RecordingTaskFactory
from app.services.recording.process_manager import ProcessManager
from app.utils import ffmpeg_utils, remux_staging
from app.utils.queue_ownership import QueueOwnerFile, queue_owner_file
from tests.image_fixtures import solid_jpeg
from tests.test_segment_publication_recovery import render_clip, video_frames

SUFFIXES = (".nfo", ".info.json", ".vtt", ".srt", "-ffmpeg-chapters.txt", ".xml")
TITLE = "New synthetic episode"


def sidecar(media: Path, suffix: str) -> Path:
    return media.with_name(media.stem + suffix)


@pytest_asyncio.fixture
async def catalog(tmp_path):
    root = tmp_path / "recordings"
    (root / ".media").mkdir(parents=True)
    (root / "alice").mkdir()
    db = DatabaseLifecycle(f"sqlite:///{tmp_path / 'recording.db'}")
    manager = ConnectionManager()
    handler = PostProcessingTaskHandlers(
        session_factory=db.sync_session_factory,
        connection_manager=manager,
        recordings_root_provider=lambda: root,
    )
    try:
        with db.sync_engine.begin() as connection:
            connection.exec_driver_sql("BEGIN")
            Base.metadata.create_all(connection)
        yield root, db, handler
    finally:
        await handler.cleanup()
        await manager.close_all()
        await db.adispose()


def save_recording(db, stream_path, recording_path):
    started = datetime(2026, 11, 1, tzinfo=timezone.utc)
    with db.sync_session_factory() as session:
        session.add(Streamer(id=1, username="alice", twitch_id="alice"))
        session.flush()
        session.add(
            Stream(
                id=1,
                streamer_id=1,
                recording_path=str(stream_path),
                title=TITLE,
                started_at=started,
                ended_at=started + timedelta(seconds=8),
            )
        )
        session.flush()
        session.add(
            Recording(
                id=2,
                stream_id=1,
                path=str(recording_path),
                status="completed",
                start_time=started,
            )
        )
        session.commit()
    return started.isoformat()


def assert_sidecars(published, nfo_title=TITLE):
    assert ElementTree.parse(sidecar(published, ".nfo")).findtext("title") == nfo_title
    assert json.loads(sidecar(published, ".info.json").read_text())["title"] == TITLE
    return {suffix: sidecar(published, suffix).read_bytes() for suffix in SUFFIXES}


@pytest.mark.parametrize("suffix", (*SUFFIXES, "-thumb.jpg", ".tbn", ".mp4"))
def test_segment_publication_skips_each_occupied_companion(tmp_path, suffix):
    stage = tmp_path / "staged.ts"
    stage.write_bytes(b"new TS")
    destination = tmp_path / "capture.ts"
    occupied = sidecar(destination, suffix)
    # A dangling link occupies the name even when its target doesn't exist.
    if suffix == ".mp4":
        occupied.symlink_to(tmp_path / "missing.mp4")
    else:
        occupied.write_bytes(b"previous capture")
    published = ProcessManager._publish_without_overwrite(stage, destination)
    assert published.name == "capture_copy1.ts"
    assert published.read_bytes() == b"new TS"
    assert not destination.exists()
    if suffix == ".mp4":
        assert occupied.readlink() == tmp_path / "missing.mp4"
    else:
        assert occupied.read_bytes() == b"previous capture"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case", ["collision", "collision-without-sidecars", "occupied-copy", "normal"]
)
async def test_ts_chain_writes_only_beside_published_media(catalog, tmp_path, case):
    root, db, handler = catalog
    old = root / "alice/capture.ts"
    stage = old.with_name("staged.ts")
    stage.write_bytes(b"new TS")
    sentinels = {}
    if case != "normal":
        old.write_bytes(b"old TS")
        sentinels[old] = b"old TS"
        if case in ("collision", "occupied-copy"):
            foreign = old if case == "collision" else old.with_stem("capture_copy1")
            for suffix in (*SUFFIXES, "-thumb.jpg", ".tbn"):
                path = sidecar(foreign, suffix)
                sentinels[path] = f"old {suffix}\n".encode()
                path.write_bytes(sentinels[path])
    published = ProcessManager._publish_without_overwrite(stage, old)
    started_at = save_recording(db, old, published)
    settings = Settings(RECORDING_DIRECTORY=str(root), _env_file=None)
    tasks = RecordingTaskFactory.create_post_processing_chain(
        1,
        2,
        str(published),
        str(published.parent),
        "alice",
        started_at,
        settings=settings,
        session_factory=db.sync_session_factory,
    )
    metadata, chapters = (task.payload for task in tasks[:2])
    # The owned path, not these advisory metadata fields, controls every output.
    output = tmp_path / "unowned"
    metadata.update(output_dir=str(output), base_filename="../unowned")
    chapters["mp4_path"] = str(output / "fake.mp4")
    await handler.handle_metadata_generation(metadata)
    for path, content in sentinels.items():
        assert path.read_bytes() == content
    first = assert_sidecars(published)
    await handler.handle_chapters_generation(chapters)
    expected_stem = {"normal": "capture", "occupied-copy": "capture_copy2"}.get(
        case, "capture_copy1"
    )
    assert published.name == f"{expected_stem}.ts"
    assert published.read_bytes() == b"new TS"
    # A replay can run after successful TS cleanup; the published stem remains owned.
    published.with_suffix(".mp4").write_bytes(b"own remux")
    published.unlink()
    await handler.handle_metadata_generation(metadata)
    await handler.handle_chapters_generation(chapters)
    assert assert_sidecars(published) == first
    assert not output.exists()
    for path, content in sentinels.items():
        assert path.read_bytes() == content
    if case == "collision-without-sidecars":
        assert not any(sidecar(old, suffix).exists() for suffix in SUFFIXES)
    with db.sync_session_factory() as session:
        state = session.query(RecordingProcessingState).one()
        assert state.metadata_status == state.chapters_status == "completed"
        assert session.get(Stream, 1).recording_path == str(old)
        meta = session.query(StreamMetadata).one()
        assert meta.nfo_path == str(sidecar(published, ".nfo"))
        assert meta.chapters_vtt_path == str(sidecar(published, ".vtt"))


@pytest.mark.asyncio
async def test_plex_metadata_leaves_the_canonical_mp4_to_remux(catalog):
    root, db, handler = catalog
    ts = root / "alice" / f"alice - S202611E01 - {TITLE}.ts"
    render_clip(ts, "blue")
    expected_frames = video_frames(ts)
    started_at = save_recording(db, ts, ts)
    with db.sync_session_factory() as session:
        session.add(RecordingSettings(id=1, filename_preset="plex"))
        session.commit()
    metadata, chapters, remux, *_ = RecordingTaskFactory.create_post_processing_chain(
        1,
        2,
        str(ts),
        str(ts.parent),
        "alice",
        started_at,
        settings=Settings(RECORDING_DIRECTORY=str(root), _env_file=None),
        session_factory=db.sync_session_factory,
    )
    await handler.handle_metadata_generation(metadata.payload)
    await handler.handle_chapters_generation(chapters.payload)
    mp4 = ts.with_suffix(".mp4")
    assert not mp4.exists() and not mp4.is_symlink()
    assert_sidecars(ts, nfo_title=f"alice - S202611E01 - {TITLE}")
    await handler.handle_mp4_remux(remux.payload)
    assert mp4.is_file() and not mp4.is_symlink()
    assert video_frames(mp4) == expected_frames
    with db.sync_session_factory() as session:
        state = session.query(RecordingProcessingState).one()
        assert (
            state.metadata_status
            == state.chapters_status
            == state.mp4_remux_status
            == "completed"
        )
        assert session.get(Stream, 1).recording_path == str(mp4)


@pytest.mark.asyncio
async def test_plex_and_kodi_sidecars_do_not_reopen_the_stale_stream_path(catalog):
    root, db, handler = catalog
    old_dir = root / "alice/Season 2026-10"
    directory = root / "alice/Season 2026-11"
    old_dir.mkdir()
    directory.mkdir()
    old = old_dir / "capture.mp4"
    published = directory / "capture_copy1.ts"
    mp4 = published.with_suffix(".mp4")
    old.write_bytes(b"old remux")
    old.with_suffix(".nfo").write_bytes(b"old nfo")
    before = {path.name: path.read_bytes() for path in old_dir.iterdir()}
    published.write_bytes(b"new TS")
    mp4.write_bytes(b"new remux")
    thumb = solid_jpeg(512, 512, "blue")
    sidecar(published, "-thumb.jpg").write_bytes(thumb)
    save_recording(db, old, published)
    with db.sync_session_factory() as session:
        session.add(RecordingSettings(id=1, filename_preset="plex"))
        session.commit()
    await handler.handle_metadata_generation(
        dict(
            stream_id=1,
            recording_id=2,
            ts_file_path=str(published),
            output_dir=str(directory),
            base_filename=published.stem,
        )
    )
    alias = directory / f"alice - S202611E01 - {TITLE}.mp4"
    assert alias.resolve() == mp4
    assert alias.with_suffix(".nfo").resolve() == sidecar(published, ".nfo")
    assert sidecar(published, ".tbn").read_bytes() == thumb
    assert {path.name: path.read_bytes() for path in old_dir.iterdir()} == before


@pytest.mark.asyncio
async def test_metadata_only_still_corrects_a_stale_metadata_destination(catalog):
    root, db, handler = catalog
    actual = root / "alice/actual.mp4"
    actual.write_bytes(b"owned MP4")
    obsolete = root / "alice/obsolete.mp4"
    started_at = save_recording(db, actual, root / "alice/removed.ts")
    metadata, chapters, _ = RecordingTaskFactory.create_metadata_only_chain(
        1,
        2,
        str(actual),
        str(actual.parent),
        "alice",
        started_at,
    )
    metadata.payload["base_filename"] = obsolete.stem
    await handler.handle_metadata_generation(metadata.payload)
    await handler.handle_chapters_generation(chapters.payload)
    assert_sidecars(actual)
    assert not any(sidecar(obsolete, suffix).exists() for suffix in SUFFIXES)


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["directory", "filename"])
async def test_metadata_only_refuses_unconfined_fallback(catalog, tmp_path, case):
    root, db, handler = catalog
    absent = root / "alice/absent.mp4"
    save_recording(db, absent, absent.with_suffix(".ts"))
    outside = tmp_path / "unowned"
    output = outside if case == "directory" else absent.parent
    base = "capture" if case == "directory" else "../../unowned"
    await handler.handle_metadata_generation(
        dict(stream_id=1, recording_id=2, output_dir=str(output), base_filename=base)
    )
    assert not outside.exists()
    assert not (tmp_path / "unowned.info.json").exists()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case", ["wrong-recording", "wrong-ts", "outside-root", "symlink", "sidecar-link"]
)
async def test_ts_sidecar_jobs_refuse_unowned_recording_paths(catalog, tmp_path, case):
    root, db, handler = catalog
    old = root / "alice/capture.ts"
    old.write_bytes(b"old TS")
    outside = tmp_path / "alice"
    outside.mkdir()
    published = root / "alice/capture_copy1.ts"
    if case in ("outside-root", "symlink"):
        foreign = outside / published.name
        foreign.write_bytes(b"foreign TS")
        if case == "outside-root":
            published = foreign
        else:
            published.symlink_to(foreign)
    else:
        published.write_bytes(b"new TS")
    foreign_sidecar = outside / "peer.nfo"
    if case == "sidecar-link":
        foreign_sidecar.write_bytes(b"foreign sidecar")
        sidecar(published, ".nfo").symlink_to(foreign_sidecar)
    save_recording(db, old, published)
    path = old if case == "wrong-ts" else published
    payload = dict(
        stream_id=1,
        recording_id=999 if case == "wrong-recording" else 2,
        output_dir=str(path.parent),
        base_filename=path.stem,
        ts_file_path=str(path),
        mp4_path=str(path.with_suffix(".mp4")),
    )
    await handler.handle_metadata_generation(payload)
    with pytest.raises(ValueError):
        await handler.handle_chapters_generation(payload)
    assert not any(
        sidecar(media, suffix).exists() and not sidecar(media, suffix).is_symlink()
        for media in (old, published, path)
        for suffix in SUFFIXES
    )
    if case == "sidecar-link":
        assert foreign_sidecar.read_bytes() == b"foreign sidecar"


def plex_restart_jobs(catalog, *, stream_path=None):
    root, db, _ = catalog
    ts = root / "alice" / f"alice - S202611E01 - {TITLE}.ts"
    render_clip(ts, "blue")
    started_at = save_recording(db, stream_path or ts, ts)
    with db.sync_session_factory() as session:
        session.add(RecordingSettings(id=1, filename_preset="plex"))
        session.add(StreamMetadata(stream_id=1))
        session.commit()
    _, chapters, remux, *_ = RecordingTaskFactory.create_post_processing_chain(
        1,
        2,
        str(ts),
        str(ts.parent),
        "alice",
        started_at,
        settings=Settings(RECORDING_DIRECTORY=str(root), _env_file=None),
        session_factory=db.sync_session_factory,
    )
    return ts, ts.with_suffix(".mp4"), chapters.payload, remux.payload


@pytest.mark.asyncio
@pytest.mark.parametrize("relative", [False, True])
async def test_legacy_plex_link_survives_remux_failure_and_retry(catalog, relative):
    _, db, handler = catalog
    ts, mp4, chapters, remux = plex_restart_jobs(catalog)
    target = Path(ts.name) if relative else ts
    mp4.symlink_to(target)
    source = ts.read_bytes()
    frames = video_frames(ts)

    await handler.handle_chapters_generation(chapters)
    assert mp4.readlink() == target
    assert sidecar(ts, ".vtt").is_file()
    ts.write_bytes(b"not a transport stream")
    with pytest.raises(Exception, match="MP4 remux failed"):
        await handler.handle_mp4_remux(remux)
    assert mp4.readlink() == target
    assert ts.read_bytes() == b"not a transport stream"
    with db.sync_session_factory() as session:
        assert session.get(Stream, 1).recording_path == str(ts)
        assert (
            session.query(RecordingProcessingState).one().mp4_remux_status == "failed"
        )

    ts.write_bytes(source)
    await handler.handle_mp4_remux(remux)
    assert mp4.is_file() and not mp4.is_symlink()
    assert video_frames(mp4) == frames
    assert ts.read_bytes() == source
    published = mp4.stat().st_ino, mp4.read_bytes()
    await handler.handle_mp4_remux(remux)
    assert (mp4.stat().st_ino, mp4.read_bytes()) == published
    assert ts.read_bytes() == source
    with db.sync_session_factory() as session:
        assert session.get(Stream, 1).recording_path == str(mp4)
        assert (
            session.query(RecordingProcessingState).one().mp4_remux_status
            == "completed"
        )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case",
    [
        "foreign",
        "external",
        "indirect",
        "dead",
        "missing-ts",
        "regular",
        "wrong-recording",
        "wrong-stream-path",
        "wrong-output",
        "linked-sidecar",
        "unowned-chapters",
    ],
)
async def test_plex_restart_preserves_unowned_files(catalog, tmp_path, case):
    root, _, handler = catalog
    stream_path = (
        root / "alice/other-episode.ts" if case == "wrong-stream-path" else None
    )
    ts, mp4, chapters, remux = plex_restart_jobs(catalog, stream_path=stream_path)
    original = ts.read_bytes()
    foreign = (tmp_path if case == "external" else ts.parent) / "unowned.ts"
    foreign.write_bytes(b"foreign file")
    alias = ts.parent / "alias.ts"
    alias.symlink_to(ts)
    target = {
        "foreign": foreign,
        "external": foreign,
        "indirect": alias,
        "dead": foreign.with_stem("missing"),
    }.get(case, ts)
    if case == "regular":
        mp4.write_bytes(b"foreign regular MP4")
    else:
        mp4.symlink_to(target)
    vtt = sidecar(ts, ".vtt")
    if case == "linked-sidecar":
        vtt.symlink_to(foreign)
    if case == "unowned-chapters":
        vtt.write_bytes(b"foreign regular chapters")
    if case == "wrong-recording":
        chapters["recording_id"] = remux["recording_id"] = 999
    if case == "wrong-output":
        remux["mp4_output_path"] = chapters["mp4_path"] = str(foreign)
    if case == "missing-ts":
        ts.unlink()

    with pytest.raises((ValueError, FileExistsError)):
        await handler.handle_chapters_generation(chapters)
    with pytest.raises((ValueError, FileExistsError)):
        await handler.handle_mp4_remux(remux)

    if case == "missing-ts":
        assert not ts.exists()
    else:
        assert ts.read_bytes() == original
    assert foreign.read_bytes() == b"foreign file"
    assert alias.readlink() == ts
    if case == "regular":
        assert mp4.read_bytes() == b"foreign regular MP4"
    else:
        assert mp4.readlink() == target
    if case == "linked-sidecar":
        assert vtt.readlink() == foreign
    elif case == "unowned-chapters":
        assert vtt.read_bytes() == b"foreign regular chapters"
    else:
        assert not vtt.exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("legacy_link", [False, True])
async def test_remux_does_not_replace_a_destination_changed_during_ffmpeg(
    catalog, monkeypatch, legacy_link
):
    _, db, handler = catalog
    ts, mp4, _, remux = plex_restart_jobs(catalog)
    if legacy_link:
        mp4.symlink_to(ts)
    original_process = ffmpeg_utils.media_process
    source = ts.read_bytes()

    @asynccontextmanager
    async def concurrent_publish(*args, **kwargs):
        async with original_process(*args, **kwargs) as result:
            yield result
        if legacy_link:
            assert mp4.readlink() == ts
            mp4.unlink()
        else:
            assert not mp4.exists()
        mp4.write_bytes(b"other concurrent publisher")

    monkeypatch.setattr(ffmpeg_utils, "media_process", concurrent_publish)
    with pytest.raises((ValueError, FileExistsError)):
        await handler.handle_mp4_remux(remux)
    assert mp4.read_bytes() == b"other concurrent publisher"
    assert ts.read_bytes() == source
    with db.sync_session_factory() as session:
        assert session.get(Stream, 1).recording_path == str(ts)


@pytest.mark.asyncio
async def test_failed_legacy_link_replacement_preserves_link_and_sidecars(
    catalog, monkeypatch
):
    _, db, handler = catalog
    ts, mp4, chapters, remux = plex_restart_jobs(catalog)
    mp4.symlink_to(ts)
    await handler.handle_chapters_generation(chapters)
    source = ts.read_bytes()
    vtt = sidecar(ts, ".vtt")
    chapter_bytes = vtt.read_bytes()
    original_replace = os.replace

    def full_disk(src, dst, *args, **kwargs):
        if Path(dst) == mp4:
            raise OSError(errno.ENOSPC, "synthetic full disk")
        return original_replace(src, dst, *args, **kwargs)

    with monkeypatch.context() as fault:
        fault.setattr(os, "replace", full_disk)
        with pytest.raises(OSError) as exc:
            await handler.handle_mp4_remux(remux)
        assert exc.value.errno == errno.ENOSPC
    assert mp4.readlink() == ts
    assert ts.read_bytes() == source
    assert vtt.read_bytes() == chapter_bytes
    assert not list(mp4.parent.glob(f".{mp4.name}.processing-*"))
    with db.sync_session_factory() as session:
        assert session.get(Stream, 1).recording_path == str(ts)
    await handler.handle_mp4_remux(remux)
    assert not mp4.is_symlink() and video_frames(mp4) == video_frames(ts)
    assert ts.read_bytes() == source
    assert vtt.read_bytes() == chapter_bytes


@pytest.mark.asyncio
async def test_remux_does_not_replace_a_legacy_link_swapped_after_receipt(
    catalog, monkeypatch
):
    _, db, handler = catalog
    ts, mp4, chapters, remux = plex_restart_jobs(catalog)
    mp4.symlink_to(ts)
    await handler.handle_chapters_generation(chapters)
    source = ts.read_bytes()
    foreign = mp4.with_stem("foreign")
    foreign.write_bytes(b"foreign file")
    from app.services.processing import post_processing_task_handlers

    def create_receipt_and_swap(stage, receipt):
        remux_staging.create_remux_receipt(stage, receipt)
        foreign.replace(mp4)

    monkeypatch.setattr(
        post_processing_task_handlers, "create_remux_receipt", create_receipt_and_swap
    )
    with pytest.raises(ValueError, match="destination changed"):
        await handler.handle_mp4_remux(remux)
    assert mp4.read_bytes() == b"foreign file" and ts.read_bytes() == source
    with db.sync_session_factory() as session:
        assert session.get(Stream, 1).recording_path == str(ts)


@pytest.mark.asyncio
@pytest.mark.parametrize("legacy_link", [False, True])
@pytest.mark.parametrize("fault", ["commit", "cancel"])
@pytest.mark.parametrize("change", [None, "replace", "modify", "link", "stream"])
async def test_remux_publication_retries_only_the_original_output(
    catalog, monkeypatch, legacy_link, fault, change
):
    root, db, handler = catalog
    ts, mp4, chapters, remux = plex_restart_jobs(catalog)
    if legacy_link:
        mp4.symlink_to(ts)
    await handler.handle_chapters_generation(chapters)
    source = ts.read_bytes()
    saved = json.dumps(remux)
    sidecar_bytes = sidecar(ts, ".vtt").read_bytes()
    notices = []

    async def notify(message):
        if message["type"] == "recording_available":
            notices.append(message)

    monkeypatch.setattr(handler.connection_manager, "send_notification", notify)
    failure = OSError if fault == "commit" else asyncio.CancelledError

    def fail_commit(session):
        if any(
            isinstance(row, Stream) and row.recording_path == str(mp4)
            for row in session.dirty
        ):
            raise failure("injected publication gap")

    event.listen(Session, "before_commit", fail_commit)
    try:
        with pytest.raises(failure):
            await handler.handle_mp4_remux(json.loads(saved))
    finally:
        event.remove(Session, "before_commit", fail_commit)
    assert not notices and not mp4.is_symlink()
    original = mp4.read_bytes()
    identity = mp4.stat().st_ino
    assert video_frames(mp4) == video_frames(ts)
    foreign = ts.with_stem("foreign")
    foreign.write_bytes(b"foreign file")
    expected_path = str(ts)
    if change == "replace":
        replacement = mp4.with_stem("replacement")
        replacement.write_bytes(original)
        replacement.replace(mp4)
    elif change == "modify":
        mp4.write_bytes(original + b"modified")
    elif change == "link":
        mp4.unlink()
        mp4.symlink_to(foreign)
    elif change == "stream":
        with db.sync_session_factory() as session:
            session.get(Stream, 1).recording_path = expected_path = str(foreign)
            session.commit()

    retry = PostProcessingTaskHandlers(
        session_factory=db.sync_session_factory,
        connection_manager=handler.connection_manager,
        recordings_root_provider=lambda: root,
    )

    async def must_not_render(**kwargs):
        pytest.fail("retry tried to render again")

    monkeypatch.setattr(
        ffmpeg_utils, "embed_metadata_with_ffmpeg_wrapper", must_not_render
    )
    try:
        if change is None:
            await retry.handle_mp4_remux(json.loads(saved))
            await retry.handle_mp4_remux(json.loads(saved))
            assert (mp4.stat().st_ino, mp4.read_bytes()) == (identity, original)
            assert len(notices) == 1
            expected_path = str(mp4)
        else:
            with pytest.raises((ValueError, FileExistsError)):
                await retry.handle_mp4_remux(json.loads(saved))
            assert not notices
            if change == "link":
                assert mp4.readlink() == foreign
            else:
                assert mp4.read_bytes() == original + (
                    b"modified" if change == "modify" else b""
                )
        with db.sync_session_factory() as session:
            assert session.get(Stream, 1).recording_path == expected_path
        assert foreign.read_bytes() == b"foreign file"
        assert (
            ts.read_bytes() == source
            and sidecar(ts, ".vtt").read_bytes() == sidecar_bytes
        )
    finally:
        await retry.cleanup()


async def crash_remux_worker(payload, root, point):
    db = DatabaseLifecycle(f"sqlite:///{root.parent / 'recording.db'}")
    handler = PostProcessingTaskHandlers(
        session_factory=db.sync_session_factory,
        connection_manager=ConnectionManager(),
        recordings_root_provider=lambda: root,
    )
    owner = QueueOwnerFile(root.parent / "queue", str(uuid4()))
    owner.open()
    queue_owner_file.set(owner)

    if point == "before_move":
        receipt_link = remux_staging.create_remux_receipt

        def link_and_exit(stage, receipt):
            receipt_link(stage, receipt)
            os._exit(79)

        from app.services.processing import post_processing_task_handlers

        post_processing_task_handlers.create_remux_receipt = link_and_exit
    else:

        def exit_after_commit(session):
            if session.info.get("exit_after_commit"):
                os._exit(79)

        def mark_commit(session):
            if any(
                isinstance(row, Stream)
                and row.recording_path == payload["mp4_output_path"]
                for row in session.dirty
            ):
                session.info["exit_after_commit"] = True

        event.listen(Session, "before_commit", mark_commit)
        event.listen(Session, "after_commit", exit_after_commit)

    await handler.handle_mp4_remux(payload)
    raise AssertionError("worker did not hit crash point")


@pytest.mark.asyncio
@pytest.mark.parametrize("legacy_link", [False, True])
@pytest.mark.parametrize(
    ("point", "change"),
    [
        ("before_move", None),
        ("before_move", "changed_target"),
        ("after_commit", None),
        ("after_commit", "replaced_inode"),
        ("after_commit", "modified_inode"),
    ],
)
async def test_remux_recovers_only_the_owned_target_after_worker_exit(
    catalog, monkeypatch, legacy_link, point, change
):
    root, db, handler = catalog
    ts, mp4, chapters, remux = plex_restart_jobs(catalog)
    if legacy_link:
        mp4.symlink_to(ts)
    await handler.handle_chapters_generation(chapters)
    saved_job = json.dumps(remux)
    source = ts.read_bytes()
    vtt = sidecar(ts, ".vtt")
    chapter_bytes = vtt.read_bytes()
    notices = []

    async def notify(message):
        if message["type"] == "recording_available":
            notices.append(message)

    monkeypatch.setattr(handler.connection_manager, "send_notification", notify)
    worker = subprocess.run(
        [
            sys.executable,
            "-c",
            "import asyncio, json, sys; from pathlib import Path; "
            "from tests.test_published_recording_sidecars import crash_remux_worker; "
            "asyncio.run(crash_remux_worker(json.loads(sys.argv[1]), Path(sys.argv[2]), sys.argv[3]))",
            saved_job,
            str(root),
            point,
        ],
        cwd=Path(__file__).resolve().parents[1],
        capture_output=True,
        timeout=30,
    )
    assert worker.returncode == 79, worker.stderr.decode(errors="replace")
    staging = mp4.with_name(f".{mp4.name}.processing")
    (receipt,) = staging.glob("pending-*")
    if point == "before_move":
        if legacy_link:
            assert mp4.readlink() == ts
        else:
            assert not os.path.lexists(mp4)
    else:
        assert mp4.stat().st_ino == receipt.stat().st_ino

    before_path = str(ts if point == "before_move" else mp4)
    with db.sync_session_factory() as session:
        assert session.get(Stream, 1).recording_path == before_path
        state = session.scalar(
            select(RecordingProcessingState).filter_by(recording_id=2)
        )
        assert state.mp4_remux_status == "running"

    if change == "changed_target":
        if legacy_link:
            replacement = mp4.with_stem("other-link")
            replacement.symlink_to(ts)
            replacement.replace(mp4)
        else:
            mp4.write_bytes(receipt.read_bytes())
    elif change == "replaced_inode":
        replacement = mp4.with_stem("other-file")
        replacement.write_bytes(mp4.read_bytes())
        replacement.replace(mp4)
        assert mp4.stat().st_ino != receipt.stat().st_ino
    elif change == "modified_inode":
        mp4.write_bytes(mp4.read_bytes() + b"modified")
        assert mp4.stat().st_ino == receipt.stat().st_ino

    target_before = (
        (mp4.lstat().st_ino, mp4.readlink() if mp4.is_symlink() else mp4.read_bytes())
        if os.path.lexists(mp4)
        else None
    )
    owner = QueueOwnerFile(root.parent / "queue", str(uuid4()))
    owner.open()
    context = queue_owner_file.set(owner)
    try:
        if change is not None:
            with pytest.raises((ValueError, FileExistsError)):
                await handler.handle_mp4_remux(json.loads(saved_job))
            assert not notices and receipt.exists()
            assert (
                mp4.lstat().st_ino,
                mp4.readlink() if mp4.is_symlink() else mp4.read_bytes(),
            ) == target_before
        else:
            await handler.handle_mp4_remux(json.loads(saved_job))
            identity = mp4.stat().st_ino, mp4.read_bytes()
            await handler.handle_mp4_remux(json.loads(saved_job))
            assert (mp4.stat().st_ino, mp4.read_bytes()) == identity
            if point == "after_commit":
                assert identity == target_before and not notices
            else:
                assert len(notices) == 1
            assert not mp4.is_symlink() and video_frames(mp4) == video_frames(ts)
            assert not list(staging.glob("pending-*"))
            assert not list(staging.glob("*/*.mp4"))
    finally:
        queue_owner_file.reset(context)
        owner.close(remove=True)

    with db.sync_session_factory() as session:
        assert session.get(Stream, 1).recording_path == (
            str(mp4) if not change else before_path
        )
        state = session.scalar(
            select(RecordingProcessingState).filter_by(recording_id=2)
        )
        assert state.mp4_remux_status == ("failed" if change else "completed")
    assert ts.read_bytes() == source and vtt.read_bytes() == chapter_bytes
