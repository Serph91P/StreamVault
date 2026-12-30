"""
RecordingOrchestrator - Central coordinator and main entry point

Extracted from recording_service.py ULTRA-BOSS (1084 lines)
Central coordinator that uses all other refactored services for recording operations.
"""

import logging
from collections.abc import Callable
from time import monotonic
from typing import Dict, Any, Optional, List, TYPE_CHECKING, Unpack
from sqlalchemy.orm import Session
from app.config.settings import Settings
from app.utils.cache import SimpleCache
from app.services.system.logging_service import LoggingService
from app.services.background_queue_service import BackgroundQueueService
from app.services.communication.websocket_manager import ConnectionManager
from app.services.core.state_persistence_service import StatePersistenceService
from app.services.api.twitch_api import TwitchAPIService
from app.services.twitch_upstream_coordinator import TwitchUpstreamCoordinator

# websocket_manager will be imported when needed to avoid circular imports
from .recording_database_service import RecordingDatabaseService
from .recording_state_manager import RecordingStateManager
from .recording_websocket_service import RecordingWebSocketService
from .post_processing_coordinator import PostProcessingCoordinator
from .recording_lifecycle_manager import RecordingLifecycleManager

# Import managers (existing focused services)
from app.services.recording.config_manager import ConfigManager
from app.services.recording.process_manager import ProcessManager
from app.services.recording.recording_logger import RecordingLogger
from app.services.recording.notification_manager import NotificationManager
from app.services.recording.stream_info_manager import StreamInfoManager

# ProcessMonitor integration temporarily disabled for stability
process_monitor = None

logger = logging.getLogger("streamvault")

if TYPE_CHECKING:
    from .recording_lifecycle_manager import RecordingStartOptions


class RecordingOrchestrator:
    """Central coordinator for all recording operations"""

    def __init__(
        self,
        db: None = None,
        *,
        settings: Settings | None = None,
        session_factory: Callable[[], Session] | None = None,
        connection_manager: ConnectionManager | None = None,
        queue_service: BackgroundQueueService | None = None,
        logging_service: LoggingService | None = None,
        status_cache: SimpleCache | None = None,
        twitch_api_service: TwitchAPIService | None = None,
    ):
        context = (settings, session_factory, connection_manager, queue_service)
        owned = any(value is not None for value in context)
        if owned and (db is not None or any(value is None for value in context)):
            raise ValueError(
                "Recording application context requires settings, session factory, socket manager and queue, without a borrowed session"
            )
        # Initialize existing managers
        self.config_manager = (
            ConfigManager(session_factory=session_factory, settings=settings)
            if owned
            else ConfigManager()
        )

        # Initialize refactored services first (needed for callback)
        self.database_service = (
            RecordingDatabaseService(session_factory=session_factory)
            if owned
            else RecordingDatabaseService(db)
        )
        self.state_manager = (
            RecordingStateManager.for_application(
                self.config_manager,
                StatePersistenceService(session_factory=session_factory),
            )
            if owned
            else RecordingStateManager(self.config_manager)
        )
        # Import websocket_manager here to avoid circular imports
        if not owned:
            from app.dependencies import websocket_manager

            connection_manager = websocket_manager

        self.websocket_service = RecordingWebSocketService(connection_manager)
        self.post_processing_coordinator = (
            PostProcessingCoordinator(
                self.config_manager,
                self.websocket_service,
                queue_service=queue_service,
                settings=settings,
                session_factory=session_factory,
            )
            if owned
            else PostProcessingCoordinator(self.config_manager, self.websocket_service)
        )

        # Create post-processing callback for ProcessManager dependency injection
        async def post_processing_callback(recording_id: int, file_path: str) -> None:
            """Callback for ProcessManager to trigger post-processing"""
            try:
                # Get recording data needed for post-processing
                recording_data = await self.database_service.get_recording_by_id(
                    recording_id
                )
                if recording_data:
                    # The segment owner normally persists the path before this callback.
                    if (
                        recording_data.status != "completed"
                        or recording_data.path != file_path
                    ):
                        await self.database_service.update_recording_status(
                            recording_id=recording_id,
                            status="completed",
                            path=file_path,
                        )

                    # Get additional data needed for post-processing
                    stream_data = await self.database_service.get_stream_by_id(
                        recording_data.stream_id
                    )
                    if stream_data:
                        streamer_data = await self.database_service.get_streamer_by_id(
                            stream_data.streamer_id
                        )
                        if streamer_data:
                            # Create recording data dict for post-processing
                            recording_data_dict = {
                                "streamer_name": streamer_data.username,
                                "started_at": (
                                    recording_data.start_time.isoformat()
                                    if recording_data.start_time
                                    else None
                                ),
                                "stream_id": stream_data.id,
                                "recording_id": recording_id,
                            }

                            # Use the post-processing coordinator
                            admitted = await self.post_processing_coordinator.enqueue_post_processing(
                                recording_id, file_path, recording_data_dict
                            )
                            if admitted:
                                # The lifecycle safety net must not publish a second chain.
                                self.lifecycle_manager._postprocessing_scheduled.add(
                                    recording_id
                                )
                            logger.info(
                                f"Triggered post-processing via callback for recording {recording_id}"
                            )
                        else:
                            logger.error(
                                f"Streamer data not found for recording {recording_id}"
                            )
                    else:
                        logger.error(
                            f"Stream data not found for recording {recording_id}"
                        )
                else:
                    logger.error(
                        f"Recording data not found for recording {recording_id}"
                    )
            except Exception as e:
                logger.error(f"Error in post-processing callback: {e}", exc_info=True)

        # Initialize ProcessManager with the post-processing callback
        self.process_manager = (
            ProcessManager.for_application(
                config_manager=self.config_manager,
                logging_service=logging_service,
                database_service=self.database_service,
                connection_manager=connection_manager,
                post_processing_callback=post_processing_callback,
                upstream_coordinator=TwitchUpstreamCoordinator(
                    session_factory, monotonic_clock=monotonic
                ),
            )
            if owned
            else ProcessManager(
                config_manager=self.config_manager,
                post_processing_callback=post_processing_callback,
                database_service=self.database_service,
            )
        )

        # Initialize remaining managers
        self.recording_logger = RecordingLogger(
            config_manager=self.config_manager, service=logging_service
        )
        self.notification_manager = NotificationManager(
            config_manager=self.config_manager
        )
        self.stream_info_manager = StreamInfoManager(config_manager=self.config_manager)

        self.lifecycle_manager = RecordingLifecycleManager(
            config_manager=self.config_manager,
            process_manager=self.process_manager,
            database_service=self.database_service,
            websocket_service=self.websocket_service,
            state_manager=self.state_manager,
            recording_logger=self.recording_logger,
            status_cache=status_cache,
            twitch_api_service=twitch_api_service,
            queue_service=queue_service,
        )

        # Initialize logging service
        self.logging_service = None
        try:
            from app.services.system.logging_service import (
                logging_service as legacy_logging_service,
            )

            self.logging_service = (
                logging_service
                if logging_service is not None
                else legacy_logging_service
            )
        except Exception as e:
            logger.warning(f"Could not initialize logging service: {e}")
            self.logging_service = None

    # Main public API methods (delegate to appropriate services)

    async def start_recording(
        self,
        stream_id: int,
        streamer_id: int,
        **kwargs: Unpack["RecordingStartOptions"],
    ) -> Optional[int]:
        """Start a new recording - main entry point"""
        logger.info(
            f"🎬 ORCHESTRATOR_START: stream_id={stream_id}, streamer_id={streamer_id}"
        )
        result = await self.lifecycle_manager.start_recording(
            stream_id, streamer_id, **kwargs
        )
        logger.info(f"🎬 ORCHESTRATOR_RESULT: recording_id={result}")
        return result

    async def stop_recording(self, recording_id: int, reason: str = "manual") -> bool:
        """Stop an active recording"""
        return await self.lifecycle_manager.stop_recording(recording_id, reason)

    async def force_start_recording(self, streamer_id: int) -> Optional[int]:
        """Force start recording for a live streamer"""
        return await self.lifecycle_manager.force_start_recording(streamer_id)

    def get_active_recordings(self) -> Dict[int, Dict[str, Any]]:
        """Get all active recordings"""
        return self.state_manager.get_active_recordings()

    async def send_active_recordings_websocket_update(self) -> None:
        """Send active recordings update via WebSocket"""
        active_recordings = self.state_manager.get_active_recordings()
        await self.websocket_service.send_active_recordings_update(active_recordings)

    # Recovery and persistence methods

    async def recover_active_recordings_from_persistence(self) -> List[int]:
        """Recover active recordings from persistence after restart"""
        return await self.state_manager.recover_active_recordings_from_persistence(
            self.database_service
        )

    # Post-processing methods

    async def enqueue_post_processing(
        self, recording_id: int, ts_file_path: str, recording_data: Dict[str, Any]
    ) -> bool:
        """Enqueue post-processing for completed recording"""
        return await self.post_processing_coordinator.enqueue_post_processing(
            recording_id, ts_file_path, recording_data
        )

    async def find_and_validate_mp4(
        self, ts_file_path: str, max_wait_minutes: int = 10
    ) -> Optional[str]:
        """Find and validate converted MP4 file"""
        return await self.post_processing_coordinator.find_and_validate_mp4(
            ts_file_path, max_wait_minutes
        )

    # Database operations (delegate to database service)

    async def update_recording_status(
        self,
        recording_id: int,
        status: str,
        path: str | None = None,
        duration_seconds: int | None = None,
    ) -> None:
        """Update recording status in database"""
        await self.database_service.update_recording_status(
            recording_id, status, path, duration_seconds
        )

    async def ensure_stream_ended(self, stream_id: int) -> None:
        """Ensure stream is marked as ended"""
        await self.database_service.ensure_stream_ended(stream_id)

    # Management and monitoring methods

    def cleanup_finished_tasks(self) -> List[int]:
        """Clean up finished recording tasks"""
        return self.state_manager.cleanup_finished_tasks()

    async def cleanup_all_recordings(self) -> List[int]:
        """Stop all active recordings"""
        active_recordings = self.state_manager.get_active_recordings()
        stopped_recordings = []

        for recording_id in active_recordings:
            success = await self.stop_recording(recording_id, reason="cleanup")
            if success:
                stopped_recordings.append(recording_id)

        return stopped_recordings

    def get_recording_statistics(self) -> Dict[str, Any]:
        """Get comprehensive recording statistics"""
        base_stats = self.state_manager.get_recording_statistics()

        # Add additional statistics
        base_stats.update(
            {
                "service_status": {
                    "database_service": self.database_service is not None,
                    "websocket_service": self.websocket_service.is_websocket_available(),
                    "process_manager": self.process_manager is not None,
                    "lifecycle_manager": not self.lifecycle_manager.is_shutting_down(),
                }
            }
        )

        return base_stats

    # Shutdown methods

    async def graceful_shutdown(self, timeout: int | None = None) -> None:
        """Gracefully shutdown all recording operations

        Args:
            timeout: Optional timeout hint (seconds) for terminating subprocesses.
        """
        logger.info("Starting graceful shutdown of recording orchestrator")

        # Shutdown lifecycle manager (handles active recordings)
        await self.lifecycle_manager.graceful_shutdown(timeout=timeout)

        # Save state to persistence
        await self.state_manager.save_state_to_persistence()

        # Close database session
        self.database_service.close_session()

        # Clear all state
        self.state_manager.clear_all_state()

        logger.info("Recording orchestrator shutdown complete")

    def is_shutting_down(self) -> bool:
        """Check if shutting down"""
        return self.lifecycle_manager.is_shutting_down()

    async def wait_for_shutdown(self) -> None:
        """Wait for shutdown to complete"""
        await self.lifecycle_manager.wait_for_shutdown()

    # Legacy compatibility methods (delegate to appropriate services)

    async def _update_recording_status(
        self, recording_id: int, status: str, path: str, duration_seconds: int
    ) -> None:
        """Legacy method - delegate to database service"""
        await self.database_service.update_recording_status(
            recording_id, status, path, duration_seconds
        )

    async def _ensure_stream_ended(self, stream_id: int) -> None:
        """Legacy method - delegate to database service"""
        await self.database_service.ensure_stream_ended(stream_id)

    async def _monitor_and_process_recording(self, recording_id: int) -> None:
        """Legacy method - delegate to lifecycle manager"""
        await self.lifecycle_manager.monitor_and_process_recording(recording_id)

    async def _enqueue_post_processing(
        self, recording_id: int, ts_file_path: str, recording_data: Dict[str, Any]
    ) -> None:
        """Legacy method - delegate to post-processing coordinator"""
        await self.post_processing_coordinator.enqueue_post_processing(
            recording_id, ts_file_path, recording_data
        )

    async def _find_and_validate_mp4(
        self, ts_file_path: str, max_wait_minutes: int = 10
    ) -> str | None:
        """Legacy method - delegate to post-processing coordinator"""
        return await self.post_processing_coordinator.find_and_validate_mp4(
            ts_file_path, max_wait_minutes
        )

    async def _send_recording_job_update(
        self, recording_id: int, job_type: str, status: str, progress: float = 0.0
    ) -> None:
        """Legacy method - delegate to websocket service"""
        await self.websocket_service.send_recording_job_update(
            recording_id, job_type, status, progress
        )

    async def _send_background_task_update(
        self, task_id: str, task_type: str, status: str, progress: float = 0.0
    ) -> None:
        """Legacy method - delegate to websocket service"""
        await self.websocket_service.send_background_task_update(
            task_id, task_type, status, progress
        )

    async def _force_stop_all_recordings(self) -> None:
        """Legacy method - delegate to cleanup"""
        await self.cleanup_all_recordings()

    def _cancel_all_tasks(self) -> list[int]:
        """Legacy method - delegate to state manager"""
        return self.state_manager.cancel_all_tasks()

    async def _delayed_metadata_generation(
        self, recording_id: int, delay_minutes: int = 5
    ) -> None:
        """Legacy method - delegate to post-processing coordinator"""
        await self.post_processing_coordinator.delayed_metadata_generation(
            recording_id, delay_minutes
        )

    async def _generate_stream_metadata(
        self, recording_id: int, stream_data: Dict[str, Any]
    ) -> dict[str, object]:
        """Legacy method - delegate to post-processing coordinator"""
        return await self.post_processing_coordinator.generate_stream_metadata(
            recording_id, stream_data
        )

    async def _recover_single_recording(
        self, recording_id: int, recording_data: Dict[str, Any]
    ) -> bool:
        """Legacy method - handled by state manager"""
        return await self.state_manager._recover_single_recording(
            recording_id, recording_data, self.database_service
        )
