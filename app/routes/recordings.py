"""
Recordings API Routes

Provides endpoints for recordings management and querying.
"""

import logging
from pathlib import Path
from typing import Annotated

from fastapi import APIRouter, HTTPException, Depends, Query, Request
from sqlalchemy import JSON, String, and_, case, func, or_, select
from sqlalchemy.orm import Session, aliased, contains_eager

from app.bootstrap.settings import resolve_app_settings
from app.database import SessionLocal
from app.dependencies import get_db, require_scopes
from app.models import Recording, RecordingProcessingState, Streamer, Stream
from app.dependencies import get_recording_manager
from app.services.system.logging_service import logging_service
from app.services.communication.websocket_manager import websocket_manager

router = APIRouter(prefix="/recordings", tags=["recordings"])
logger = logging.getLogger("streamvault")


def get_recording_service():
    """Compatibility alias for the process-scoped recording manager."""
    return get_recording_manager()


def _recording_directory(request: Request) -> str:
    return resolve_app_settings(request.app).RECORDING_DIRECTORY


def _matches_canonical_publication(
    source: Path, publication: str, recording_directory: str
) -> bool:
    # Remux resolves the directory, but never accepts a symlink as the TS.
    # Resolve only the parent: successful cleanup may have removed the TS.
    root = Path(recording_directory)
    try:
        canonical_root = root.resolve(strict=True)
        if not (
            source.is_relative_to(root.absolute())
            or source.is_relative_to(canonical_root)
        ):
            return False
        parent = source.parent.resolve(strict=True)
        target = parent / source.with_suffix(".mp4").name
        return (
            parent.is_relative_to(canonical_root)
            and str(target) == publication
            and not source.is_symlink()
            and target.is_file(follow_symlinks=False)
        )
    except OSError, ValueError:
        return False


def _has_conflicting_capture(
    source: Path, peers: list[str | None], *, through_alias: bool
) -> bool:
    # Only paths with a matching file name (or no stored path) reach here.
    # Compare directories rather than resolving the TS that cleanup removed.
    try:
        for path in peers:
            if not path:
                if through_alias:
                    return True
                continue
            peer = Path(path)
            if not peer.is_absolute() or peer.parent.resolve(
                strict=True
            ) == source.parent.resolve(strict=True):
                return True
    except OSError, ValueError:
        return True
    return False


def _read_recording_history(
    db: Session, limit: int, recording_directory: str | None
) -> list[dict[str, str | int | float | None]]:
    state = RecordingProcessingState
    page = (
        select(Recording)
        .where(Recording.status == "completed")
        .order_by(Recording.end_time.desc(), Recording.id.desc())
        .limit(limit)
        .cte("history_page")
    )
    candidates = (
        select(page.c.id, page.c.stream_id, page.c.path, Stream.recording_path)
        .join(Stream, Stream.id == page.c.stream_id)
        .join(
            state,
            and_(
                state.recording_id == page.c.id,
                state.stream_id == Stream.id,
                state.streamer_id == Stream.streamer_id,
                state.mp4_remux_status == "completed",
                state.mp4_validation_status == "completed",
            ),
        )
        .where(page.c.path.is_not(None), Stream.recording_path.is_not(None))
        .cte("publication_candidates")
    )

    # Keep page-key membership as a filter, not a semi-join that can put a
    # full catalog scan inside a loop over the page's keys (PostgreSQL 19).
    other_capture = aliased(Recording)
    publication_path = candidates.c.recording_path
    canonical_source = case(
        (
            publication_path.endswith(".mp4"),
            func.substr(
                publication_path, 1, func.length(publication_path) - 4, type_=String
            )
            + ".ts",
        )
    )
    capture_claims = (
        select(other_capture.path, func.count().label("claims"))
        .where(
            other_capture.path.in_(
                select(candidates.c.path).union_all(
                    select(candidates.c.recording_path), select(canonical_source)
                )
            ).is_(True)
        )
        .group_by(other_capture.path)
        .cte("capture_claims")
    )
    other_stream = aliased(Stream)
    shared_stream_paths = (
        select(other_stream.recording_path)
        .where(
            other_stream.recording_path.in_(select(candidates.c.recording_path)).is_(
                True
            )
        )
        .group_by(other_stream.recording_path)
        .having(func.count() > 1)
    )
    # A completed sibling without a path cannot be ruled out as the publisher.
    streams_with_missing_sources = (
        select(other_capture.stream_id)
        .where(
            other_capture.stream_id.in_(select(candidates.c.stream_id)),
            other_capture.status == "completed",
            or_(other_capture.path.is_(None), other_capture.path == ""),
        )
        .distinct()
    )
    published_path = case(
        (
            and_(
                ~candidates.c.path.in_(
                    select(capture_claims.c.path).where(capture_claims.c.claims > 1)
                ),
                ~candidates.c.recording_path.in_(select(capture_claims.c.path)),
                ~candidates.c.recording_path.in_(shared_stream_paths),
                ~candidates.c.stream_id.in_(streams_with_missing_sources),
            ),
            candidates.c.recording_path,
        )
    )
    # A directory alias cannot change the file name. Read only potential
    # same-stream claims in the history SELECT, including peers outside the page.
    if db.get_bind().dialect.name == "sqlite":
        # Quote before splitting so unusual characters remain literal JSON data.
        def filename(path):
            return func.json_extract(
                func.replace(func.json_array(path), "/", '","'), "$[#-1]"
            )

        aggregate_paths = func.json_group_array
    else:

        def filename(path):
            return func.split_part(path, "/", -1)

        aggregate_paths = func.json_agg

    peers = (
        select(aggregate_paths(other_capture.path, type_=JSON))
        .where(
            other_capture.stream_id == candidates.c.stream_id,
            other_capture.id != candidates.c.id,
            or_(
                other_capture.path.is_(None),
                other_capture.path == "",
                filename(other_capture.path).in_(
                    (filename(canonical_source), filename(publication_path))
                ),
            ),
        )
        .scalar_subquery()
    )
    unambiguous_alias = case(
        (
            canonical_source != candidates.c.path,
            ~canonical_source.in_(select(capture_claims.c.path)),
        )
    )
    history_recording = aliased(Recording, page)
    statement = (
        select(history_recording, published_path, unambiguous_alias, peers)
        .outerjoin(history_recording.stream)
        .options(contains_eager(history_recording.stream).joinedload(Stream.streamer))
        .outerjoin(candidates, candidates.c.id == history_recording.id)
        .order_by(history_recording.end_time.desc(), history_recording.id.desc())
    )
    results = []
    for recording, publication, alias_allowed, peer_paths in db.execute(statement):
        stream = recording.stream
        streamer = stream.streamer if stream else None
        file_path = recording.path
        if streamer and file_path and publication:
            source = Path(file_path)
            direct = source.suffix == ".ts" and publication == str(
                source.with_suffix(".mp4")
            )
            # Normal remux publishes the same absolute capture path with an MP4 suffix.
            if (
                source.is_absolute()
                and str(source) == file_path
                and ".." not in source.parts
                and source.suffix == ".ts"
                and (
                    direct
                    or (
                        alias_allowed
                        and recording_directory is not None
                        and _matches_canonical_publication(
                            source, publication, recording_directory
                        )
                    )
                )
                and not _has_conflicting_capture(
                    source, peer_paths or [], through_alias=not direct
                )
            ):
                file_path = publication
        result: dict[str, str | int | float | None] = {
            "id": recording.id,
            "stream_id": recording.stream_id,
            "streamer_name": streamer.username if streamer else "Unknown",
            "title": stream.title if stream else "No Title",
            "started_at": recording.start_time.isoformat()
            if recording.start_time
            else None,
            "ended_at": recording.end_time.isoformat() if recording.end_time else None,
            "duration": recording.duration,
            "file_path": file_path,
            "status": recording.status,
        }
        results.append(result)
    return results


@router.get("/latest")
def get_latest_recording(
    db: Session = Depends(get_db),
    recording_directory: Annotated[str | None, Depends(_recording_directory)] = None,
):
    """Get the most recent completed recording for performance optimization"""
    try:
        recordings = _read_recording_history(db, 1, recording_directory)
        return {"recording": recordings[0] if recordings else None}
    except Exception as e:
        logger.error(f"Error getting latest recording: {e}")
        raise HTTPException(status_code=500, detail="Failed to get latest recording")


@router.get("/recent")
def get_recent_recordings(
    limit: int = Query(default=10, ge=1, le=50),
    db: Session = Depends(get_db),
    recording_directory: Annotated[str | None, Depends(_recording_directory)] = None,
):
    """Get recent recordings for performance optimization"""
    try:
        return {"recordings": _read_recording_history(db, limit, recording_directory)}
    except Exception as e:
        logger.error(f"Error getting recent recordings: {e}")
        raise HTTPException(status_code=500, detail="Failed to get recent recordings")


@router.post("/force-stop", dependencies=[Depends(require_scopes("recording:write"))])
async def force_stop_recording(request_data: dict):
    """Force stop a recording for a specific streamer"""
    try:
        streamer_id = request_data.get("streamer_id")
        if not streamer_id:
            raise HTTPException(status_code=400, detail="streamer_id is required")

        # Get streamer info for notifications
        with SessionLocal() as db:
            streamer = db.query(Streamer).filter(Streamer.id == streamer_id).first()
            streamer_name = streamer.username if streamer else f"Streamer {streamer_id}"

        # Log the force stop request
        logging_service.log_recording_activity(
            "FORCE_STOP_REQUEST",
            f"Streamer {streamer_id}",
            "Force stop requested via API",
        )

        result = await get_recording_service().stop_recording_manual(streamer_id)
        if result:
            logging_service.log_recording_activity(
                "FORCE_STOP_SUCCESS",
                f"Streamer {streamer_id}",
                "Recording force stopped successfully via API",
            )

            # Send success toast notification
            await websocket_manager.send_toast_notification(
                toast_type="success",
                title=f"Recording Stopped - {streamer_name}",
                message="Recording force stopped successfully!",
            )

            return {
                "status": "success",
                "message": "Recording force stopped successfully",
            }
        else:
            logging_service.log_recording_activity(
                "FORCE_STOP_FAILED",
                f"Streamer {streamer_id}",
                "No active recording found",
                "warning",
            )

            # Send warning toast notification
            await websocket_manager.send_toast_notification(
                toast_type="warning",
                title=f"Force Stop Recording - {streamer_name}",
                message="No active recording found to stop.",
            )

            return {"status": "error", "message": "No active recording found"}
    except Exception as e:
        logging_service.log_recording_error(
            streamer_id, f"Streamer {streamer_id}", "API_FORCE_STOP_ERROR", str(e)
        )
        logger.error(f"Error force stopping recording: {e}")

        # Send error toast notification
        try:
            with SessionLocal() as db:
                streamer = db.query(Streamer).filter(Streamer.id == streamer_id).first()
                streamer_name = (
                    streamer.username if streamer else f"Streamer {streamer_id}"
                )

            await websocket_manager.send_toast_notification(
                toast_type="error",
                title=f"Force Stop Recording - {streamer_name}",
                message="Failed to force stop recording",
            )
        except Exception as notification_error:
            logger.error(f"Failed to send error notification: {notification_error}")

        raise HTTPException(status_code=500, detail="Internal server error")
