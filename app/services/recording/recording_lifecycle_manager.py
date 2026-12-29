"""
RecordingLifecycleManager - Recording start/stop lifecycle management

Extracted from recording_service.py ULTRA-BOSS (1084 lines)
Handles recording start, stop, monitoring, and lifecycle events.
"""

import logging
import asyncio
import tempfile
from collections.abc import Sequence
from app.utils.media_process import media_process
from typing import TYPE_CHECKING, Dict, Any, Optional, TypedDict, Unpack
import re
from datetime import datetime, timezone
from pathlib import Path
from app.config.constants import ASYNC_DELAYS
from app.utils.path_utils import generate_filename, update_episode_number
from app.utils.async_db_utils import run_in_thread_pool
from app.services.api.twitch_api import TwitchAPIService, twitch_api
from app.services.recording.recording_values import SEGMENT_PUBLICATION_FAILED
from app.services.recording.process_manager import StartupCompletion
from app.services.system.supervisor import TaskSupervisor

if TYPE_CHECKING:
    from app.services.background_queue_service import BackgroundQueueService
    from app.services.recording.config_manager import ConfigManager
    from app.services.recording.process_manager import ProcessManager
    from app.services.recording.recording_database_service import (
        RecordingDatabaseService,
        NewStream,
    )
    from app.services.recording.recording_websocket_service import (
        RecordingWebSocketService,
    )
    from app.services.recording.recording_state_manager import RecordingStateManager
    from app.services.recording.recording_logger import RecordingLogger
    from app.services.recording.recording_values import (
        RecordingStream,
        StreamerIdentity,
    )

    class RecordingStartOptions(TypedDict, total=False):
        resume_recording_id: int
        quality: str | None
        resume_segments_dir: str | None
        recovery_generation: int | None
        title: str | None
        category_name: str | None
        forced: bool

    class NewLiveStream(NewStream):
        is_live: bool


app_cache: "SimpleCache | DummyCache"

try:
    from app.utils.cache import SimpleCache, app_cache
except ImportError:
    # Fallback if cache module is not available
    class DummyCache:
        def delete(self, key: str) -> None:
            pass

        def get(self, key: str) -> None:
            return None

        def set(self, key: str, value: object, ttl: int | None = None) -> None:
            pass

    app_cache = DummyCache()

# Import background queue service at module level to avoid repeated imports
background_queue_service: "BackgroundQueueService | None"
try:
    from app.services.background_queue_service import background_queue_service
except ImportError:
    background_queue_service = None

logger = logging.getLogger("streamvault")

# Constants for recording progress tracking


class RecordingLifecycleManager:
    """Manages recording lifecycle events and monitoring"""

    # Constants for segment file patterns
    SEGMENT_FILE_PATTERN = "*_part*.ts"
    SEGMENT_DIR_SUFFIX = "_segments"
    SEGMENT_PART_IDENTIFIER = "_part"

    # Supported video extensions for filename cleanup
    SUPPORTED_VIDEO_EXTENSIONS = [
        ".mp4",
        ".ts",
        ".mkv",
        ".avi",
        ".mov",
        ".wmv",
        ".flv",
        ".webm",
    ]

    def __init__(
        self,
        config_manager: "ConfigManager | None" = None,
        process_manager: "ProcessManager | None" = None,
        database_service: "RecordingDatabaseService | None" = None,
        websocket_service: "RecordingWebSocketService | None" = None,
        state_manager: "RecordingStateManager | None" = None,
        recording_logger: "RecordingLogger | None" = None,
        status_cache: "SimpleCache | None" = None,
        twitch_api_service: TwitchAPIService | None = None,
        queue_service: "BackgroundQueueService | None" = None,
    ):
        self.config_manager = config_manager
        self.process_manager = process_manager
        self.database_service = database_service
        self.websocket_service = websocket_service
        self.state_manager = state_manager
        self.recording_logger = recording_logger
        self._status_cache = status_cache if status_cache is not None else app_cache
        self._twitch_api_service = twitch_api_service
        self._queue_service = queue_service

        # Shutdown management
        self._shutdown_event = asyncio.Event()
        self._is_shutting_down = False
        self._starting_recordings: dict[int, StartupCompletion] = {}

        # Ensure post-processing only gets scheduled once per recording
        self._postprocessing_scheduled: set[int] = set()
        self._postprocessing_supervisor = TaskSupervisor("recording-postprocessing")

    @property
    def queue_service(self) -> "BackgroundQueueService | None":
        return (
            self._queue_service
            if self._queue_service is not None
            else background_queue_service
        )

    async def start_recording(
        self,
        stream_id: int,
        streamer_id: int,
        **kwargs: Unpack["RecordingStartOptions"],
    ) -> Optional[int]:
        """Start a new recording"""
        startup_completion = None
        recording_id = None
        try:
            logger.info(
                f"🎬 LIFECYCLE_START: stream_id={stream_id}, streamer_id={streamer_id}"
            )

            # SECURITY FIX: Always derive the correct streamer_id from the stream to prevent mismatches
            assert self.database_service is not None
            stream = await self.database_service.get_stream_by_id(stream_id)
            if not stream:
                logger.error(f"🎬 NO_STREAM: stream_id={stream_id}")
                return None

            # Use authoritative streamer_id from the stream, not the parameter
            authoritative_streamer_id = stream.streamer_id
            if authoritative_streamer_id != streamer_id:
                logger.warning(
                    f"🚨 PARAMETER_MISMATCH_CORRECTED: Provided streamer_id={streamer_id} != stream.streamer_id={authoritative_streamer_id}. Using authoritative value."
                )

            # Use the authoritative streamer_id from here on
            streamer_id = authoritative_streamer_id

            if self._is_shutting_down:
                logger.warning(
                    "🎬 SHUTDOWN_BLOCK: Cannot start recording during shutdown"
                )
                return None

            # DUPLICATE PREVENTION: Check if streamer already has an active recording
            assert self.state_manager is not None
            # Note: This check allows 24h segment logic to work because segments use stop_recording() + start_recording()
            # The old recording is removed from active_recordings before the new segment starts
            active_recordings = self.state_manager.get_active_recordings()
            existing_recording = next(
                (
                    rec_id
                    for rec_id, rec_data in active_recordings.items()
                    if rec_data.get("streamer_id") == streamer_id
                ),
                None,
            )
            if (
                existing_recording is not None
                and existing_recording == kwargs.get("resume_recording_id")
                and not await self.database_service.has_capture_owner(
                    existing_recording
                )
                and self.process_manager is not None
                and await self.process_manager.is_capture_running(stream_id) is False
            ):
                self.state_manager.remove_active_recording(existing_recording)
                existing_recording = None
            if existing_recording:
                # STALE RECORDING RECOVERY: Check if the "active" recording actually has a running process.
                # If not, it's a ghost recording (e.g., from a DB outage or handler timeout) - clean it up.
                is_process_running = await self._check_recording_process(
                    existing_recording
                )
                if not is_process_running:
                    stale_data = self.state_manager.get_active_recording(
                        existing_recording
                    )
                    logger.warning(
                        f"🧹 STALE_RECORDING_CLEANUP: Recording {existing_recording} for streamer {streamer_id} "
                        f"has no running process. Cleaning up ghost recording to unblock new recording."
                    )
                    self.state_manager.remove_active_recording(existing_recording)
                    try:
                        await self.database_service.mark_recording_failed(
                            existing_recording,
                            "Stale recording cleaned up: no running process found",
                        )
                    except Exception as cleanup_err:
                        logger.error(
                            f"Failed to mark stale recording {existing_recording} as failed: {cleanup_err}"
                        )
                    self._status_cache.delete("active_recordings")

                    # Trigger post-processing for the stale recording if a file exists on disk
                    stale_file = stale_data.get("file_path") if stale_data else None
                    if stale_file and Path(stale_file).exists():
                        logger.info(
                            f"🔄 STALE_POST_PROCESSING: Triggering post-processing for stale recording "
                            f"{existing_recording} (file exists: {stale_file})"
                        )
                        try:
                            await self._schedule_post_processing_once(
                                existing_recording
                            )
                        except Exception as pp_err:
                            logger.error(
                                f"Failed to trigger post-processing for stale recording {existing_recording}: {pp_err}"
                            )
                    # Continue to start the new recording
                else:
                    logger.warning(
                        f"🎬 DUPLICATE_BLOCK: Cannot start recording for streamer {streamer_id} - "
                        f"already has active recording {existing_recording}"
                    )
                    return None

            resume_recording_id = kwargs.get("resume_recording_id")
            if resume_recording_id is not None:
                recording = await self.database_service.get_recording_by_id(
                    resume_recording_id
                )
                if (
                    recording is None
                    or recording.stream_id != stream_id
                    or not (
                        recording.status == "recording"
                        or (
                            recording.status == "failed"
                            and recording.error_message
                            == "Failed to start recording process"
                        )
                    )
                    or not recording.path
                    or await self.database_service.has_capture_owner(
                        resume_recording_id
                    )
                ):
                    return None
                file_path = recording.path
                recording = await self.database_service.create_recording(
                    stream_id, file_path, resume_recording_id=resume_recording_id
                )
            else:
                file_path = await self._generate_recording_path(streamer_id, stream_id)
                recording = await self.database_service.create_recording(
                    stream_id=stream_id, file_path=file_path
                )

            if not recording:
                logger.error("Failed to create recording in database")
                return None

            recording_id = recording.id

            # Resolve once so tracking, logging and the child use the same policy.
            if self.config_manager:
                self.config_manager.invalidate_cache()
            quality = kwargs.get("quality") or (
                await run_in_thread_pool(
                    self.config_manager.get_quality_setting, streamer_id
                )
                if self.config_manager
                else "best"
            )

            # Add to active recordings
            assert quality is not None
            recording_data = {
                "file_path": file_path,
                "streamer_id": streamer_id,
                "stream_id": stream_id,
                **kwargs,
                "quality": quality,
            }
            startup_completion = StartupCompletion()
            self._starting_recordings[recording_id] = startup_completion
            self.state_manager.add_active_recording(recording_id, recording_data)

            # Get streamer name for logging
            streamer = await self.database_service.get_streamer_by_id(streamer_id)
            streamer_name = streamer.username if streamer else f"streamer_{streamer_id}"

            resume_segments_dir = kwargs.get("resume_segments_dir")
            recovery_generation = kwargs.get("recovery_generation")

            # Log recording start to dedicated file
            if hasattr(self, "recording_logger") and self.recording_logger is not None:
                await run_in_thread_pool(
                    self.recording_logger.log_recording_start,
                    streamer_id=streamer_id,
                    streamer_name=streamer_name,
                    quality=quality,
                    output_path=file_path,
                )

            # Start recording process (with optional resume_segments_dir for app restart recovery)
            success = await self._start_recording_process(
                recording_id,
                file_path,
                streamer_id,
                resume_segments_dir=resume_segments_dir,
                recovery_generation=recovery_generation,
                quality=quality,
            )

            if self._is_shutting_down and startup_completion.accepted:
                return None
            if success:
                # Invalidate active recordings cache
                self._status_cache.delete("active_recordings")

                # Send WebSocket notification
                if self.websocket_service:
                    await self.websocket_service.send_recording_started(
                        recording_id=recording_id,
                        streamer_id=streamer_id,
                        stream_id=stream_id,
                        file_path=file_path,
                    )

                if self._is_shutting_down and startup_completion.accepted:
                    return None
                logger.info(f"Successfully started recording {recording_id}")
                return recording_id
            else:
                # Clean up on failure
                await self._cleanup_failed_recording(recording_id)
                return None

        except Exception as e:
            logger.error(f"Failed to start recording for stream {stream_id}: {e}")
            return None
        finally:
            if startup_completion is not None and recording_id is not None:
                if not startup_completion.accepted:
                    self._starting_recordings.pop(recording_id, None)
                elif not self._is_shutting_down:
                    startup_completion.ready.set()

    async def stop_recording(self, recording_id: int, reason: str = "manual") -> bool:
        """Stop an active recording"""
        startup_completion = self._starting_recordings.get(recording_id)
        if startup_completion is not None and startup_completion.accepted:
            # Do not cancel the natural monitor or persist "stopped" over it.
            return False
        success = False
        status_persisted = False
        recording_data = None
        try:
            assert self.state_manager is not None
            recording_data = self.state_manager.get_active_recording(recording_id)
            if not recording_data:
                # After restart, only a positively ownerless capture may finish its DB stop.
                assert self.database_service is not None
                recording = await self.database_service.get_recording_by_id(
                    recording_id
                )
                if (
                    recording is None
                    or recording.status != "recording"
                    or recording.stream is None
                    or self.process_manager is None
                    or await self.database_service.has_capture_owner(recording_id)
                ):
                    return False
                local = (await self.process_manager.capture_process_snapshot()).get(
                    f"stream_{recording.stream_id}"
                )
                if local is not None and not local.exited:
                    return False
                self.state_manager.add_active_recording(
                    recording_id,
                    {
                        "stream_id": recording.stream_id,
                        "streamer_id": recording.stream.streamer_id,
                        "file_path": recording.path,
                        "stop_confirmed": True,
                    },
                )
                recording_data = self.state_manager.get_active_recording(recording_id)
                assert recording_data is not None

            logger.info(f"Stopping recording {recording_id}, reason: {reason}")

            # A DB retry must not terminate a replacement capture for the same stream.
            success = bool(recording_data.get("stop_confirmed"))
            if not success:
                success = await self._stop_recording_process(recording_id)
                if success:
                    recording_data["stop_confirmed"] = True
            if not success:
                # A reaped capture with unpublished segments is now owned by
                # media recovery, not by the active-capture stop retry.
                assert self.database_service is not None
                recording = await self.database_service.get_recording_by_id(
                    recording_id
                )
                if (
                    getattr(recording, "failure_reason", None)
                    == SEGMENT_PUBLICATION_FAILED
                ):
                    await self._handle_recording_completion(recording_id)
                    self._status_cache.delete("active_recordings")
                return False

            # Log recording stop to dedicated file
            if hasattr(self, "recording_logger") and self.recording_logger is not None:
                try:
                    # Get recording info for logging
                    assert self.database_service is not None
                    recording = await self.database_service.get_recording_by_id(
                        recording_id
                    )
                    if recording:
                        streamer = await self.database_service.get_streamer_by_id(
                            recording_data["streamer_id"]
                        )
                        streamer_name = (
                            streamer.username
                            if streamer
                            else f"streamer_{recording_data['streamer_id']}"
                        )

                        # Calculate duration if possible
                        duration = 0
                        if hasattr(recording, "created_at") and recording.created_at:
                            from datetime import datetime, timezone

                            created_at = recording.created_at
                            if created_at.tzinfo is None:
                                created_at = created_at.replace(tzinfo=timezone.utc)
                            duration = int(
                                (
                                    datetime.now(timezone.utc) - created_at
                                ).total_seconds()
                            )

                        await run_in_thread_pool(
                            self.recording_logger.log_recording_stop,
                            streamer_id=recording_data["streamer_id"],
                            streamer_name=streamer_name,
                            duration=duration,
                            output_path=recording_data["file_path"],
                            reason=reason,
                        )
                except Exception as log_error:
                    logger.debug(f"Could not log recording stop: {log_error}")

            # A stopped child with an uncommitted status is still retryable.
            try:
                assert self.database_service is not None
                await self.database_service.update_recording_status(
                    recording_id=recording_id,
                    status="stopped",
                )
                status_persisted = True
            except Exception as db_err:
                logger.error(
                    f"Failed to update recording {recording_id} status in DB: {db_err}"
                )
                return False

            # Trigger database event for orphaned recovery
            try:
                from app.services.recording.database_event_orphaned_recovery import (
                    on_recording_status_changed,
                )

                await on_recording_status_changed(
                    recording_id, "active", "stopped" if success else "failed"
                )
            except Exception as e:
                logger.debug(
                    f"Could not trigger database event for orphaned recovery: {e}"
                )

            # Send WebSocket notification
            if self.websocket_service:
                try:
                    await self.websocket_service.send_recording_status_update(
                        recording_id=recording_id,
                        status="stopped" if success else "failed",
                        additional_data={"reason": reason},
                    )
                except Exception:
                    pass

            return success

        except Exception as e:
            logger.error(f"Failed to stop recording {recording_id}: {e}")
            return False
        finally:
            confirmation_cancelled = False
            # Cancellation drains the owned DB worker, which may already have committed.
            if success and not status_persisted and self.database_service is not None:
                confirmation = asyncio.create_task(
                    self.database_service.get_recording_by_id(recording_id)
                )
                try:
                    while not confirmation.done():
                        try:
                            await asyncio.shield(confirmation)
                        except asyncio.CancelledError:
                            confirmation_cancelled = True
                    persisted = confirmation.result()
                    status_persisted = (
                        persisted is not None and persisted.status == "stopped"
                    )
                except Exception as error:
                    logger.error(
                        "Could not confirm recording %s stop commit: %s",
                        recording_id,
                        error,
                    )
            # Unknown/live stops and incomplete status writes must remain retryable.
            # ProcessManager treats a positively absent/dead child as a successful stop.
            if recording_data is not None and status_persisted:
                assert self.state_manager is not None
                self.state_manager.remove_active_recording(recording_id)
                self._status_cache.delete("active_recordings")

                # Trigger post-processing for automatic stops (stream ended).
                # This MUST be in the finally block so it runs even when the EventSub
                # handler's 5s timeout cancels this coroutine via CancelledError.
                # _schedule_post_processing_once is idempotent and uses create_task (fire-and-forget).
                if reason == "automatic":
                    try:
                        logger.info(
                            f"🎬 TRIGGERING_POST_PROCESSING: recording_id={recording_id}"
                        )
                        await self._schedule_post_processing_once(recording_id)
                    except Exception as pp_err:
                        logger.error(
                            f"Failed to trigger post-processing for recording {recording_id}: {pp_err}"
                        )
            if confirmation_cancelled:
                raise asyncio.CancelledError

    async def force_start_recording(self, streamer_id: int) -> Optional[int]:
        """Force start recording for a live streamer"""
        try:
            assert self.database_service is not None
            logger.info(f"Force starting recording for streamer {streamer_id}")

            # Get streamer info from Twitch
            streamer_data = await self.database_service.get_streamer_by_id(streamer_id)
            if not streamer_data:
                logger.error(f"Streamer {streamer_id} not found")
                return None

            # Check if streamer is live via Twitch API
            twitch_id = streamer_data.twitch_id
            api = (
                self._twitch_api_service
                if self._twitch_api_service is not None
                else twitch_api
            )
            streams = await api.get_streams(user_ids=[twitch_id])

            if not streams:
                logger.warning(f"Streamer {streamer_id} is not live on Twitch")
                return None

            stream_info = streams[0]

            # Create or get stream record
            stream = await self._get_or_create_stream(streamer_id, stream_info)
            if not stream:
                logger.error("Failed to create stream record")
                return None

            # CRITICAL FIX: Create StreamEvents for force-started recordings
            # Even if stream already exists, we need initial events for category timeline
            try:
                await self.database_service.ensure_initial_stream_events(
                    stream.id,
                    title=stream_info.get("title"),
                    category_name=stream_info.get("game_name"),
                    language=stream_info.get("language", "en"),
                )

            except Exception as event_error:
                logger.error(
                    f"Failed to create StreamEvents for stream {stream.id}: {event_error}"
                )

            # Start the recording
            recording_id = await self.start_recording(
                stream_id=stream.id,
                streamer_id=streamer_id,
                title=stream_info.get("title"),
                category_name=stream_info.get("game_name"),
                forced=True,
            )

            if recording_id:
                logger.info(
                    f"Successfully force started recording {recording_id} for streamer {streamer_id}"
                )

            return recording_id

        except Exception as e:
            logger.error(
                f"Failed to force start recording for streamer {streamer_id}: {e}"
            )
            return None

    async def monitor_and_process_recording(self, recording_id: int) -> None:
        """Monitor recording process and handle completion"""
        try:
            assert self.state_manager is not None
            logger.info(f"Starting monitoring for recording {recording_id}")

            # Start monitoring task
            monitor_task = asyncio.create_task(
                self._monitor_recording_task(recording_id)
            )

            # Track the task
            self.state_manager.add_recording_task(recording_id, monitor_task)

            # Wait for completion
            await monitor_task

        except asyncio.CancelledError:
            logger.info(f"Recording {recording_id} monitoring cancelled")
        except Exception as e:
            logger.error(f"Error monitoring recording {recording_id}: {e}")
        finally:
            # Clean up task
            assert self.state_manager is not None
            self.state_manager.remove_recording_task(recording_id)
            if not self._is_shutting_down:
                self._starting_recordings.pop(recording_id, None)

    async def _monitor_recording_task(self, recording_id: int) -> None:
        """Internal monitoring task for recording"""
        try:
            assert self.state_manager is not None
            while not self._is_shutting_down:
                recording_data = self.state_manager.get_active_recording(recording_id)
                if not recording_data:
                    logger.info(
                        f"Recording {recording_id} no longer active, stopping monitoring"
                    )
                    break

                # Check if process is still running
                is_running = await self._check_recording_process(recording_id)
                if not is_running:
                    logger.info(f"Recording {recording_id} process finished")
                    await self._handle_recording_completion(recording_id)
                    break

                # Update progress if available
                await self._update_recording_progress(recording_id)

                # Sleep before next check
                await asyncio.sleep(ASYNC_DELAYS.RECORDING_MONITOR_INTERVAL)

        except Exception as e:
            logger.error(f"Error in recording monitoring task {recording_id}: {e}")
            await self._handle_recording_error(recording_id, str(e))

    async def _start_recording_process(
        self,
        recording_id: int,
        file_path: str,
        streamer_id: int,
        resume_segments_dir: Optional[str] = None,
        recovery_generation: Optional[int] = None,
        quality: str = "best",
    ) -> bool:
        """Start the actual recording process

        Args:
            recording_id: ID of the recording entry
            file_path: Path where the recording should be saved
            streamer_id: ID of the streamer
            resume_segments_dir: Existing segments directory to resume into (for app restart recovery)
        """
        try:
            logger.info(
                f"🎬 LIFECYCLE_START_PROCESS: recording_id={recording_id}, file_path={file_path}"
            )
            if resume_segments_dir:
                logger.info(
                    f"🔄 RESUME_MODE: Using existing segments directory: {resume_segments_dir}"
                )

            if not self.process_manager:
                logger.error("🎬 NO_PROCESS_MANAGER: Process manager not available")
                return False

            # Get the Stream object from the recording to use the new API properly
            assert self.database_service is not None
            recording = await self.database_service.get_recording_by_id(recording_id)
            if not recording:
                logger.error(f"🎬 NO_RECORDING: Recording {recording_id} not found")
                return False

            stream = await self.database_service.get_stream_by_id(recording.stream_id)
            if not stream:
                logger.error(
                    f"🎬 NO_STREAM: Stream {recording.stream_id} not found for recording {recording_id}"
                )
                return False

            logger.info(
                f"🎬 CALLING_NEW_API: stream_id={stream.id}, output_path={file_path}"
            )

            # Use the new ProcessManager API with proper parameters
            startup_completion = self._starting_recordings.get(recording_id)
            process = await self.process_manager.start_recording_process(
                stream=stream,
                output_path=file_path,
                quality=quality,
                recording_id=recording_id,
                resume_segments_dir=resume_segments_dir,
                recovery_generation=recovery_generation,
                startup_completion=startup_completion,
            )

            if (
                self._is_shutting_down
                and startup_completion is not None
                and startup_completion.accepted
            ):
                return False
            success = process is not None

            if success:
                # Register recording as external task in background queue for monitoring
                try:
                    if self.queue_service:
                        task_payload = {
                            "recording_id": recording_id,
                            "streamer_id": streamer_id,
                            "streamer_name": stream.streamer.username
                            if stream.streamer
                            else "Unknown",
                            "stream_id": stream.id,
                            "file_path": file_path,
                        }
                        self.queue_service.add_external_task(
                            f"recording_{recording_id}", "recording", task_payload
                        )
                        logger.debug(
                            f"Registered recording {recording_id} as external task"
                        )
                except Exception as e:
                    logger.warning(
                        f"Failed to register recording {recording_id} as external task: {e}"
                    )

                # Start monitoring task
                monitor_task = asyncio.create_task(
                    self.monitor_and_process_recording(recording_id)
                )
                assert self.state_manager is not None
                self.state_manager.add_recording_task(recording_id, monitor_task)

            return success

        except Exception as e:
            logger.error(f"Failed to start recording process {recording_id}: {e}")
            return False

    async def _stop_recording_process(self, recording_id: int) -> bool:
        """Stop the recording process"""
        try:
            logger.info(f"🎬 LIFECYCLE_STOP_PROCESS: recording_id={recording_id}")

            if not self.process_manager:
                logger.warning("🎬 NO_PROCESS_MANAGER: Process manager not available")
                return False

            # Cancel monitoring task
            assert self.state_manager is not None
            self.state_manager.cancel_recording_task(recording_id)

            # Get recording to find stream ID
            assert self.database_service is not None
            recording = await self.database_service.get_recording_by_id(recording_id)
            if not recording:
                logger.error(
                    f"🎬 NO_RECORDING: Recording {recording_id} not found for stop"
                )
                return False

            # Use new ProcessManager API - process_id format is "stream_{stream_id}"
            process_id = f"stream_{recording.stream_id}"
            logger.info(f"🎬 TERMINATING_PROCESS: process_id={process_id}")

            success = await self.process_manager.terminate_process(
                process_id, recording_id=recording_id
            )
            logger.info(f"🎬 STOP_RESULT: success={success}")

            return success

        except Exception as e:
            logger.error(
                f"🎬 STOP_ERROR: Failed to stop recording process {recording_id}: {e}"
            )
            return False

    @staticmethod
    def _completion_file_size(file_path: str | None) -> int | None:
        if not file_path:
            return None
        try:
            return Path(file_path).stat().st_size
        except FileNotFoundError:
            return None

    async def _handle_recording_completion(self, recording_id: int) -> None:
        """Handle recording completion"""
        completed = False
        recording_data = None
        try:
            assert self.state_manager is not None
            logger.info(f"Handling completion for recording {recording_id}")

            recording_data = self.state_manager.get_active_recording(recording_id)
            if not recording_data:
                logger.warning(f"Recording {recording_id} data not found")
                return

            assert self.database_service is not None
            recording = await self.database_service.get_recording_by_id(recording_id)
            if getattr(recording, "failure_reason", None) == SEGMENT_PUBLICATION_FAILED:
                return
            # The capture actor may have published a collision-safe path. Do
            # not replace it with the original active-recording path.
            already_published = getattr(recording, "status", None) == "completed"
            file_path = (
                recording.path
                if recording and already_published
                else recording_data.get("file_path")
            )
            file_size = await run_in_thread_pool(self._completion_file_size, file_path)
            if file_size is None:
                logger.error(f"Recording file not found: {file_path}")
                try:
                    assert self.database_service is not None
                    await self.database_service.mark_recording_failed(
                        recording_id, "Recording file not found"
                    )
                except Exception as db_err:
                    logger.error(
                        f"Failed to mark recording {recording_id} as failed in DB: {db_err}"
                    )
                return

            # Update database status
            assert file_path is not None
            if not already_published:
                await self.database_service.update_recording_status(
                    recording_id=recording_id, status="completed", path=file_path
                )
            completed = True

            # Send completion notification
            if self.websocket_service:
                await self.websocket_service.send_recording_completed(
                    recording_id=recording_id,
                    file_path=file_path,
                    file_size=file_size,
                    additional_data={"stream_id": recording_data.get("stream_id")},
                )

            logger.info(f"Recording {recording_id} completed successfully")

            # Safety net: if offline event path didn't schedule post-processing, do it here.
            # This avoids scenarios where EventSub misses the offline event.
            try:
                await self._schedule_post_processing_once(recording_id)
            except Exception as sched_err:
                logger.error(
                    f"Failed to schedule post-processing from completion handler for recording {recording_id}: {sched_err}"
                )

        except Exception as e:
            logger.error(f"Error handling recording completion {recording_id}: {e}")
            if not completed and recording_data:
                try:
                    assert self.database_service is not None
                    await self.database_service.mark_recording_failed(
                        recording_id, "Recording completion failed"
                    )
                except Exception as failure:
                    logger.error(
                        "Could not persist recording failure (%s)",
                        type(failure).__name__,
                    )
        finally:
            # CRITICAL: Always remove from active recordings and clean up external tasks,
            # even if DB operations fail. Prevents ghost recordings that block future recordings.
            assert self.state_manager is not None
            self.state_manager.remove_active_recording(recording_id)
            try:
                if self.queue_service and recording_data:
                    task_id = f"recording_{recording_id}"
                    self.queue_service.complete_external_task(
                        task_id, success=completed
                    )
                    if hasattr(self.queue_service, "progress_tracker"):
                        self.queue_service.progress_tracker.remove_external_task(
                            task_id
                        )
                    outcome = "completed" if completed else "failed"
                    logger.info(
                        f"EXTERNAL_TASK_{outcome.upper()}: recording_{recording_id} marked as {outcome}"
                    )
            except Exception as e:
                logger.error(
                    f"❌ EXTERNAL_TASK_ERROR: Failed to complete external task for recording {recording_id}: {e}"
                )

    async def _handle_recording_error(
        self, recording_id: int, error_message: str
    ) -> None:
        """Handle recording error"""
        try:
            logger.error(f"Recording {recording_id} error: {error_message}")

            # Update database
            try:
                assert self.database_service is not None
                await self.database_service.mark_recording_failed(
                    recording_id, error_message
                )
            except Exception as db_err:
                logger.error(
                    f"Failed to mark recording {recording_id} as failed in DB: {db_err}"
                )

            # Send error notification
            if self.websocket_service:
                try:
                    await self.websocket_service.send_recording_error(
                        recording_id=recording_id, error_message=error_message
                    )
                except Exception:
                    pass

        except Exception as e:
            logger.error(f"Error handling recording error {recording_id}: {e}")
        finally:
            # CRITICAL: Always remove from active recordings and clean up external tasks,
            # even if DB operations fail. Prevents ghost recordings that block future recordings.
            assert self.state_manager is not None
            self.state_manager.remove_active_recording(recording_id)
            try:
                if self.queue_service:
                    task_id = f"recording_{recording_id}"
                    self.queue_service.complete_external_task(task_id, success=False)
                    if hasattr(self.queue_service, "progress_tracker"):
                        self.queue_service.progress_tracker.remove_external_task(
                            task_id
                        )
                    logger.info(
                        f"❌ EXTERNAL_TASK_FAILED: recording_{recording_id} marked as failed and removed"
                    )
            except Exception as e:
                logger.error(
                    f"❌ EXTERNAL_TASK_ERROR: Failed to mark external task as failed for recording {recording_id}: {e}"
                )

    async def _generate_recording_path(self, streamer_id: int, stream_id: int) -> str:
        """Generate file path for recording"""
        from app.config.settings import settings

        recordings_dir = (
            self.config_manager.get_recordings_directory()
            if self.config_manager is not None
            else settings.RECORDING_DIRECTORY
        )
        session_factory = getattr(self.config_manager, "_session_factory", None)
        try:
            logger.info(
                f"🎬 GENERATE_PATH: streamer_id={streamer_id}, stream_id={stream_id}"
            )

            # Get streamer and stream info for filename generation
            assert self.database_service is not None
            stream = await self.database_service.get_stream_by_id(stream_id)
            # Always derive streamer from the stream to avoid mismatches
            if not stream:
                logger.error(f"🎬 NO_STREAM: stream_id={stream_id}")
                raise Exception(f"Stream {stream_id} not found")

            # If a mismatched streamer_id was provided, log and correct it
            if stream.streamer_id != streamer_id:
                logger.error(
                    f"🚨 CRITICAL_STREAMER_MISMATCH: provided_streamer_id={streamer_id} does not match stream.streamer_id={stream.streamer_id} for stream_id={stream_id}; using authoritative value from stream"
                )
                logger.error(
                    "🚨 This indicates a serious bug in the event handling or stream creation logic!"
                )

            streamer = await self.database_service.get_streamer_by_id(
                stream.streamer_id
            )

            if not streamer:
                logger.error(f"🎬 NO_STREAMER: streamer_id={streamer_id}")
                raise Exception(f"Streamer {streamer_id} not found")

            # Create stream_data dictionary for generate_filename
            stream_data = {
                "id": stream.id,
                "title": stream.title or "Unknown Stream",
                "category_name": stream.category_name or "Unknown",
                "language": stream.language or "en",
                "started_at": stream.started_at or datetime.now(),
            }

            logger.info(f"🎬 CALLING_GENERATE_FILENAME: streamer={streamer.username}")

            # Use media server structure template (like Plex/Jellyfin) - no extension here!
            template = "Season {year}-{month}/{streamer} - S{year}{month}E{episode:02d} - {title}"

            filename = await generate_filename(
                streamer=streamer,
                stream_data=stream_data,
                template=template,
                session_factory=session_factory,
                recordings_directory=recordings_dir,
            )

            # Try to persist the month-episode number we just used into the Stream
            try:
                # Extract E## from the generated filename pattern SYYYYMME##
                m = re.search(r"S(\d{6})E(\d{2})", filename)
                if m:
                    episode_num = int(m.group(2))
                    # Persist on Stream for later consumers (NFO, APIs)
                    if session_factory is None:
                        await update_episode_number(stream.id, episode_num)
                    else:
                        await update_episode_number(
                            stream.id, episode_num, session_factory=session_factory
                        )
            except Exception:
                logger.exception(
                    "Failed to update episode number for stream %s", stream.id
                )

            # Clean up filename and add .ts extension
            # Remove any existing video extensions from the filename (case-insensitive)
            for ext in self.SUPPORTED_VIDEO_EXTENSIONS:
                if filename.lower().endswith(ext):
                    filename = filename[: -len(ext)]
                    break  # Stop after first match to avoid unnecessary iterations

            # Add .ts extension
            filename += ".ts"

            # Create full path with streamer directory and season structure
            streamer_dir = Path(recordings_dir) / streamer.username
            full_path = str(streamer_dir / filename)

            # Ensure directory exists
            season_dir = (
                streamer_dir / filename.split("/")[0]
            )  # Extract season directory
            await run_in_thread_pool(season_dir.mkdir, parents=True, exist_ok=True)

            logger.info(f"🎬 GENERATED_PATH: {full_path}")
            return full_path

        except Exception as e:
            logger.error(
                f"🎬 GENERATE_PATH_ERROR: Failed to generate recording path: {e}",
                exc_info=True,
            )
            timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
            fallback_path = (
                f"{recordings_dir}/recording_{streamer_id}_{stream_id}_{timestamp}.ts"
            )
            logger.info(f"🎬 FALLBACK_PATH: {fallback_path}")
            return fallback_path

    async def _trigger_post_processing_async(self, recording_id: int) -> None:
        """Trigger post-processing asynchronously to avoid blocking the stream offline handler"""
        try:
            logger.info(f"🎬 POST_PROCESSING_ASYNC_START: recording_id={recording_id}")

            # Add a small delay to ensure the stream offline handler completes first
            await asyncio.sleep(ASYNC_DELAYS.PROCESS_START_GRACE)

            # Call the synchronous post-processing method
            await self._trigger_post_processing(recording_id)

        except Exception as e:
            logger.error(
                f"Error in async post-processing for recording {recording_id}: {e}",
                exc_info=True,
            )

    async def _schedule_post_processing_once(self, recording_id: int) -> None:
        """Schedule post-processing only once per recording (idempotent)."""
        try:
            if recording_id in self._postprocessing_scheduled:
                logger.debug(
                    f"POST_PROCESSING_ALREADY_SCHEDULED: recording_id={recording_id}"
                )
                return
            # Mark as scheduled first to avoid races
            self._postprocessing_scheduled.add(recording_id)
            self._postprocessing_supervisor.create_task(
                f"recording-{recording_id}",
                self._trigger_post_processing_async(recording_id),
            )
        except Exception as e:
            logger.error(
                f"Failed to schedule post-processing once for recording {recording_id}: {e}"
            )

    def _postprocessing_segments(self, segments_dir: str) -> list[Path] | None:
        directory = Path(segments_dir)
        if not directory.exists():
            return None
        return sorted(directory.glob(self.SEGMENT_FILE_PATTERN))

    async def _trigger_post_processing(self, recording_id: int) -> None:
        """Trigger post-processing for a completed recording"""
        try:
            assert self.database_service is not None
            logger.info(f"🎬 POST_PROCESSING_START: recording_id={recording_id}")

            # Get recording info
            recording_data = await self.database_service.get_recording_by_id(
                recording_id
            )
            if not recording_data:
                logger.error(f"Recording {recording_id} not found for post-processing")
                return
            if (
                getattr(recording_data, "failure_reason", None)
                == SEGMENT_PUBLICATION_FAILED
            ):
                return

            # Get stream info
            stream_data = await self.database_service.get_stream_by_id(
                recording_data.stream_id
            )
            if not stream_data:
                logger.error(
                    f"Stream {recording_data.stream_id} not found for post-processing"
                )
                return

            # Get streamer info
            streamer_data = await self.database_service.get_streamer_by_id(
                stream_data.streamer_id
            )
            if not streamer_data:
                logger.error(
                    f"Streamer {stream_data.streamer_id} not found for post-processing"
                )
                return

            # For segmented recordings, find the actual segments
            recording_path = recording_data.path
            if not recording_path:
                logger.error(f"No recording path found for recording {recording_id}")
                return

            # Check if this is a segmented recording
            segments_dir = recording_path.replace(".ts", self.SEGMENT_DIR_SUFFIX)
            segment_files = await run_in_thread_pool(
                self._postprocessing_segments, segments_dir
            )
            if segment_files is not None:
                logger.info(f"🎬 SEGMENTED_RECORDING_DETECTED: {segments_dir}")

                if segment_files:
                    logger.info(f"🎬 FOUND_SEGMENTS: {len(segment_files)} segments")

                    # PRODUCTION FIX: Queue segment concatenation as background task instead of blocking
                    logger.info(
                        f"🎬 QUEUING_SEGMENT_CONCATENATION: {len(segment_files)} files for recording {recording_id}"
                    )

                    # Queue segment concatenation task first
                    await self._queue_segment_concatenation_task(
                        recording_id,
                        stream_data.id,
                        segment_files,
                        recording_path,
                        streamer_data,
                    )
                    return  # Exit here - post-processing will continue after concatenation
                else:
                    logger.warning(f"🎬 NO_SEGMENTS_FOUND: {segments_dir}")
                    return

            # Verify the recording file exists
            file_size = await run_in_thread_pool(
                self._completion_file_size, recording_path
            )
            if file_size is None:
                logger.error(f"🎬 RECORDING_FILE_NOT_FOUND: {recording_path}")
                return

            logger.info(
                f"🎬 RECORDING_FILE_FOUND: {recording_path} ({file_size} bytes)"
            )

            # Import TaskPriority only, background_queue_service already imported at module level
            from app.services.queues.task_progress_tracker import TaskPriority

            background_queue = self.queue_service
            assert background_queue is not None

            # Schedule post-processing tasks with dependencies
            logger.info(
                f"🎬 SCHEDULING_POST_PROCESSING_TASKS: recording_id={recording_id}"
            )

            import os

            mp4_path = recording_path.replace(".ts", ".mp4")
            base_filename = os.path.splitext(os.path.basename(mp4_path))[0]
            output_dir = os.path.dirname(mp4_path)

            # 1. Metadata generation task (run first)
            metadata_task_id = await background_queue.enqueue_task_with_dependencies(
                "metadata_generation",
                {
                    "recording_id": recording_id,
                    "stream_id": stream_data.id,
                    "streamer_id": streamer_data.id,
                    "base_filename": base_filename,
                    "output_dir": output_dir,
                    "video_path": mp4_path,
                    "streamer_name": streamer_data.username,
                    "stream_title": stream_data.title or "Unknown Stream",
                },
                dependencies=[],  # No dependencies - run first
                priority=TaskPriority.HIGH,
            )

            # 2. MP4 remux task (after metadata)
            mp4_remux_task_id = await background_queue.enqueue_task_with_dependencies(
                "mp4_remux",
                {
                    "recording_id": recording_id,
                    "stream_id": stream_data.id,
                    "ts_file_path": recording_path,
                    "mp4_output_path": mp4_path,
                    "streamer_name": streamer_data.username,
                    "stream_title": stream_data.title or "Unknown Stream",
                },
                dependencies=[metadata_task_id],  # Wait for metadata
                priority=TaskPriority.HIGH,
            )

            # 3. Thumbnail generation task (after MP4 remux)
            thumbnail_task_id = await background_queue.enqueue_task_with_dependencies(
                "thumbnail_generation",
                {
                    "recording_id": recording_id,
                    "stream_id": stream_data.id,
                    "mp4_path": mp4_path,
                    "output_dir": output_dir,
                    "streamer_name": streamer_data.username,
                },
                dependencies=[mp4_remux_task_id],  # Wait for MP4 remux
                priority=TaskPriority.NORMAL,
            )

            # 4. Cleanup task (after everything)
            files_to_remove = [recording_path]  # Remove .ts file

            # Also remove segments directory if it exists
            segments_dir = recording_path.replace(".ts", self.SEGMENT_DIR_SUFFIX)
            if await run_in_thread_pool(Path(segments_dir).exists):
                files_to_remove.append(segments_dir)
                logger.info(
                    f"🎬 CLEANUP_SCHEDULED: Will remove segments directory {segments_dir}"
                )

            # Ensure all required fields are present in cleanup payload
            cleanup_payload = {
                "recording_id": recording_id,
                "stream_id": stream_data.id,
                "files_to_remove": files_to_remove,
                "mp4_path": mp4_path,
                "streamer_name": streamer_data.username,
                "intelligent_cleanup": True,
                "max_wait_time": 300,
            }

            logger.info(f"🎬 CLEANUP_PAYLOAD: {cleanup_payload}")

            await background_queue.enqueue_task_with_dependencies(
                "cleanup",
                cleanup_payload,
                dependencies=[thumbnail_task_id],  # Wait for thumbnail generation
                priority=TaskPriority.LOW,
            )

            logger.info(f"🎬 POST_PROCESSING_SCHEDULED: recording_id={recording_id}")

        except Exception as e:
            logger.error(
                f"Error triggering post-processing for recording {recording_id}: {e}",
                exc_info=True,
            )

    async def _queue_segment_concatenation_task(
        self,
        recording_id: int,
        stream_id: int,
        segment_files: Sequence[Path | str],
        recording_path: str,
        streamer_data: "StreamerIdentity",
    ) -> None:
        """Queue segment concatenation as a background task to avoid blocking the stream offline handler"""
        try:
            assert self.database_service is not None
            from app.services.queues.task_progress_tracker import TaskPriority

            # Get stream data to include started_at timestamp
            stream_data = await self.database_service.get_stream_by_id(stream_id)

            # Create concatenation task payload with all required fields for post-processing
            concat_payload = {
                "recording_id": recording_id,
                "segment_files": [str(f) for f in segment_files],
                "output_path": recording_path,
                "streamer_name": streamer_data.username,
                # Real stream id to avoid mixing identifiers
                "stream_id": stream_id,
                # Include started_at for post-processing tasks that need it
                "started_at": stream_data.started_at.isoformat()
                if stream_data and stream_data.started_at
                else None,
            }

            # Enqueue segment concatenation task with high priority
            queue = self.queue_service
            assert queue is not None
            concat_task_id = await queue.enqueue_task(
                task_type="segment_concatenation",
                payload=concat_payload,
                priority=TaskPriority.HIGH,  # High priority for immediate processing
            )

            logger.info(
                f"🎬 SEGMENT_CONCATENATION_QUEUED: task_id={concat_task_id}, recording_id={recording_id}, stream_id={stream_id}"
            )

        except Exception as e:
            logger.error(
                f"Error queuing segment concatenation for recording {recording_id}: {e}",
                exc_info=True,
            )

    async def _concatenate_segments(
        self, segment_files: Sequence[Path | str], recording_id: int
    ) -> Optional[Path]:
        """Concatenate multiple .ts segments into a single file using FFmpeg"""
        concat_file_path: Path | None = None
        try:
            logger.info(
                f"🎬 CONCATENATING_SEGMENTS: {len(segment_files)} files for recording {recording_id}"
            )

            def prepare() -> tuple[Path, Path, Path] | None:
                nonlocal concat_file_path
                first_segment = Path(segment_files[0])
                if not first_segment.exists() or not first_segment.is_file():
                    logger.error(f"🎬 INVALID_SEGMENT_FILE: {first_segment}")
                    return None
                if not isinstance(recording_id, int) or recording_id <= 0:
                    logger.error(f"🎬 INVALID_RECORDING_ID: {recording_id}")
                    return None
                output_path = (
                    first_segment.parent.parent
                    / f"{first_segment.stem.split(self.SEGMENT_PART_IDENTIFIER)[0]}.ts"
                )
                if any(char in str(output_path) for char in [";", "|", "&", "`", "$"]):
                    logger.error(f"🎬 UNSAFE_OUTPUT_PATH: {output_path}")
                    return None
                validated_segments = []
                for segment in segment_files:
                    segment_path = Path(segment)
                    if not segment_path.exists() or not segment_path.is_file():
                        logger.warning(f"🎬 SKIPPING_INVALID_SEGMENT: {segment}")
                        continue
                    if segment_path.suffix != ".ts":
                        logger.warning(f"🎬 SKIPPING_NON_TS_SEGMENT: {segment}")
                        continue
                    validated_segments.append(segment_path)
                if not validated_segments:
                    logger.error("🎬 NO_VALID_SEGMENTS_FOUND")
                    return None
                with tempfile.NamedTemporaryFile(
                    mode="w",
                    encoding="utf-8",
                    prefix=f"concat_list_{recording_id}_",
                    suffix=".txt",
                    dir=first_segment.parent,
                    delete=False,
                ) as file:
                    concat_file_path = Path(file.name)
                    for segment in validated_segments:
                        safe_name = segment.name.replace("'", "'\"'\"'")
                        file.write(f"file '{safe_name}'\n")
                return output_path, first_segment, concat_file_path

            prepared = await run_in_thread_pool(prepare)
            if prepared is None:
                return None
            output_path, first_segment, manifest = prepared

            # Run FFmpeg concatenation with safe arguments
            ffmpeg_cmd = [
                "ffmpeg",
                "-f",
                "concat",
                "-safe",
                "0",
                "-i",
                str(manifest),
                "-c",
                "copy",
                "-y",  # Overwrite output file
                str(output_path),
            ]

            logger.debug(f"🎬 FFMPEG_CONCAT_CMD: {' '.join(ffmpeg_cmd)}")

            # Execute FFmpeg command with timeout and safe environment
            try:
                async with media_process(
                    *ffmpeg_cmd,
                    cwd=str(first_segment.parent),
                    env={"PATH": "/usr/bin:/bin"},
                    launch_timeout=300,
                ) as (process, output):
                    stdout, stderr = await asyncio.wait_for(output.wait(), timeout=600)

            except asyncio.TimeoutError:
                logger.error("🎬 CONCATENATION_TIMEOUT: FFmpeg process timed out")
                return None

            if process.returncode == 0:
                logger.info(f"🎬 CONCATENATION_SUCCESS: {output_path}")

                # Verify output file was created and has reasonable size
                file_size = await run_in_thread_pool(
                    self._completion_file_size, str(output_path)
                )
                if file_size is not None and file_size > 0:
                    return output_path
                else:
                    logger.error(
                        "🎬 CONCATENATION_FAILED: Output file not created or empty"
                    )
                    return None
            else:
                logger.error(
                    f"🎬 CONCATENATION_FAILED: FFmpeg returned {process.returncode}"
                )

                # Safe stderr decoding with error handling
                try:
                    stderr_text = stderr.decode("utf-8", errors="replace")
                except Exception as e:
                    stderr_text = f"Could not decode stderr: {e}"

                logger.error(f"FFmpeg stderr: {stderr_text}")
                return None

        except Exception as e:
            logger.error(
                f"Error concatenating segments for recording {recording_id}: {e}",
                exc_info=True,
            )
            return None
        finally:
            if concat_file_path is not None:
                try:
                    await run_in_thread_pool(concat_file_path.unlink, missing_ok=True)
                except Exception as error:
                    logger.warning(f"Could not remove concat file: {error}")

    # Shutdown methods

    async def graceful_shutdown(self, timeout: int | None = None) -> None:
        """Gracefully shutdown the lifecycle manager

        Args:
            timeout: Optional timeout hint (seconds) for terminating recording processes.
        """
        logger.info("Starting graceful shutdown of recording lifecycle manager")
        deadline = asyncio.get_running_loop().time() + (timeout or 15)

        self._is_shutting_down = True
        self._shutdown_event.set()

        # Stop all active recordings
        assert self.state_manager is not None
        active_recordings = self.state_manager.get_active_recordings()
        for recording_id in active_recordings:
            await self.stop_recording(recording_id, reason="shutdown")

        interrupted_completions = {
            recording_id: startup
            for recording_id, startup in self._starting_recordings.items()
            if startup.accepted
        }
        # Cancel all monitoring tasks
        cancelled_tasks = self.state_manager.cancel_all_tasks()
        if cancelled_tasks:
            logger.info(f"Cancelled {len(cancelled_tasks)} monitoring tasks")

        # Also request ProcessManager to gracefully shutdown subprocesses if available
        try:
            if self.process_manager and hasattr(
                self.process_manager, "graceful_shutdown"
            ):
                await self.process_manager.graceful_shutdown(
                    timeout=max(0.0, deadline - asyncio.get_running_loop().time())
                )
        except Exception as e:
            logger.warning(
                f"ProcessManager graceful shutdown encountered an error: {e}"
            )

        for recording_id, startup in interrupted_completions.items():
            self._starting_recordings.pop(recording_id, None)
            active = self.state_manager.remove_active_recording(recording_id)
            if active is not None and self.queue_service:
                self.queue_service.remove_external_task(f"recording_{recording_id}")
            if not startup.has_upstream_lease and (
                not startup.ready.is_set() or startup.cancelled_before_publication
            ):
                # This writer was reaped at admission. Without a lease, record
                # the interruption only if its completion could not publish.
                assert self.database_service is not None
                try:
                    await self.database_service.update_recording_status(
                        recording_id=recording_id, status="stopped"
                    )
                except Exception:
                    logger.exception(
                        "Could not mark interrupted recording %s stopped", recording_id
                    )

        await self._postprocessing_supervisor.drain_tasks(
            max(0.0, deadline - asyncio.get_running_loop().time())
        )
        await self._postprocessing_supervisor.shutdown()
        logger.info("Recording lifecycle manager shutdown complete")

    def is_shutting_down(self) -> bool:
        """Check if shutting down"""
        return self._is_shutting_down

    async def wait_for_shutdown(self) -> None:
        """Wait for shutdown to complete"""
        await self._shutdown_event.wait()

    # Helper methods

    async def _check_recording_process(self, recording_id: int) -> bool:
        """Check if recording process is still running"""
        try:
            if not self.process_manager:
                return False

            # Get recording to find stream ID
            assert self.database_service is not None
            recording = await self.database_service.get_recording_by_id(recording_id)
            if not recording:
                return False

            # Check if process is active using new API
            process_id = f"stream_{recording.stream_id}"
            is_active = (
                process_id in self.process_manager.active_processes
                or process_id
                in getattr(self.process_manager, "long_stream_processes", {})
            )

            return is_active

        except Exception as e:
            logger.error(f"🎬 CHECK_PROCESS_ERROR: {e}")
            return False

    async def _update_recording_progress(self, recording_id: int) -> None:
        """Update recording progress"""
        try:
            if not self.process_manager:
                return

            if self.queue_service:
                await self.queue_service.heartbeat_recording_task(recording_id)
            progress = await self.process_manager.get_recording_progress(recording_id)
            if progress is not None and isinstance(progress, dict):
                status = progress.get("status")

                # Recordings are indeterminate while running (no known total duration).
                # Only emit a real percent when the recording reaches completion. The
                # frontend renders indeterminate progress when no `progress` key is set
                # on the queue task or active recording entry.
                if status == "completed":
                    progress_percent = 100.0
                else:
                    return

                assert self.state_manager is not None
                self.state_manager.update_active_recording(
                    recording_id, {"progress": progress_percent}
                )

                try:
                    if self.queue_service:
                        self.queue_service.update_external_task_progress(
                            f"recording_{recording_id}", progress_percent
                        )
                except Exception as e:
                    logger.debug(f"Failed to update external task progress: {e}")

                if self.websocket_service:
                    await self.websocket_service.send_recording_progress_update(
                        recording_id=recording_id, progress=progress_percent
                    )
        except Exception as e:
            logger.debug(f"Failed to update progress for recording {recording_id}: {e}")

    async def _cleanup_failed_recording(self, recording_id: int) -> None:
        """Clean up after a failed recording start"""
        try:
            assert self.state_manager is not None
            self.state_manager.remove_active_recording(recording_id)
            assert self.database_service is not None
            await self.database_service.mark_recording_failed(
                recording_id, "Failed to start recording process"
            )

            # Mark external task as failed in background queue
            try:
                if self.queue_service:
                    self.queue_service.complete_external_task(
                        f"recording_{recording_id}", success=False
                    )
                    logger.debug(
                        f"Marked recording {recording_id} as failed in background queue"
                    )
            except Exception as e:
                logger.warning(
                    f"Failed to mark external task as failed for recording {recording_id}: {e}"
                )

        except Exception as e:
            logger.error(f"Error cleaning up failed recording {recording_id}: {e}")

    async def _get_or_create_stream(
        self, streamer_id: int, stream_info: Dict[str, Any]
    ) -> "RecordingStream | None":
        """Get existing stream or create new one with StreamEvents (like EventSub does)"""
        try:
            assert self.database_service is not None
            # Check if stream already exists
            existing_stream = (
                await self.database_service.get_stream_by_twitch_stream_id(
                    stream_info.get("id", "Unknown")
                )
            )

            if existing_stream:
                return existing_stream

            # Create new stream
            stream_data: NewLiveStream = {
                "streamer_id": streamer_id,
                "title": stream_info.get("title", "Unknown Stream"),
                "category_name": stream_info.get("game_name", "Unknown"),
                "language": stream_info.get("language", "en"),
                "started_at": datetime.now(timezone.utc),
                "is_live": True,
                "twitch_stream_id": stream_info.get(
                    "id", "Unknown"
                ),  # Use consistent field name
            }

            stream = await self.database_service.create_stream(stream_data)

            if stream:
                # CRITICAL FIX: Create StreamEvents (like EventSub does in handler_registry.py)
                # This ensures category timeline shows in UI for force-started recordings
                try:
                    await self.database_service.ensure_initial_stream_events(stream.id)

                except Exception as event_error:
                    logger.error(
                        f"Failed to create StreamEvents for stream {stream.id}: {event_error}"
                    )

            return stream

        except Exception as e:
            logger.error(f"Failed to get or create stream: {e}")
            return None
