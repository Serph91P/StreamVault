from fastapi import APIRouter, HTTPException, Depends, Path
from app.database import SessionLocal
from app.models import (
    GlobalSettings,
    RecordingSettings,
    StreamerRecordingSettings,
    Streamer,
    Stream,
    Recording,
    TwitchUpstreamLease,
)
from app.schemas.recording import (
    RecordingSettingsSchema,
    RecordingSettingsUpdate,
    StreamerRecordingSettingsSchema,
    StreamerRecordingSettingsUpdate,
    ActiveRecordingSchema,
)
from app.schemas.recording import (
    CleanupPolicySchema,
    CleanupPreviewRequest,
    CleanupPreviewResponse,
    StorageUsageSchema,
)
from app.dependencies import (
    require_scopes,
    get_db,
    get_recording_manager,
    get_application_recording_manager,
    get_application_session_factory,
    get_streamlink_config_service,
    get_websocket_manager,
    get_logging_service,
    get_image_service,
    get_recording_status_cache,
    get_retention_service,
)
from app.services.system.streamlink_config_service import StreamlinkConfigService
from app.utils.async_db_utils import run_in_thread_pool
from collections.abc import Callable
from app.utils.cache import SimpleCache
from app.services.recording.config_manager import (
    FILENAME_PRESETS,
)  # Import FILENAME_PRESETS from config_manager
from app.services.system.logging_service import (
    LoggingService,
    logging_service as logging_service,
)
from app.services.communication.websocket_manager import ConnectionManager
from app.services.unified_image_service import (
    UnifiedImageService,
    unified_image_service as unified_image_service,
)
from sqlalchemy.orm import Session, joinedload
import logging
from typing import Annotated, List, Dict
from datetime import datetime, timezone

from app.services.recording.recording_manager import RecordingManager
from app.services.system.cleanup_service import CleanupService, InvalidRetentionPolicy
from pydantic import ValidationError

# Cache constants
FALLBACK_SUFFIX = "_fallback"

logger = logging.getLogger("streamvault")

router = APIRouter(prefix="/api/recording", tags=["recording"])


def get_recording_service() -> "RecordingManager":
    """Compatibility alias for the process-scoped recording manager."""
    return get_recording_manager()


@router.get("/settings", response_model=RecordingSettingsSchema)
async def get_recording_settings(
    session_factory: Callable[[], Session] = Depends(get_application_session_factory),
) -> RecordingSettingsSchema:
    def read() -> RecordingSettingsSchema:
        with session_factory() as db:
            settings = db.query(RecordingSettings).first()
            global_settings = db.query(GlobalSettings).first()
            if not global_settings:
                global_settings = GlobalSettings()
                db.add(global_settings)
                db.commit()
                db.refresh(global_settings)
            if not settings:
                # Initialize with default values
                settings = RecordingSettings(
                    enabled=True,
                    output_directory="/recordings",
                    filename_template="{streamer}/{streamer}_{year}-{month}-{day}_{hour}-{minute}_{title}_{game}",
                    filename_preset="default",
                    default_quality="best",
                    use_chapters=True,
                )
                db.add(settings)
                db.commit()
                db.refresh(settings)

            # Parse the cleanup policy if it exists
            cleanup_policy = None
            if settings.cleanup_policy:
                try:
                    import json

                    cleanup_policy = CleanupPolicySchema.parse_obj(
                        json.loads(settings.cleanup_policy)
                    )
                except Exception as e:
                    logger.warning(f"Error parsing cleanup policy: {e}")

            # Create response
            response = RecordingSettingsSchema(
                enabled=settings.enabled,
                output_directory=settings.output_directory,
                filename_template=settings.filename_template,
                filename_preset=getattr(settings, "filename_preset", "default"),
                default_quality=settings.default_quality,
                supported_codecs=global_settings.supported_codecs,
                use_chapters=settings.use_chapters,
                use_category_as_chapter_title=getattr(
                    settings, "use_category_as_chapter_title", False
                ),
                max_streams_per_streamer=getattr(
                    settings, "max_streams_per_streamer", 0
                ),
                cleanup_policy=cleanup_policy,
            )

            return response

    try:
        return await run_in_thread_pool(read)
    except Exception as e:
        logger.error(f"Error fetching recording settings: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Internal server error")


@router.post(
    "/settings",
    response_model=RecordingSettingsSchema,
    dependencies=[Depends(require_scopes("recording:write"))],
)
async def update_recording_settings(
    settings_data: RecordingSettingsUpdate,
    session_factory: Callable[[], Session] = Depends(get_application_session_factory),
    config_service: StreamlinkConfigService = Depends(get_streamlink_config_service),
) -> RecordingSettingsSchema:
    def store() -> tuple[RecordingSettingsSchema, bool]:
        with session_factory() as db:
            # Get existing settings
            existing_settings = db.query(RecordingSettings).first()

            if not existing_settings:
                # Create new settings if doesn't exist
                existing_settings = RecordingSettings()
                db.add(existing_settings)

            global_settings = db.query(GlobalSettings).first()
            if not global_settings:
                global_settings = GlobalSettings()
                db.add(global_settings)

            # Omitted fields from older clients must not reset global preferences.
            codec_changed = (
                "supported_codecs" in settings_data.model_fields_set
                and settings_data.supported_codecs != global_settings.supported_codecs
            )
            if codec_changed:
                global_settings.supported_codecs = settings_data.supported_codecs

            # Update fields
            existing_settings.enabled = settings_data.enabled
            existing_settings.output_directory = settings_data.output_directory
            existing_settings.filename_template = settings_data.filename_template
            existing_settings.default_quality = settings_data.default_quality
            existing_settings.use_chapters = settings_data.use_chapters

            # Update filename_preset if provided
            if (
                hasattr(settings_data, "filename_preset")
                and settings_data.filename_preset
            ):
                existing_settings.filename_preset = settings_data.filename_preset

            # Add the new field
            if hasattr(settings_data, "use_category_as_chapter_title"):
                existing_settings.use_category_as_chapter_title = (
                    settings_data.use_category_as_chapter_title
                )

            if "max_streams_per_streamer" in settings_data.model_fields_set:
                existing_settings.max_streams_per_streamer = (
                    settings_data.max_streams_per_streamer
                )

            # Update cleanup policy if provided
            if (
                hasattr(settings_data, "cleanup_policy")
                and settings_data.cleanup_policy
            ):
                import json

                existing_settings.cleanup_policy = json.dumps(
                    settings_data.cleanup_policy.dict()
                )

            # Load insert defaults without committing before response validation.
            db.flush()

            # Parse cleanup policy back to object for response
            cleanup_policy = None
            if existing_settings.cleanup_policy:
                try:
                    import json
                    from app.schemas.recording import CleanupPolicySchema

                    cleanup_policy = CleanupPolicySchema.parse_obj(
                        json.loads(existing_settings.cleanup_policy)
                    )
                except Exception as e:
                    logger.warning(f"Error parsing cleanup policy for response: {e}")

            # Create response with properly parsed cleanup policy
            response = RecordingSettingsSchema(
                enabled=existing_settings.enabled,
                output_directory=existing_settings.output_directory,
                filename_template=existing_settings.filename_template,
                filename_preset=getattr(
                    existing_settings, "filename_preset", "default"
                ),
                default_quality=existing_settings.default_quality,
                supported_codecs=global_settings.supported_codecs,
                use_chapters=existing_settings.use_chapters,
                use_category_as_chapter_title=getattr(
                    existing_settings, "use_category_as_chapter_title", False
                ),
                max_streams_per_streamer=getattr(
                    existing_settings, "max_streams_per_streamer", 0
                ),
                cleanup_policy=cleanup_policy,
            )
            db.commit()
            return response, codec_changed

    try:
        response, codec_changed = await run_in_thread_pool(store)
        if codec_changed:
            try:
                if not await config_service.regenerate_config():
                    logger.warning(
                        "Failed to update Streamlink config after codec change"
                    )
            except Exception as config_error:
                logger.error(
                    "Error regenerating Streamlink config (%s)",
                    type(config_error).__name__,
                )
        return response
    except Exception as e:
        logger.error(f"Error updating recording settings: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Internal server error")


@router.get("/streamers", response_model=List[StreamerRecordingSettingsSchema])
def get_all_streamer_recording_settings(
    session_factory: Callable[[], Session] = Depends(get_application_session_factory),
    unified_image_service: UnifiedImageService = Depends(get_image_service),
) -> list[StreamerRecordingSettingsSchema]:
    try:
        with session_factory() as db:
            # Get all streamers first
            streamers = db.query(Streamer).all()

            # Get all existing recording settings
            existing_settings = db.query(StreamerRecordingSettings).all()

            # Create a dictionary for quick lookup
            settings_dict = {s.streamer_id: s for s in existing_settings}

            # Create or get settings for each streamer
            result = []
            for streamer in streamers:
                if streamer.id in settings_dict:
                    # Use existing settings
                    settings = settings_dict[streamer.id]
                else:
                    # Create default settings
                    settings = StreamerRecordingSettings(
                        streamer_id=streamer.id, enabled=True
                    )
                    db.add(settings)
                    db.flush()
                # Create response object
                try:
                    cleanup_policy = None
                    if hasattr(settings, "cleanup_policy") and settings.cleanup_policy:
                        import json

                        cleanup_policy = CleanupPolicySchema.parse_obj(
                            json.loads(settings.cleanup_policy)
                        )
                except Exception as e:
                    logger.warning(f"Error parsing cleanup policy: {e}")
                    cleanup_policy = None

                result.append(
                    StreamerRecordingSettingsSchema(
                        streamer_id=streamer.id,
                        username=streamer.username,
                        profile_image_url=unified_image_service.get_profile_image_url(
                            streamer.id, streamer.profile_image_url
                        ),
                        enabled=settings.enabled,
                        quality=settings.quality,
                        custom_filename=settings.custom_filename,
                        max_streams=settings.max_streams,
                        twitch_auth_priority=settings.twitch_auth_priority,
                        cleanup_policy=cleanup_policy,
                        use_global_cleanup_policy=settings.use_global_cleanup_policy
                        is not False,
                    )
                )

            db.commit()
            return result
    except Exception as e:
        logger.error(f"Error fetching streamer recording settings: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Internal server error")


# async def update_streamer_recording_settings(
#     streamer_id: int,
#     settings_data: StreamerRecordingSettingsSchema
# ):
#     try:
#         with SessionLocal() as db:
#             settings = db.query(StreamerRecordingSettings).filter_by(streamer_id=streamer_id).first()
#             if not settings:
#                 settings = StreamerRecordingSettings(streamer_id=streamer_id)
#                 db.add(settings)

#             settings.enabled = settings_data.enabled
#             settings.quality = settings_data.quality
#             settings.custom_filename = settings_data.custom_filename

#             db.commit()

#             streamer = db.query(Streamer).get(streamer_id)

#             return StreamerRecordingSettingsSchema(
#                 streamer_id=settings.streamer_id,
#                 username=streamer.username if streamer else None,
#                 enabled=settings.enabled,
#                 quality=settings.quality,
#                 custom_filename=settings.custom_filename
#             )
#     except Exception as e:
#         logger.error(f"Error updating streamer recording settings: {e}")
#         raise HTTPException(status_code=500, detail="Internal server error")


def _is_pending_auth_handoff(upstream_lease: TwitchUpstreamLease) -> bool:
    """Distinguish queued transitions from durable blocked/failure reasons."""
    if upstream_lease.handoff_reason in {
        "higher_priority_recording",
        "awaiting_higher_priority_handoff",
    }:
        return False
    return bool(
        upstream_lease.state == "ROTATING" or upstream_lease.handoff_target_channel
    )


def _read_active_recordings(
    session_factory: Callable[[], Session] | None = None,
) -> list[dict[str, object]]:
    """Own the entire synchronous DB scope and return only response values."""
    factory = session_factory if session_factory is not None else SessionLocal
    with factory() as db:
        recordings = (
            db.query(Recording)
            .join(Stream)
            .join(Streamer)
            .filter(Recording.status == "recording")
            .options(joinedload(Recording.stream).joinedload(Stream.streamer))
            .all()
        )
        if not recordings:
            return []
        streamer_ids = {item.stream.streamer_id for item in recordings}
        recording_ids = {item.id for item in recordings}
        settings: dict[int, StreamerRecordingSettings] = {}
        for setting_row in (
            db.query(StreamerRecordingSettings)
            .filter(StreamerRecordingSettings.streamer_id.in_(streamer_ids))
            .order_by(StreamerRecordingSettings.id)
            .all()
        ):
            settings.setdefault(setting_row.streamer_id, setting_row)
        leases: dict[int | None, TwitchUpstreamLease] = {}
        for lease_row in (
            db.query(TwitchUpstreamLease)
            .filter(
                TwitchUpstreamLease.recording_id.in_(recording_ids),
                TwitchUpstreamLease.state.in_(
                    ("STARTING", "ACTIVE", "ROTATING", "RECOVERING")
                ),
            )
            .order_by(TwitchUpstreamLease.id)
            .all()
        ):
            leases.setdefault(lease_row.recording_id, lease_row)
        result = []
        now = datetime.now(timezone.utc)
        if now.tzinfo is None:
            now = now.replace(tzinfo=timezone.utc)
        for item in recordings:
            stream = item.stream
            setting = settings.get(stream.streamer_id)
            lease = leases.get(item.id)
            started = item.start_time
            if started and started.tzinfo is None:
                started = started.replace(tzinfo=timezone.utc)
            result.append(
                ActiveRecordingSchema(
                    id=item.id,
                    stream_id=item.stream_id,
                    streamer_id=stream.streamer_id,
                    streamer_name=stream.streamer.username,
                    title=stream.title or "",
                    started_at=item.start_time.isoformat() if item.start_time else "",
                    file_path=item.path or "",
                    status=item.status,
                    duration=int((now - started).total_seconds()) if started else 0,
                    twitch_auth_priority=setting.twitch_auth_priority if setting else 0,
                    effective_auth_mode="authenticated"
                    if lease and lease.auth_key
                    else "anonymous"
                    if lease
                    else "unknown",
                    pending_handoff=_is_pending_auth_handoff(lease) if lease else False,
                    handoff_reason=(
                        lease.handoff_reason
                        or (
                            "segment_boundary_transition"
                            if lease.state == "ROTATING"
                            else None
                        )
                    )
                    if lease
                    else None,
                    partial_recording_warning=lease.partial_recording_warning
                    if lease
                    else False,
                ).model_dump()
            )
        return result


@router.get("/active", response_model=List[ActiveRecordingSchema])
async def get_active_recordings(
    session_factory: Callable[[], Session] = Depends(get_application_session_factory),
    status_cache: SimpleCache = Depends(get_recording_status_cache),
) -> list[dict[str, object]] | None:
    """Get all active recordings"""
    import asyncio
    from app.utils.async_db_utils import run_in_thread_pool
    from sqlalchemy.exc import TimeoutError, OperationalError

    app_cache = status_cache

    # Check cache first (with short TTL to reduce database load)
    cache_key = "active_recordings"
    cached_result: list[dict[str, object]] | None = app_cache.get(cache_key)
    if cached_result is not None:
        logger.debug(f"Returning {len(cached_result)} active recordings from cache")
        return cached_result

    max_retries = 3
    retry_delay = 0.1

    for attempt in range(max_retries):
        try:
            result = await run_in_thread_pool(_read_active_recordings, session_factory)

            # Cache the result for a short time (2 seconds) to reduce database load
            app_cache.set(cache_key, result, ttl=2)
            # Store a longer-term fallback cache for emergencies
            app_cache.set(f"{cache_key}{FALLBACK_SUFFIX}", result, ttl=300)

            logger.info(f"Returning {len(result)} active recordings")
            return result

        except (TimeoutError, OperationalError) as e:
            if "QueuePool" in str(e) or "timeout" in str(e).lower():
                logger.warning(
                    f"Database connection pool issue on attempt {attempt + 1}: {e}"
                )
                if attempt < max_retries - 1:
                    await asyncio.sleep(retry_delay * (2**attempt))
                    continue
                else:
                    logger.error(
                        f"Database connection pool exhausted after {max_retries} attempts"
                    )
                    # Return cached result if available, even if expired
                    fallback_result: list[dict[str, object]] | None = app_cache.get(
                        f"{cache_key}{FALLBACK_SUFFIX}"
                    )
                    if fallback_result is not None:
                        logger.info(
                            f"Returning fallback cached result with {len(fallback_result)} recordings"
                        )
                        return fallback_result
                    return []  # Return empty list instead of failing
            else:
                logger.error(f"Database error: {e}")
                return []
        except Exception as e:
            logger.error(f"Error fetching active recordings: {e}", exc_info=True)
            # Return empty list on error
            return []

    return None


def _streamer_name_snapshot(
    session_factory: Callable[[], Session], streamer_id: int
) -> str:
    with session_factory() as db:
        streamer = db.query(Streamer).filter(Streamer.id == streamer_id).first()
        return streamer.username if streamer else f"Streamer {streamer_id}"


@router.post(
    "/stop/{streamer_id}",
    response_model=None,
    dependencies=[Depends(require_scopes("recording:write"))],
)
async def stop_recording(
    streamer_id: int,
    session_factory: Callable[[], Session] = Depends(get_application_session_factory),
    recording_manager: RecordingManager = Depends(get_application_recording_manager),
    websocket_manager: ConnectionManager = Depends(get_websocket_manager),
    logging_service: LoggingService = Depends(get_logging_service),
) -> dict[str, str]:
    """Manually stop an active recording"""

    try:
        streamer_name = await run_in_thread_pool(
            _streamer_name_snapshot, session_factory, streamer_id
        )

        # Log the stop request
        await run_in_thread_pool(
            logging_service.log_recording_activity,
            "STOP_REQUEST",
            f"Streamer {streamer_id}",
            "Manual stop requested via API",
        )

        result = await recording_manager.stop_recording_manual(streamer_id)
        if result:
            await run_in_thread_pool(
                logging_service.log_recording_activity,
                "STOP_SUCCESS",
                f"Streamer {streamer_id}",
                "Recording stopped successfully via API",
            )

            # Send success toast notification
            await websocket_manager.send_toast_notification(
                toast_type="success",
                title=f"Recording Stopped - {streamer_name}",
                message="Recording stopped successfully!",
            )

            return {"status": "success", "message": "Recording stopped successfully"}
        else:
            await run_in_thread_pool(
                logging_service.log_recording_activity,
                "STOP_FAILED",
                f"Streamer {streamer_id}",
                "No active recording found",
                "warning",
            )

            # Send warning toast notification
            await websocket_manager.send_toast_notification(
                toast_type="warning",
                title=f"Stop Recording - {streamer_name}",
                message="No active recording found to stop.",
            )

            return {"status": "error", "message": "No active recording found"}
    except Exception as e:
        await run_in_thread_pool(
            logging_service.log_recording_error,
            streamer_id,
            f"Streamer {streamer_id}",
            "API_STOP_ERROR",
            str(e),
        )
        logger.error(f"Error stopping recording: {e}")

        # Send error toast notification
        try:
            streamer_name = await run_in_thread_pool(
                _streamer_name_snapshot, session_factory, streamer_id
            )

            await websocket_manager.send_toast_notification(
                toast_type="error",
                title=f"Stop Recording - {streamer_name}",
                message="Failed to stop recording",
            )
        except Exception as notification_error:
            logger.error(f"Failed to send error notification: {notification_error}")

        raise HTTPException(status_code=500, detail="Internal server error")


@router.post(
    "/streamers/{streamer_id}",
    response_model=StreamerRecordingSettingsSchema,
    dependencies=[Depends(require_scopes("recording:write"))],
)
def update_streamer_recording_settings(
    streamer_id: int,
    settings: StreamerRecordingSettingsUpdate,
    db: Session = Depends(get_db),
    logging_service: LoggingService = Depends(get_logging_service),
    unified_image_service: UnifiedImageService = Depends(get_image_service),
) -> StreamerRecordingSettingsSchema:
    """Update recording settings for a specific streamer"""
    try:
        # Check if the streamer exists
        streamer = db.query(Streamer).filter(Streamer.id == streamer_id).first()
        if not streamer:
            raise HTTPException(
                status_code=404, detail=f"Streamer with ID {streamer_id} not found"
            )
        # Get or create streamer recording settings
        streamer_settings = (
            db.query(StreamerRecordingSettings)
            .filter(StreamerRecordingSettings.streamer_id == streamer_id)
            .first()
        )

        if not streamer_settings:
            streamer_settings = StreamerRecordingSettings(streamer_id=streamer_id)
            db.add(streamer_settings)

        # Update settings
        db.flush()
        old_enabled = streamer_settings.enabled if streamer_settings else False

        streamer_settings.enabled = settings.enabled
        if "quality" in settings.model_fields_set:
            old_quality = streamer_settings.quality
            streamer_settings.quality = settings.quality
            if old_quality != settings.quality:
                logging_service.log_configuration_change(
                    "quality", str(old_quality), str(settings.quality), streamer_id
                )
        if settings.custom_filename is not None:
            old_filename = streamer_settings.custom_filename
            streamer_settings.custom_filename = settings.custom_filename
            if old_filename != settings.custom_filename:
                logging_service.log_configuration_change(
                    "custom_filename",
                    str(old_filename),
                    str(settings.custom_filename),
                    streamer_id,
                )
        if settings.max_streams is not None:
            old_max_streams = streamer_settings.max_streams
            streamer_settings.max_streams = settings.max_streams
            if old_max_streams != settings.max_streams:
                logging_service.log_configuration_change(
                    "max_streams",
                    str(old_max_streams),
                    str(settings.max_streams),
                    streamer_id,
                )

        if hasattr(settings, "model_fields_set"):
            provided_fields = settings.model_fields_set
        else:
            provided_fields = settings.__fields_set__
        if "twitch_auth_priority" in provided_fields:
            old_priority = streamer_settings.twitch_auth_priority
            streamer_settings.twitch_auth_priority = settings.twitch_auth_priority
            if old_priority != settings.twitch_auth_priority:
                logging_service.log_configuration_change(
                    "twitch_auth_priority",
                    str(old_priority),
                    str(settings.twitch_auth_priority),
                    streamer_id,
                )

        # Log the enabled/disabled change
        if old_enabled != settings.enabled:
            logging_service.log_configuration_change(
                "recording_enabled",
                str(old_enabled),
                str(settings.enabled),
                streamer_id,
            )

        # Update cleanup policy if provided
        if settings.cleanup_policy is not None:
            import json

            streamer_settings.cleanup_policy = json.dumps(
                settings.cleanup_policy.dict()
            )

        # Return updated settings with streamer info
        try:
            cleanup_policy = None
            if streamer_settings.cleanup_policy:
                import json

                cleanup_policy = CleanupPolicySchema.parse_obj(
                    json.loads(streamer_settings.cleanup_policy)
                )
        except Exception as e:
            logger.warning(f"Error parsing cleanup policy: {e}")
            cleanup_policy = None

        response = StreamerRecordingSettingsSchema(
            streamer_id=streamer_settings.streamer_id,
            username=streamer.username,
            profile_image_url=unified_image_service.get_profile_image_url(
                streamer.id, streamer.profile_image_url
            ),
            enabled=streamer_settings.enabled,
            quality=streamer_settings.quality,
            custom_filename=streamer_settings.custom_filename,
            max_streams=streamer_settings.max_streams,
            twitch_auth_priority=streamer_settings.twitch_auth_priority,
            cleanup_policy=cleanup_policy,
            use_global_cleanup_policy=streamer_settings.use_global_cleanup_policy
            is not False,
        )
        db.commit()
        return response
    except HTTPException:
        raise
    except Exception as e:
        db.rollback()
        logger.error(f"Error updating streamer recording settings: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Internal server error")


@router.post(
    "/force-start/{streamer_id}",
    response_model=None,
    dependencies=[Depends(require_scopes("recording:write"))],
)
async def force_start_recording(
    streamer_id: int,
    session_factory: Callable[[], Session] = Depends(get_application_session_factory),
    recording_manager: RecordingManager = Depends(get_application_recording_manager),
    websocket_manager: ConnectionManager = Depends(get_websocket_manager),
    logging_service: LoggingService = Depends(get_logging_service),
) -> dict[str, str]:
    """Manually start a recording for an active stream"""
    try:
        # Get streamer info for notifications
        streamer_name = await run_in_thread_pool(
            _streamer_name_snapshot, session_factory, streamer_id
        )

        # Log force start attempt
        await run_in_thread_pool(
            logging_service.log_recording_activity,
            "FORCE_START_REQUEST",
            f"Streamer {streamer_id}",
            "Manual force start requested via API",
        )

        result = await recording_manager.force_start_recording(streamer_id)
        if result:
            await run_in_thread_pool(
                logging_service.log_recording_activity,
                "FORCE_START_SUCCESS",
                f"Streamer {streamer_id}",
                "Force recording started successfully",
            )

            # Send success toast notification
            await websocket_manager.send_force_recording_feedback(
                success=True,
                streamer_name=streamer_name,
                message="Recording started successfully!",
            )

            return {"status": "success", "message": "Recording started successfully"}
        else:
            # Provide more helpful error message
            logger.error(
                f"Failed to force start recording for streamer {streamer_id}. This could be because:"
            )
            logger.error("1. The streamer is actually offline")
            logger.error("2. Streamlink cannot connect to the stream")
            logger.error("3. There are network connectivity issues")
            logger.error("4. The stream URL is not accessible")

            await run_in_thread_pool(
                logging_service.log_recording_activity,
                "FORCE_START_FAILED",
                f"Streamer {streamer_id}",
                "Force start failed - streamer may be offline or stream inaccessible",
                "warning",
            )

            # Send error toast notification
            await websocket_manager.send_force_recording_feedback(
                success=False,
                streamer_name=streamer_name,
                message="Failed to start recording. Streamer may be offline or stream not accessible.",
            )

            raise HTTPException(
                status_code=400,
                detail="Failed to start recording. The streamer may be offline, or the stream may not be accessible. Check the logs for more details.",
            )
    except HTTPException:
        # Re-raise HTTP exceptions without modification
        raise
    except Exception as e:
        await run_in_thread_pool(
            logging_service.log_recording_error,
            streamer_id,
            f"Streamer {streamer_id}",
            "FORCE_START_ERROR",
            str(e),
        )
        logger.error(f"Error force starting recording: {e}", exc_info=True)

        # Send error toast notification for unexpected errors
        try:
            streamer_name = await run_in_thread_pool(
                _streamer_name_snapshot, session_factory, streamer_id
            )

            await websocket_manager.send_force_recording_feedback(
                success=False,
                streamer_name=streamer_name,
                message="An internal error occurred",
            )
        except Exception as notification_error:
            logger.error(f"Failed to send error notification: {notification_error}")

        raise HTTPException(status_code=500, detail="Internal server error")


@router.post(
    "/cleanup/{streamer_id}",
    response_model=None,
    dependencies=[Depends(require_scopes("recording:write"))],
)
async def cleanup_old_recordings(
    streamer_id: int,
    retention_service: CleanupService = Depends(get_retention_service),
    logging_service: LoggingService = Depends(get_logging_service),
) -> dict[str, str | int | list[str]]:
    """Manually clean up old recordings for a streamer"""
    try:
        # Log cleanup request
        await run_in_thread_pool(
            logging_service.log_recording_activity,
            "CLEANUP_REQUEST",
            f"Streamer {streamer_id}",
            "Manual cleanup requested via API",
        )

        deleted_count, deleted_paths = await retention_service.cleanup_old_recordings(
            streamer_id
        )

        # Log cleanup results
        if deleted_count > 0:
            await run_in_thread_pool(
                logging_service.log_file_operation,
                "CLEANUP",
                f"{deleted_count} files",
                True,
                f"Deleted {deleted_count} old recordings",
            )
        else:
            await run_in_thread_pool(
                logging_service.log_recording_activity,
                "CLEANUP_NO_FILES",
                f"Streamer {streamer_id}",
                "No files found to clean up",
            )

        return {
            "status": "success",
            "message": f"Cleaned up {deleted_count} recordings",
            "deleted_count": deleted_count,
            "deleted_paths": deleted_paths,
        }
    except InvalidRetentionPolicy as error:
        raise HTTPException(status_code=409, detail=str(error)) from error
    except Exception as e:
        await run_in_thread_pool(
            logging_service.log_recording_error,
            streamer_id,
            f"Streamer {streamer_id}",
            "CLEANUP_ERROR",
            str(e),
        )
        logger.error(f"Error cleaning up recordings: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Internal server error")


@router.post(
    "/cleanup/{streamer_id}/custom",
    response_model=Dict,
    dependencies=[Depends(require_scopes("recording:write"))],
)
async def run_custom_cleanup(
    streamer_id: int,
    policy: CleanupPolicySchema,
    retention_service: CleanupService = Depends(get_retention_service),
) -> dict[str, str | int | list[str]]:
    """Run a custom cleanup with specified policy"""
    try:
        # Convert pydantic model to dict
        policy_dict = policy.model_dump(mode="json", exclude_unset=True)

        deleted_count, deleted_paths = await retention_service.cleanup_old_recordings(
            streamer_id, custom_policy=policy_dict
        )

        return {
            "status": "success",
            "message": f"Cleaned up {deleted_count} recordings using custom policy",
            "deleted_count": deleted_count,
            "deleted_paths": deleted_paths,
        }
    except Exception as e:
        logger.error(f"Error running custom cleanup: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Internal server error")


@router.post(
    "/cleanup/{streamer_id}/preview",
    dependencies=[Depends(require_scopes("recording:write"))],
)
async def preview_cleanup(
    streamer_id: Annotated[int, Path(gt=0, le=2**31 - 1)],
    request: CleanupPreviewRequest,
    retention_service: CleanupService = Depends(get_retention_service),
) -> CleanupPreviewResponse:
    """Preview the recordings selected for cleanup without changing anything."""
    try:
        preview = await retention_service.preview_cleanup(streamer_id, request.policy)
    except InvalidRetentionPolicy as error:
        raise HTTPException(status_code=409, detail=str(error)) from error
    except Exception as error:
        logger.exception("Error previewing cleanup for streamer %s", streamer_id)
        raise HTTPException(
            status_code=500, detail="Could not preview cleanup"
        ) from error
    if preview is None:
        raise HTTPException(status_code=404, detail="Streamer not found")
    return preview


@router.get("/storage/{streamer_id}", response_model=StorageUsageSchema)
async def get_storage_usage(
    streamer_id: int, retention_service: CleanupService = Depends(get_retention_service)
) -> dict[str, object]:
    """Get storage usage information for a streamer"""
    try:
        usage = await retention_service.get_storage_usage(streamer_id)
        return usage
    except Exception as e:
        logger.error(f"Error getting storage usage: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Internal server error")


@router.post(
    "/streamers/{streamer_id}/cleanup-policy",
    response_model=Dict,
    dependencies=[Depends(require_scopes("recording:write"))],
)
def update_streamer_cleanup_policy(
    streamer_id: int, request_data: dict[str, object], db: Session = Depends(get_db)
) -> dict[str, str]:
    """Update cleanup policy for a specific streamer"""
    try:
        raw_policy = request_data.get("cleanup_policy")
        policy = (
            CleanupPolicySchema.model_validate(raw_policy)
            if raw_policy is not None
            else None
        )
        # Check if the streamer exists
        streamer = db.query(Streamer).filter(Streamer.id == streamer_id).first()
        if not streamer:
            raise HTTPException(
                status_code=404, detail=f"Streamer with ID {streamer_id} not found"
            )

        # Get or create streamer recording settings
        streamer_settings = (
            db.query(StreamerRecordingSettings)
            .filter(StreamerRecordingSettings.streamer_id == streamer_id)
            .first()
        )

        if not streamer_settings:
            streamer_settings = StreamerRecordingSettings(streamer_id=streamer_id)
            db.add(streamer_settings)

        # Handle the use_global_cleanup_policy flag
        use_global = request_data.get("use_global_cleanup_policy", False)
        # Preserve legacy raw-value validation by the SQLAlchemy Boolean binder.
        setattr(streamer_settings, "use_global_cleanup_policy", use_global)

        if use_global:
            # Clear custom policy when using global
            streamer_settings.cleanup_policy = None
        elif policy is not None:
            streamer_settings.cleanup_policy = policy.model_dump_json()

        db.commit()

        return {"status": "success", "message": "Cleanup policy updated successfully"}
    except ValidationError as error:
        raise HTTPException(
            status_code=422,
            detail=error.errors(
                include_context=False, include_url=False, include_input=False
            ),
        ) from error
    except HTTPException:
        raise
    except Exception as e:
        db.rollback()
        logger.error(f"Error updating streamer cleanup policy: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Internal server error")


@router.get("/filename-presets", response_model=None)
async def get_filename_presets() -> dict[str, str | list[dict[str, str]]]:
    """Get all available filename presets"""
    try:
        # Convert the backend dictionary format to frontend array format
        presets = []
        for key, template in FILENAME_PRESETS.items():
            presets.append(
                {
                    "value": key,
                    "label": key.replace("_", " ").title(),
                    "description": template,
                }
            )

        return {"status": "success", "data": presets}
    except Exception as e:
        logger.error(f"Error getting filename presets: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Internal server error")
