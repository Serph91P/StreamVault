"""
Process management for recording service.

This module handles subprocess creation and management, specifically for streamlink recording processes.
Includes support for 24h+ streams through segment splitting and automatic process rotation.

Dependency Injection:
    The ProcessManager can accept a post_processing_callback in its constructor or via
    set_post_processing_callback() to avoid circular imports and follow proper architecture.

    Example usage:
        async def post_processing_callback(recording_id: int, file_path: str):
            # Handle post-processing for completed recording
            pass

        process_manager = ProcessManager(post_processing_callback=post_processing_callback)
"""

import logging
import asyncio
from contextlib import closing
from app.utils.file_paths import RECORDING_SIDECAR_SUFFIXES
from app.utils.media_process import media_process
import errno
import os
import re
import signal
import shutil
import tempfile
import stat
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Optional, Callable, Awaitable, TYPE_CHECKING

from enum import Enum
from pathlib import Path


if TYPE_CHECKING:
    from typing import NotRequired, TypedDict
    from app.services.twitch_upstream_coordinator import TwitchAuthTransition
    from app.services.system.twitch_token_service import (
        RecordingTokenResolution,
        RecordingStoredTokenVersion,
    )

    class CapturedSegment(TypedDict):
        path: str
        start_time: datetime
        process_pid: int

    class StartupHandoff(TypedDict):
        process: asyncio.subprocess.Process
        stream: Stream | RecordingStream
        quality: str
        stored_version: RecordingStoredTokenVersion | None
        source: str | None
        proxy_settings: dict[str, str] | None
        supported_codecs: str | None

    class SegmentInfo(TypedDict):
        stream_id: int
        recording_id: int | None
        base_output_path: str
        segment_dir: str
        current_segment_path: str
        segment_count: int
        segment_start_time: datetime
        total_segments: list[CapturedSegment]
        monitor_task: asyncio.Task[None] | None
        final_output_path: NotRequired[str]
        publication_succeeded: NotRequired[bool]
        auth_fallback_to_anonymous: NotRequired[bool]
        auth_handoff_reason: NotRequired[str | None]
        auth_startup_handoff: NotRequired[StartupHandoff]
        startup_completion: NotRequired[StartupCompletion | None]
        startup_publication_started: NotRequired[bool]
        completed_during_startup: NotRequired[bool]
        twitch_auth_priority: NotRequired[int]
        upstream_activated: NotRequired[bool]
        upstream_channel_key: NotRequired[str]
        upstream_generation: NotRequired[int]
        upstream_rotation_generation: NotRequired[int]
        upstream_process_group_id: NotRequired[int]
        upstream_process_start_fingerprint: NotRequired[str]
        upstream_process_started_at: NotRequired[datetime | None]

    class RecordingProgress(TypedDict):
        status: str
        exit_code: NotRequired[int]
        pid: NotRequired[int]
        duration: NotRequired[int | None]
        file_size: NotRequired[int | None]
        segment_count: NotRequired[int]

    class RotationHandoff(TypedDict):
        channel_key: str
        generation: int
        process_pid: int
        process_group_id: int
        purpose: str
        auth_key: NotRequired[str | None]
        transition_failure_reason: NotRequired[str | None]

    from app.services.recording.recording_values import RecordingStream
    from app.services.recording.recording_database_service import (
        RecordingDatabaseService,
    )
    from app.services.communication.websocket_manager import ConnectionManager
    from app.services.notifications.external_notification_service import (
        ExternalNotificationService,
    )
    from app.services.system.twitch_token_service import TwitchTokenService
    from app.services.system.logging_service import LoggingService

try:
    import psutil  # noqa: F401

    HAS_PSUTIL = True
except ImportError:
    HAS_PSUTIL = False

# Import utilities
from app.utils.streamlink_utils import get_streamlink_command
from app.services.recording.exceptions import ProcessError
from app.models import Stream
from app.utils import async_file
from app.utils.security import (
    get_streamlink_command_secret_values,
    sanitize_streamlink_output,
)
from app.utils.process_output import BoundedStreamlinkOutput
from app.services.recording.media_ownership import (
    LocalCapture,
    REAPED_STARTUP_COMPLETION,
)
from app.services.recording.recording_values import SEGMENT_PUBLICATION_FAILED
from app.services.recording.recording_auth_policy import is_twitch_auth_rejection
from app.config.constants import ASYNC_DELAYS
from app.services.twitch_upstream_coordinator import (
    AUTHENTICATED_TWITCH_ACCOUNT,
    TwitchUpstreamCoordinator,
    twitch_upstream_coordinator,
)
from app.services.recording.config_manager import ConfigManager
from app.services.recording.configuration_values import SegmentConfiguration
from app.services.system.supervisor import TaskSupervisor

logger = logging.getLogger("streamvault")


class _UnresolvedRecordingToken(Enum):
    VALUE = "unresolved"


_UNRESOLVED_RECORDING_TOKEN = _UnresolvedRecordingToken.VALUE

# ProcessMonitor integration temporarily disabled for stability
process_monitor = None
ProcessType = None
ProcessStatus = None


@dataclass
class StartupCompletion:
    """Handoff for a writer positively admitted as finished during startup."""

    ready: asyncio.Event = field(default_factory=asyncio.Event)
    accepted: bool = False
    has_upstream_lease: bool = False
    cancelled_before_publication: bool = False


class ProcessManager:
    """Manages subprocess execution and cleanup for recording processes

    Legacy callers share `process_manager`; `for_application` owns independent
    child-process registries, callbacks, locks and supervision.
    """

    # Constants for segment file patterns (must match RecordingLifecycleManager)
    SEGMENT_PART_IDENTIFIER = "_part"
    AUTH_STARTUP_FALLBACK_WINDOW_SECONDS = 5.0
    AUTH_STARTUP_POLL_SECONDS = 0.1

    # Singleton instance tracking
    _instance: Optional["ProcessManager"] = None
    _initialized: bool = False
    config_manager: ConfigManager | None
    post_processing_callback: Callable[[int, str], Awaitable[None]] | None
    _database_service: "RecordingDatabaseService | None"

    def __new__(
        cls,
        config_manager: ConfigManager | None = None,
        post_processing_callback: Optional[
            Callable[[int, str], Awaitable[None]]
        ] = None,
        upstream_coordinator: TwitchUpstreamCoordinator | None = None,
        *,
        database_service: "RecordingDatabaseService | None" = None,
    ) -> "ProcessManager":
        """Singleton pattern - return existing instance if available"""
        if cls._instance is None:
            cls._instance = super().__new__(cls)
        return cls._instance

    def __init__(
        self,
        config_manager: ConfigManager | None = None,
        post_processing_callback: Optional[
            Callable[[int, str], Awaitable[None]]
        ] = None,
        upstream_coordinator: TwitchUpstreamCoordinator | None = None,
        *,
        database_service: "RecordingDatabaseService | None" = None,
    ) -> None:
        # Only initialize once (singleton)
        if ProcessManager._initialized:
            # Update config_manager and callback if provided (for compatibility)
            if config_manager is not None:
                self.config_manager = config_manager
            if post_processing_callback is not None:
                self.post_processing_callback = post_processing_callback
            if upstream_coordinator is not None:
                self.upstream_coordinator = upstream_coordinator
            if database_service is not None:
                self._database_service = database_service
            return

        self._initialize(
            config_manager,
            post_processing_callback,
            upstream_coordinator,
            database_service=database_service,
        )
        ProcessManager._initialized = True

    @classmethod
    def for_application(
        cls,
        *,
        config_manager: ConfigManager,
        post_processing_callback: Callable[[int, str], Awaitable[None]],
        upstream_coordinator: TwitchUpstreamCoordinator,
        logging_service: "LoggingService | None" = None,
        database_service: "RecordingDatabaseService | None" = None,
        connection_manager: "ConnectionManager | None" = None,
    ) -> "ProcessManager":
        instance = object.__new__(cls)
        instance._initialize(
            config_manager,
            post_processing_callback,
            upstream_coordinator,
            logging_service=logging_service,
            database_service=database_service,
            connection_manager=connection_manager,
        )
        return instance

    def _initialize(
        self,
        config_manager: ConfigManager | None,
        post_processing_callback: Callable[[int, str], Awaitable[None]] | None,
        upstream_coordinator: TwitchUpstreamCoordinator | None,
        logging_service: "LoggingService | None" = None,
        database_service: "RecordingDatabaseService | None" = None,
        connection_manager: "ConnectionManager | None" = None,
    ) -> None:
        self.active_processes: dict[str, asyncio.subprocess.Process] = {}
        self.long_stream_processes: dict[str, SegmentInfo] = {}
        self.lock = asyncio.Lock()
        self.rotation_locks: dict[str, asyncio.Lock] = {}
        self._streamlink_output_secrets: dict[
            asyncio.subprocess.Process, tuple[str, ...]
        ] = {}
        self._segment_completion_tasks: dict[
            asyncio.subprocess.Process, asyncio.Task[int]
        ] = {}
        self._supervised_process_names: dict[asyncio.subprocess.Process, str] = {}
        self._task_supervisor = TaskSupervisor("recording-processes")
        self.ASYNC_DELAYS = ASYNC_DELAYS
        self.config_manager = config_manager
        self._database_service = database_service
        self._connection_manager = connection_manager
        self.post_processing_callback = post_processing_callback
        self.upstream_coordinator = upstream_coordinator or twitch_upstream_coordinator
        self.proxy_health_service = None
        self.twitch_token_service: TwitchTokenService | None = None
        self._owns_twitch_token_service = False
        self.streamlink_config_directory: Path | None = None
        if config_manager is not None and config_manager._session_factory is not None:
            from app.services.proxy.proxy_health_service import ProxyHealthService

            self.proxy_health_service = ProxyHealthService(
                session_factory=config_manager._session_factory,
                settings=config_manager._settings,
            )

        # Configuration for long stream handling (avoid streamlink 24h cutoff)
        self.segment_duration_hours = (
            23.98  # Split streams at 23h59min to avoid streamlink cutoff
        )
        self.max_file_size_gb = 100  # Start new segment if file exceeds this size
        self.monitor_interval_seconds = 600  # Check every 10 minutes (less frequent)

        # Initialize structured logging service
        try:
            from app.services.system.logging_service import (
                logging_service as legacy_logging_service,
            )

            self.logging_service: LoggingService | None = (
                logging_service
                if logging_service is not None
                else legacy_logging_service
            )
            logger.debug("ProcessManager logging handle attached")
        except Exception as e:
            logger.warning(
                f"❌ ProcessManager: Could not initialize logging service: {e}"
            )
            self.logging_service = None

        self.psutil_available = HAS_PSUTIL
        if not self.psutil_available:
            logger.warning("psutil not available - process monitoring will be limited")

        # Shutdown management
        self._is_shutting_down = False

        logger.debug("ProcessManager initialized")

    def _get_streamlink_output_secrets(
        self, process: asyncio.subprocess.Process
    ) -> tuple[str, ...]:
        contexts: dict[asyncio.subprocess.Process, tuple[str, ...]] = getattr(
            self, "_streamlink_output_secrets", {}
        )
        return contexts.get(process, ())

    def _get_task_supervisor(self) -> TaskSupervisor:
        supervisor = getattr(self, "_task_supervisor", None)
        if supervisor is None or supervisor.closed:
            supervisor = self._task_supervisor = TaskSupervisor("recording-processes")
        return supervisor

    def _remember_streamlink_output_secrets(
        self, process: asyncio.subprocess.Process, command: list[str]
    ) -> None:
        contexts = getattr(self, "_streamlink_output_secrets", None)
        if contexts is None:
            contexts = self._streamlink_output_secrets = {}
        contexts[process] = get_streamlink_command_secret_values(command)
        outputs = getattr(self, "_streamlink_outputs", None)
        if outputs is None:
            self._streamlink_outputs: dict[
                asyncio.subprocess.Process, BoundedStreamlinkOutput
            ] = {}
            outputs = self._streamlink_outputs
        if isinstance(process, asyncio.subprocess.Process) and process not in outputs:
            outputs[process] = BoundedStreamlinkOutput(process, contexts[process])
            # A delayed completion monitor may run after ownership was released.
            setattr(process, "_streamvault_output", outputs[process])

    async def _collect_streamlink_output(
        self, process: asyncio.subprocess.Process
    ) -> tuple[bytes, bytes]:
        output: BoundedStreamlinkOutput | None = getattr(
            process, "_streamvault_output", None
        )
        if output is not None:
            return await output.wait()
        # Compatibility for external process adapters without asyncio pipe readers.
        return await process.communicate()

    def _release_streamlink_output_secrets(
        self, process: asyncio.subprocess.Process
    ) -> None:
        contexts = getattr(self, "_streamlink_output_secrets", None)
        if contexts is not None:
            contexts.pop(process, None)
        outputs = getattr(self, "_streamlink_outputs", None)
        if outputs is not None:
            outputs.pop(process, None)

    def _track_recording_process(
        self, process_id: str, process: asyncio.subprocess.Process
    ) -> None:
        names = getattr(self, "_supervised_process_names", None)
        if names is None:
            names = self._supervised_process_names = {}
        name = f"{process_id}:pid-{process.pid}"

        async def reap(timeout: float) -> bool:
            async with self.lock:
                is_current_owner = self.active_processes.get(process_id) is process
            if not is_current_owner:
                if process.returncode is None:
                    return False
                await process.wait()
                return True
            return await self.terminate_process(process_id, timeout=timeout)

        self._get_task_supervisor().track_process(name, process, reaper=reap)
        names[process] = name

    async def _release_tracked_process(
        self, process: asyncio.subprocess.Process, *, already_reaped: bool = False
    ) -> None:
        names = getattr(self, "_supervised_process_names", None)
        if not names:
            return
        name = names.get(process)
        if name is None:
            return
        supervisor = getattr(self, "_task_supervisor", None)
        if supervisor is None:
            return
        await supervisor.release_process(name, already_reaped=already_reaped)
        if names.get(process) == name:
            names.pop(process, None)

    def _get_twitch_token_service(self) -> "TwitchTokenService":
        from app.services.system.twitch_token_service import TwitchTokenService

        service: TwitchTokenService | None = getattr(self, "twitch_token_service", None)
        if service is None:
            config = getattr(self, "config_manager", None)
            service = TwitchTokenService(
                session_factory=getattr(config, "_session_factory", None),
                settings=getattr(config, "_settings", None),
            )
            self.twitch_token_service = service
            self._owns_twitch_token_service = True
        return service

    async def _resolve_recording_token(self) -> "RecordingTokenResolution | None":
        try:
            return await self._get_twitch_token_service().resolve_recording_token()
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.warning(
                "Failed to resolve Twitch authentication (%s)", type(e).__name__
            )
            return None

    async def _recording_auth_options(
        self, stream: "Stream | RecordingStream"
    ) -> tuple[int, bool]:
        """Load auth safety inputs while priority arbitration is dormant."""
        from app.database import SessionLocal
        from app.models import StreamerRecordingSettings
        from app.utils.async_db_utils import run_in_thread_pool

        streamer_id = getattr(stream, "streamer_id", None)
        if streamer_id is None:
            return 0, True
        factory = getattr(self.config_manager, "_session_factory", None) or SessionLocal

        def load() -> tuple[int, bool]:
            with factory() as db:
                settings = (
                    db.query(StreamerRecordingSettings)
                    .filter(StreamerRecordingSettings.streamer_id == streamer_id)
                    .first()
                )
                if settings is None:
                    return 0, True
                # Compatibility-only value is deliberately not loaded into active
                # process arbitration. Former behavior retained for future review:
                # priority = int(getattr(settings, "twitch_auth_priority", 0) or 0)
                priority = 0
                codecs = (getattr(settings, "supported_codecs", None) or "").lower()
                return priority, not codecs or "h264" in codecs

        return await run_in_thread_pool(load)

    @staticmethod
    def _segment_has_recording_data(segment_path: str) -> bool:
        try:
            path = Path(segment_path)
            return path.exists() and path.stat().st_size > 0
        except OSError:
            return True

    async def _wait_for_auth_startup(
        self, process: asyncio.subprocess.Process, segment_path: str
    ) -> None:
        from app.utils.async_db_utils import run_in_thread_pool

        await asyncio.sleep(ASYNC_DELAYS.PROCESS_START_GRACE)
        deadline = (
            asyncio.get_running_loop().time()
            + self.AUTH_STARTUP_FALLBACK_WINDOW_SECONDS
        )
        while process.returncode is None and not await run_in_thread_pool(
            self._segment_has_recording_data, segment_path
        ):
            remaining = deadline - asyncio.get_running_loop().time()
            if remaining <= 0:
                return
            await asyncio.sleep(min(self.AUTH_STARTUP_POLL_SECONDS, remaining))

    async def _replace_startup_reservation_with_anonymous(
        self, segment_info: "SegmentInfo"
    ) -> None:
        channel_key = segment_info["upstream_channel_key"]
        generation = segment_info["upstream_generation"]
        release_task = asyncio.create_task(
            self.upstream_coordinator.release(
                channel_key=channel_key,
                generation=generation,
                reason="recording_auth_fallback",
            )
        )
        try:
            released = await asyncio.shield(release_task)
        except asyncio.CancelledError:
            await release_task
            raise
        if not released:
            raise ProcessError("Authenticated recording reservation was fenced")

        reserve_task = asyncio.create_task(
            self.upstream_coordinator.reserve(
                channel_key=channel_key,
                auth_key=None,
                purpose="RECORDING",
                recording_id=segment_info.get("recording_id"),
                auth_priority=segment_info.get("twitch_auth_priority", 0),
                anonymous_available=True,
            )
        )
        try:
            reservation = await asyncio.shield(reserve_task)
        except asyncio.CancelledError:
            reservation = await reserve_task
            segment_info["upstream_generation"] = reservation.generation
            raise
        segment_info["upstream_generation"] = reservation.generation

    async def _validate_finished_startup_segment(self, segment_path: str) -> bool:
        from app.utils.async_db_utils import run_in_thread_pool

        path = Path(segment_path)

        def segment_stat() -> os.stat_result | None:
            if any(candidate != path for candidate in path.parent.glob("*_part*.ts")):
                # This fast path can prove only the current writer's output.
                # Resume may share a directory with untracked parts. Don't
                # publish a truncated or mixed recording in that case.
                return None
            return path.lstat()

        try:
            info = await run_in_thread_pool(segment_stat)
            # Require regular MPEG-TS packets and actual decodable video frames.
            if (
                info is None
                or not stat.S_ISREG(info.st_mode)
                or info.st_nlink != 1
                or not info.st_size
                or info.st_size % 188
            ):
                return False
            async with asyncio.timeout(10):
                async with media_process(
                    "ffmpeg",
                    "-nostdin",
                    "-v",
                    "error",
                    "-xerror",
                    "-err_detect",
                    "explode",
                    "-f",
                    "mpegts",
                    "-i",
                    segment_path,
                    "-map",
                    "0:v:0",
                    "-map",
                    "0:a?",
                    "-abort_on",
                    "empty_output_stream",
                    "-f",
                    "null",
                    "-",
                    kind="probe",
                ) as (process, output):
                    _, errors = await output.wait()
            if process.returncode != 0 or errors:
                return False
            current = await run_in_thread_pool(segment_stat)
            return (
                current is not None
                and os.path.samestat(info, current)
                and info.st_ctime_ns == current.st_ctime_ns
            )
        except OSError, TimeoutError:
            return False

    def _track_segment_completion(
        self,
        process: asyncio.subprocess.Process,
        startup_completion: StartupCompletion | None = None,
        startup_segment: "SegmentInfo | None" = None,
    ) -> asyncio.Task[int]:
        tasks = getattr(self, "_segment_completion_tasks", None)
        if tasks is None:
            tasks = self._segment_completion_tasks = {}
        existing_task = tasks.get(process)
        if existing_task is not None:
            return existing_task

        async def monitor_after_startup() -> int:
            assert startup_segment is not None
            try:
                if startup_completion is not None:
                    await startup_completion.ready.wait()
                return await self.monitor_process(process)
            except asyncio.CancelledError:
                # The child was reaped before this startup handoff. Until the
                # final move starts, its original segment is recoverable.
                process_id = f"stream_{startup_segment['stream_id']}"
                async with self.lock:
                    if (
                        self.active_processes.get(process_id) is process
                        and self.long_stream_processes.get(process_id)
                        is startup_segment
                    ):
                        del self.active_processes[process_id]
                        del self.long_stream_processes[process_id]
                await self._release_tracked_process(process, already_reaped=True)
                self._release_streamlink_output_secrets(process)
                before_publication = not startup_segment.get(
                    "startup_publication_started"
                )
                if startup_completion is not None:
                    startup_completion.cancelled_before_publication = before_publication
                if startup_segment.get("upstream_channel_key"):
                    await self.upstream_coordinator.release(
                        channel_key=startup_segment["upstream_channel_key"],
                        generation=startup_segment["upstream_generation"],
                        reason=(
                            REAPED_STARTUP_COMPLETION
                            if before_publication
                            else "recording_completion_cancelled"
                        ),
                    )
                raise

        task = self._get_task_supervisor().create_task(
            f"process-{process.pid}:completion",
            monitor_after_startup()
            if startup_segment is not None
            else self.monitor_process(process),
        )
        tasks[process] = task

        def release_task(completed_task: asyncio.Task[int]) -> None:
            if tasks.get(process) is completed_task:
                tasks.pop(process, None)

        task.add_done_callback(release_task)
        return task

    async def start_recording_process(
        self,
        stream: "Stream | RecordingStream",
        output_path: str,
        quality: str,
        recording_id: Optional[int] = None,
        resume_segments_dir: Optional[str] = None,
        recovery_generation: Optional[int] = None,
        startup_completion: StartupCompletion | None = None,
    ) -> Optional[asyncio.subprocess.Process]:
        """Start a streamlink recording process for a specific stream

        Args:
            stream: Stream object to record
            output_path: Path where the recording should be saved
            quality: Quality setting for the stream
            recording_id: ID of the recording entry (optional, for segmented recording tracking)
            resume_segments_dir: Existing segments directory to resume into (for app restart recovery)

        Returns:
            Process object or None if failed
        """
        if getattr(self, "_is_shutting_down", False):
            raise ProcessError("Process manager is shutting down")
        reservation = None
        try:
            initial_token_resolution = await self._resolve_recording_token()
            auth_priority, anonymous_available = await self._recording_auth_options(
                stream
            )
            streamer = getattr(stream, "streamer", None)
            channel_key = getattr(streamer, "twitch_id", None)
            if channel_key:
                reservation = await self.upstream_coordinator.reserve(
                    channel_key=channel_key,
                    auth_key=(
                        AUTHENTICATED_TWITCH_ACCOUNT
                        if getattr(initial_token_resolution, "token", None)
                        else None
                    ),
                    purpose="RECOVERY"
                    if recovery_generation is not None
                    else "RECORDING",
                    recording_id=recording_id,
                    expected_generation=recovery_generation,
                    auth_priority=auth_priority,
                    anonymous_available=anonymous_available,
                    prefer_authenticated=bool(
                        getattr(initial_token_resolution, "token", None)
                    ),
                )
            # Initialize segmented recording for long streams
            segment_info = await self._initialize_segmented_recording(
                stream, output_path, quality, recording_id, resume_segments_dir
            )
            segment_info["auth_fallback_to_anonymous"] = not bool(
                reservation.auth_key
                if reservation is not None
                else getattr(initial_token_resolution, "token", None)
            )
            segment_info["twitch_auth_priority"] = auth_priority
            segment_info["auth_handoff_reason"] = (
                reservation.handoff_reason if reservation is not None else None
            )
            if reservation:
                segment_info["upstream_channel_key"] = reservation.channel_key
                segment_info["upstream_generation"] = reservation.generation

            # Start the first segment
            segment_info["startup_completion"] = startup_completion
            process = await self._start_segment(
                stream,
                segment_info["current_segment_path"],
                quality,
                segment_info,
                token_resolution=initial_token_resolution,
            )

            if process and not segment_info.get("completed_during_startup"):
                # Start monitoring task for long stream management
                monitor_task = self._get_task_supervisor().create_task(
                    f"stream-{stream.id}:rotation-monitor",
                    self._monitor_long_stream(stream, segment_info, quality),
                )
                segment_info["monitor_task"] = monitor_task

            return process

        except BaseException as e:
            process_id = f"stream_{stream.id}"
            if "segment_info" in locals():
                async with self.lock:
                    child = self.active_processes.get(process_id)
                    discard = (
                        child is not None
                        and child.returncode is not None
                        and self.long_stream_processes.get(process_id) is segment_info
                        and child not in self._segment_completion_tasks
                    )
                    if discard:
                        del self.active_processes[process_id]
                        del self.long_stream_processes[process_id]
                if discard and child is not None:
                    await self._release_tracked_process(child, already_reaped=True)
                    self._release_streamlink_output_secrets(child)
            if reservation:
                owned_process = self.active_processes.get(process_id)
                stop_authorized = bool(
                    owned_process
                    and owned_process.returncode is None
                    and not segment_info.get("upstream_activated", False)
                    and segment_info.get("upstream_process_group_id") is not None
                    and segment_info.get("upstream_process_start_fingerprint")
                )
                if (
                    owned_process
                    and owned_process.returncode is None
                    and segment_info.get("upstream_activated", False)
                ):
                    try:
                        await self.upstream_coordinator.assert_stop_authorized(
                            channel_key=reservation.channel_key,
                            generation=segment_info["upstream_generation"],
                            process_pid=owned_process.pid,
                            process_group_id=segment_info["upstream_process_group_id"],
                            process_start_fingerprint=segment_info[
                                "upstream_process_start_fingerprint"
                            ],
                        )
                        stop_authorized = True
                    except KeyError, PermissionError:
                        pass
                cleanup_complete = (
                    owned_process is None or owned_process.returncode is not None
                )
                if (
                    owned_process
                    and owned_process.returncode is None
                    and stop_authorized
                ):
                    cleanup_complete = await self._terminate_process_group(
                        owned_process,
                        segment_info.get(
                            "upstream_process_group_id", owned_process.pid
                        ),
                        ASYNC_DELAYS.RECORDING_ERROR_RECOVERY,
                        segment_info.get("upstream_process_start_fingerprint"),
                    )
                    if cleanup_complete:
                        if self.active_processes.get(process_id) is owned_process:
                            del self.active_processes[process_id]
                        if self.long_stream_processes.get(process_id) is segment_info:
                            del self.long_stream_processes[process_id]
                if cleanup_complete:
                    if owned_process is not None:
                        self._release_streamlink_output_secrets(owned_process)
                    await self.upstream_coordinator.release(
                        channel_key=reservation.channel_key,
                        generation=segment_info.get(
                            "upstream_generation", reservation.generation
                        )
                        if "segment_info" in locals()
                        else reservation.generation,
                        reason="recording_start_failed",
                    )
            if isinstance(e, asyncio.CancelledError):
                raise
            logger.error(
                "Failed to start recording process for stream %s (%s)",
                stream.id,
                type(e).__name__,
                exc_info=True,
            )
            raise ProcessError("Failed to start recording") from e

    async def _initialize_segmented_recording(
        self,
        stream: "Stream | RecordingStream",
        output_path: str,
        quality: str,
        recording_id: Optional[int] = None,
        resume_segments_dir: Optional[str] = None,
    ) -> "SegmentInfo":
        """Initialize segmented recording structure for long streams

        Args:
            stream: Stream object to record
            output_path: Path where the final recording should be saved
            quality: Quality setting for the stream
            recording_id: ID of the recording entry (optional)
            resume_segments_dir: Existing segments directory to resume into (for app restart recovery)
                                 If provided, new segments will be added to this directory with
                                 the next available segment number.
        """
        from app.utils.async_db_utils import run_in_thread_pool

        segment_dir, current_segment_path, next_segment_num = await run_in_thread_pool(
            self._prepare_segment_paths, output_path, resume_segments_dir
        )

        segment_info: SegmentInfo = {
            "stream_id": stream.id,
            "recording_id": recording_id,  # Store recording_id for proper post-processing
            "base_output_path": str(output_path),
            "segment_dir": str(segment_dir),
            "current_segment_path": str(current_segment_path),
            "segment_count": next_segment_num,
            "segment_start_time": datetime.now(),
            "total_segments": [],
            "monitor_task": None,
        }

        process_id = f"stream_{stream.id}"
        async with self.lock:
            self.long_stream_processes[process_id] = segment_info

        logger.info(
            f"Initialized segmented recording for stream {stream.id}: {segment_dir}"
        )
        return segment_info

    def _prepare_segment_paths(
        self, output_path: str, resume_segments_dir: str | None
    ) -> tuple[Path, Path, int]:
        """Prepare only filesystem/scalar inputs before touching the loop registry."""
        base_path = Path(output_path)

        if resume_segments_dir and Path(resume_segments_dir).exists():
            # RESUME MODE: Use existing segments directory
            segment_dir = Path(resume_segments_dir)

            # Find the next segment number by checking existing files
            existing_segments = list(
                segment_dir.glob(f"*{self.SEGMENT_PART_IDENTIFIER}*.ts")
            )
            if existing_segments:
                # Parse existing segment numbers
                segment_numbers = []
                for seg in existing_segments:
                    match = re.search(
                        rf"{re.escape(self.SEGMENT_PART_IDENTIFIER)}(\d+)\.ts$",
                        seg.name,
                    )
                    if match:
                        segment_numbers.append(int(match.group(1)))
                next_segment_num = max(segment_numbers) + 1 if segment_numbers else 1
            else:
                next_segment_num = 1

            # Derive base stem from existing segments or directory name
            if existing_segments:
                # Use stem from first segment file
                first_seg = existing_segments[0].name
                base_stem = first_seg.rsplit(self.SEGMENT_PART_IDENTIFIER, 1)[0]
            else:
                # Fallback to directory name without _segments suffix
                base_stem = segment_dir.name.replace("_segments", "")

            segment_filename = (
                f"{base_stem}{self.SEGMENT_PART_IDENTIFIER}{next_segment_num:03d}.ts"
            )
            current_segment_path = segment_dir / segment_filename

            logger.info(
                f"🔄 RESUME_SEGMENTS: Found {len(existing_segments)} existing segments in {segment_dir}, "
                f"starting new segment {next_segment_num}"
            )
        else:
            # NORMAL MODE: Create new segments directory
            segment_dir = base_path.parent / f"{base_path.stem}_segments"
            segment_dir.mkdir(parents=True, exist_ok=True)

            # Create first segment path
            segment_filename = f"{base_path.stem}{self.SEGMENT_PART_IDENTIFIER}001.ts"
            current_segment_path = segment_dir / segment_filename
            next_segment_num = 1
        return segment_dir, current_segment_path, next_segment_num

    def _load_segment_configuration(
        self, streamer_id: int, streamer_name: str | None
    ) -> SegmentConfiguration:
        from app.database import SessionLocal
        from app.models import (
            GlobalSettings,
            RecordingSettings,
            StreamerRecordingSettings,
            Streamer,
        )

        factory = (
            getattr(self.config_manager, "_session_factory", None)
            if getattr(self, "config_manager", None) is not None
            else None
        )
        with (factory or SessionLocal)() as db:
            if not streamer_name:
                row = db.query(Streamer).filter(Streamer.id == streamer_id).first()
                streamer_name = row.username if row else None
            policy = db.query(RecordingSettings).first()
            global_settings = db.query(GlobalSettings).first()
            channel = (
                db.query(StreamerRecordingSettings)
                .filter(StreamerRecordingSettings.streamer_id == streamer_id)
                .first()
            )
            return SegmentConfiguration(
                streamer_name,
                bool(policy and policy.enable_proxy),
                bool(policy and policy.fallback_to_direct_connection),
                (
                    (global_settings.http_proxy or "").strip()
                    or (global_settings.https_proxy or "").strip()
                )
                if global_settings
                else None,
                channel.supported_codecs
                if channel and channel.supported_codecs
                else getattr(global_settings, "supported_codecs", None),
            )

    @staticmethod
    def _write_streamlink_start_log(
        service: "LoggingService",
        streamer_name: str,
        quality: str,
        segment_path: str,
        segment_count: int,
    ) -> str:
        log_path = service.get_streamlink_log_path(streamer_name)
        logger.info("📂 Streamlink logs for %s written to: %s", streamer_name, log_path)
        # Local, short-lived handlers cannot inherit another application's logger.
        streamer_logger = logging.Logger(f"streamlink.{streamer_name}")
        with closing(
            logging.FileHandler(log_path, mode="a", encoding="utf-8")
        ) as handler:
            handler.setFormatter(
                logging.Formatter(
                    "%(asctime)s %(message)s", datefmt="%Y-%m-%d %H:%M:%S"
                )
            )
            streamer_logger.addHandler(handler)
            streamer_logger.setLevel(logging.INFO)
            streamer_logger.propagate = False
            streamer_logger.info(f"Starting streamlink recording for {streamer_name}")
            streamer_logger.info(f"Quality: {quality}")
            streamer_logger.info(f"Output: {segment_path}")
            streamer_logger.info("Recording started with configured authentication")
            streamer_logger.info(f"Segment: {segment_count}")
            streamer_logger.info("=" * 80)
        return log_path

    @staticmethod
    def _write_streamlink_failure_log(
        service: "LoggingService",
        streamer_name: str,
        stdout: bytes,
        stderr: bytes,
        exit_code: int,
        known_secrets: tuple[str, ...],
        log_path: str,
    ) -> None:
        service.log_streamlink_output(
            streamer_name, stdout, stderr, exit_code, known_secrets=known_secrets
        )
        try:
            streamer_logger = logging.Logger(f"streamlink.{streamer_name}")
            with closing(
                logging.FileHandler(log_path, mode="a", encoding="utf-8")
            ) as handler:
                handler.setFormatter(
                    logging.Formatter(
                        "%(asctime)s %(message)s", datefmt="%Y-%m-%d %H:%M:%S"
                    )
                )
                streamer_logger.addHandler(handler)
                streamer_logger.error(
                    "PROCESS FAILED IMMEDIATELY (exit code: %s)", exit_code
                )
        except Exception as exc:
            logger.warning(
                "Could not write to streamlink log file (%s)", type(exc).__name__
            )

    async def _start_segment(
        self,
        stream: "Stream | RecordingStream",
        segment_path: str,
        quality: str,
        segment_info: "SegmentInfo",
        token_resolution: "RecordingTokenResolution | None | _UnresolvedRecordingToken" = _UNRESOLVED_RECORDING_TOKEN,
        _monitor_handoff: bool = False,
        _handoff_owner: asyncio.subprocess.Process | None = None,
        _proxy_settings: dict[str, str]
        | None
        | _UnresolvedRecordingToken = _UNRESOLVED_RECORDING_TOKEN,
        _supported_codecs: str
        | None
        | _UnresolvedRecordingToken = _UNRESOLVED_RECORDING_TOKEN,
    ) -> Optional[asyncio.subprocess.Process]:
        """Start recording a single segment"""
        try:
            from app.utils.async_db_utils import run_in_thread_pool

            preloaded = getattr(stream, "streamer", None)
            config = await run_in_thread_pool(
                self._load_segment_configuration,
                stream.streamer_id,
                preloaded.username if preloaded else None,
            )
            streamer_name = config.streamer_name

            if not streamer_name:
                raise Exception(
                    f"Could not resolve streamer name for stream {stream.id}"
                )

            # Debug logging to track potential mismatches
            logger.info(
                f"🔍 PROCESS_DEBUG: stream_id={stream.id}, stream.streamer_id={stream.streamer_id}, streamer_name={streamer_name}"
            )

            proxy_settings = None
            use_stored_proxy = not _monitor_handoff
            if not _monitor_handoff and config.proxy_enabled:
                service = getattr(self, "proxy_health_service", None)
                if service is None:
                    from app.services.proxy.proxy_health_service import (
                        proxy_health_service,
                    )

                    service = proxy_health_service
                best_proxy_url = await service.get_best_proxy()
                if best_proxy_url:
                    proxy_settings = {"http": best_proxy_url, "https": best_proxy_url}
                    from app.utils.security import sanitize_proxy_url_for_logging

                    logger.info(
                        "Using proxy for recording: %s",
                        sanitize_proxy_url_for_logging(best_proxy_url),
                    )
                elif not config.fallback_to_direct:
                    raise ProcessError(
                        "No healthy proxies available. Please check proxy settings or enable fallback to direct connection."
                    )
                use_stored_proxy = False
            if use_stored_proxy and config.stored_proxy:
                proxy_settings = {"http": config.stored_proxy}
            supported_codecs = config.supported_codecs
            oauth_token = None

            if not segment_info.get("auth_fallback_to_anonymous"):
                try:
                    if token_resolution is _UNRESOLVED_RECORDING_TOKEN:
                        token_resolution = await self._resolve_recording_token()
                    oauth_token = getattr(token_resolution, "token", None)
                    logger.info(
                        "Using %s Twitch authentication for %s",
                        "live-validated" if oauth_token else "anonymous H.264",
                        streamer_name,
                    )
                except Exception as e:
                    logger.warning(
                        "Failed to resolve Twitch authentication (%s)", type(e).__name__
                    )

            if _proxy_settings is not _UnresolvedRecordingToken.VALUE:
                proxy_settings = _proxy_settings
            if _supported_codecs is not _UnresolvedRecordingToken.VALUE:
                supported_codecs = _supported_codecs

            # NOTE: Proxy connectivity is now handled by ProxyHealthService
            # The health check system continuously monitors proxy status and only
            # returns healthy proxies. No need for manual connectivity check here.

            logger.info(
                f"🎬 PROCESS_START_SEGMENT: stream_id={stream.id}, streamer={streamer_name}"
            )

            # Generate streamlink command for this segment
            # Credentials and proxy selection stay process-local on the CLI.
            # Codec CLI parameters override the static config for this streamer.
            anonymous = oauth_token is None
            if anonymous and not _monitor_handoff:
                logger.warning(
                    "TWITCH_AUTH_FALLBACK_TO_H264 reason=%s source=%s attempt=1",
                    getattr(token_resolution, "reason", "credential_unavailable"),
                    getattr(token_resolution, "source", None) or "unknown",
                )
            cmd = get_streamlink_command(
                streamer_name=streamer_name,
                quality=quality,
                output_path=segment_path,
                proxy_settings=proxy_settings,  # Per-recording proxy override (from health check)
                supported_codecs=supported_codecs,  # Per-streamer codec preference (overrides global)
                oauth_token=oauth_token,  # Auto-refreshed OAuth token (overrides config)
                anonymous=anonymous,
                config_directory=getattr(self, "streamlink_config_directory", None),
            )

            logger.info(
                f"🎬 Starting segment {segment_info['segment_count']} for {streamer_name}"
            )
            logger.debug(f"🎬 Segment path: {segment_path}")
            # SECURITY: Command logging disabled to prevent token exposure (CWE-532)
            # Full command details are available in structured logs if needed
            logger.debug(f"🎬 Streamlink process starting with quality: {quality}")

            # Log to structured logging service
            streamlink_log_path = ""
            if self.logging_service:
                streamlink_log_path = await run_in_thread_pool(
                    self._write_streamlink_start_log,
                    self.logging_service,
                    streamer_name,
                    quality,
                    segment_path,
                    segment_info["segment_count"],
                )

            process_id = f"stream_{stream.id}"
            rotation_generation = segment_info.get("upstream_rotation_generation")
            activation_required = (
                segment_info.get("upstream_channel_key")
                and rotation_generation != segment_info["upstream_generation"]
            )
            process_identity = None
            fallback_attempted = False
            fallback_owner = _handoff_owner
            completed_during_startup = False
            initial_capture = "startup_completion" in segment_info
            startup_completion = segment_info.pop("startup_completion", None)

            while True:
                fresh_segment = initial_capture and not await run_in_thread_pool(
                    os.path.lexists, segment_path
                )
                if fallback_owner is not None:
                    try:
                        async with self.lock:
                            if (
                                self.active_processes.get(process_id)
                                is not fallback_owner
                                or self.long_stream_processes.get(process_id)
                                is not segment_info
                            ):
                                raise ProcessError("Recording stopped during fallback")
                            process = await asyncio.create_subprocess_exec(
                                *cmd,
                                stdout=asyncio.subprocess.PIPE,
                                stderr=asyncio.subprocess.PIPE,
                                start_new_session=True,
                            )
                            self._remember_streamlink_output_secrets(process, cmd)
                            self.active_processes[process_id] = process
                            self._track_recording_process(process_id, process)
                    except BaseException:
                        async with self.lock:
                            if self.active_processes.get(process_id) is fallback_owner:
                                del self.active_processes[process_id]
                            if (
                                self.long_stream_processes.get(process_id)
                                is segment_info
                            ):
                                del self.long_stream_processes[process_id]
                        raise
                    fallback_owner = None
                else:
                    process = await asyncio.create_subprocess_exec(
                        *cmd,
                        stdout=asyncio.subprocess.PIPE,
                        stderr=asyncio.subprocess.PIPE,
                        start_new_session=True,
                    )
                    self._remember_streamlink_output_secrets(process, cmd)

                    # Publish ownership before any cancellable post-creation work.
                    self.active_processes[process_id] = process
                    self._track_recording_process(process_id, process)

                if activation_required:
                    segment_info["upstream_activated"] = False
                if activation_required and process.returncode != 0:
                    identity_task = asyncio.create_task(
                        self.upstream_coordinator.inspect_process_identity(process.pid)
                    )
                    try:
                        process_identity = await asyncio.shield(identity_task)
                    except asyncio.CancelledError:
                        process_identity = await identity_task
                        segment_info["upstream_process_group_id"] = (
                            process_identity.process_group_id
                        )
                        segment_info["upstream_process_started_at"] = (
                            process_identity.started_at
                        )
                        segment_info["upstream_process_start_fingerprint"] = (
                            process_identity.fingerprint
                        )
                        segment_info["upstream_activated"] = False
                        raise

                    except ProcessLookupError, psutil.NoSuchProcess:
                        if process.returncode is None:
                            raise
                    if process_identity is not None:
                        segment_info["upstream_process_group_id"] = (
                            process_identity.process_group_id
                        )
                        segment_info["upstream_process_started_at"] = (
                            process_identity.started_at
                        )
                        segment_info["upstream_process_start_fingerprint"] = (
                            process_identity.fingerprint
                        )

                if process.returncode is None:
                    if anonymous:
                        await asyncio.sleep(ASYNC_DELAYS.PROCESS_START_GRACE)
                    else:
                        await self._wait_for_auth_startup(process, segment_path)
                if process.returncode is None:
                    if not anonymous and not await run_in_thread_pool(
                        self._segment_has_recording_data, segment_path
                    ):
                        # The completion monitor owns no-byte auth failures that
                        # arrive after this bounded startup observation.
                        segment_info["auth_startup_handoff"] = {
                            "process": process,
                            "stream": stream,
                            "quality": quality,
                            "stored_version": getattr(
                                token_resolution, "stored_version", None
                            ),
                            "source": getattr(token_resolution, "source", None),
                            "proxy_settings": proxy_settings,
                            "supported_codecs": supported_codecs,
                        }
                    break

                if (
                    process.returncode == 0
                    and fresh_segment
                    and await self._validate_finished_startup_segment(segment_path)
                    and (
                        not activation_required
                        or await self.upstream_coordinator.heartbeat(
                            channel_key=segment_info["upstream_channel_key"],
                            generation=segment_info["upstream_generation"],
                        )
                    )
                    and not self._is_shutting_down
                    and self.active_processes.get(process_id) is process
                    and self.long_stream_processes.get(process_id) is segment_info
                ):
                    completed_during_startup = True
                    segment_info["completed_during_startup"] = True
                    if startup_completion is not None:
                        startup_completion.has_upstream_lease = bool(
                            segment_info.get("upstream_channel_key")
                        )
                        startup_completion.accepted = True
                    break

                stdout, stderr = await self._collect_streamlink_output(process)
                await self._release_tracked_process(process, already_reaped=True)
                known_secrets = self._get_streamlink_output_secrets(process)
                safe_output = "\n".join(
                    (
                        sanitize_streamlink_output(stdout, known_secrets),
                        sanitize_streamlink_output(stderr, known_secrets),
                    )
                )
                logger.error(
                    "PROCESS_FAILED_IMMEDIATELY: stream=%s exit_code=%s",
                    stream.id,
                    process.returncode,
                )
                logger.error("Streamlink exited during recording startup")

                if self.logging_service:
                    await run_in_thread_pool(
                        self._write_streamlink_failure_log,
                        self.logging_service,
                        streamer_name,
                        stdout,
                        stderr,
                        process.returncode,
                        known_secrets,
                        streamlink_log_path,
                    )

                self._release_streamlink_output_secrets(process)
                if (
                    segment_info.get("auth_startup_handoff", {}).get("process")
                    is process
                ):
                    segment_info.pop("auth_startup_handoff", None)
                segment_has_data = await run_in_thread_pool(
                    self._segment_has_recording_data, segment_path
                )

                should_fallback = (
                    not anonymous
                    and not fallback_attempted
                    and not segment_has_data
                    and is_twitch_auth_rejection(safe_output)
                )
                if should_fallback:
                    fallback_attempted = True
                    fallback_owner = process
                    anonymous = True
                    oauth_token = None
                    segment_info["auth_fallback_to_anonymous"] = True
                    stored_version = getattr(token_resolution, "stored_version", None)
                    if stored_version is not None:
                        try:
                            await self._get_twitch_token_service().invalidate_recording_token(
                                stored_version
                            )
                        except Exception:
                            logger.warning(
                                "Could not invalidate runtime-rejected Twitch token"
                            )
                    if activation_required:
                        try:
                            await self._replace_startup_reservation_with_anonymous(
                                segment_info
                            )
                        except BaseException:
                            async with self.lock:
                                if self.active_processes.get(process_id) is process:
                                    del self.active_processes[process_id]
                                if (
                                    self.long_stream_processes.get(process_id)
                                    is segment_info
                                ):
                                    del self.long_stream_processes[process_id]
                            raise
                    logger.warning(
                        "TWITCH_AUTH_FALLBACK_TO_H264 "
                        "reason=streamlink_auth_rejection source=%s attempt=2",
                        getattr(token_resolution, "source", None) or "unknown",
                    )
                    cmd = get_streamlink_command(
                        streamer_name=streamer_name,
                        quality=quality,
                        output_path=segment_path,
                        proxy_settings=proxy_settings,
                        supported_codecs=supported_codecs,
                        oauth_token=None,
                        anonymous=True,
                        config_directory=getattr(
                            self, "streamlink_config_directory", None
                        ),
                    )
                    continue

                async with self.lock:
                    if self.active_processes.get(process_id) is process:
                        del self.active_processes[process_id]
                async with self.lock:
                    if self.long_stream_processes.get(process_id) is segment_info:
                        del self.long_stream_processes[process_id]
                raise ProcessError("Streamlink process failed immediately")

            if activation_required and not completed_during_startup:
                assert process_identity is not None
                activation_task = asyncio.create_task(
                    self.upstream_coordinator.activate(
                        channel_key=segment_info["upstream_channel_key"],
                        generation=segment_info["upstream_generation"],
                        process_pid=process.pid,
                        process_group_id=process_identity.process_group_id,
                        process_started_at=process_identity.started_at,
                        process_start_fingerprint=process_identity.fingerprint,
                    )
                )
                try:
                    active_lease = await asyncio.shield(activation_task)
                except asyncio.CancelledError:
                    active_lease = await activation_task
                    assert active_lease.process_group_id is not None
                    assert active_lease.process_start_fingerprint is not None
                    segment_info["upstream_process_group_id"] = (
                        active_lease.process_group_id
                    )
                    segment_info["upstream_process_started_at"] = getattr(
                        active_lease,
                        "process_started_at",
                        process_identity.started_at,
                    )
                    segment_info["upstream_process_start_fingerprint"] = (
                        active_lease.process_start_fingerprint
                    )
                    segment_info["upstream_activated"] = True
                    raise
                assert active_lease.process_group_id is not None
                assert active_lease.process_start_fingerprint is not None
                segment_info["upstream_process_group_id"] = (
                    active_lease.process_group_id
                )
                segment_info["upstream_process_started_at"] = getattr(
                    active_lease,
                    "process_started_at",
                    process_identity.started_at,
                )
                segment_info["upstream_process_start_fingerprint"] = (
                    active_lease.process_start_fingerprint
                )
                segment_info["upstream_activated"] = True

            # A monitor-owned retry replaces the process for this segment rather
            # than adding another segment or completion monitor.
            if _monitor_handoff:
                for segment in reversed(segment_info["total_segments"]):
                    if segment["path"] == segment_path:
                        segment["process_pid"] = process.pid
                        break
                else:
                    segment_info["total_segments"].append(
                        {
                            "path": segment_path,
                            "start_time": datetime.now(),
                            "process_pid": process.pid,
                        }
                    )
            else:
                segment_info["total_segments"].append(
                    {
                        "path": segment_path,
                        "start_time": datetime.now(),
                        "process_pid": process.pid,
                    }
                )
                if completed_during_startup:
                    self._track_segment_completion(
                        process, startup_completion, segment_info
                    )
                else:
                    self._track_segment_completion(process)

            # Register process with ProcessMonitor - temporarily disabled
            # if process_monitor and ProcessType:
            #     await process_monitor.register_process(
            #         process_id=f"streamlink_{stream.id}_{segment_info['segment_count']}",
            #         process_type=ProcessType.STREAMLINK,
            #         pid=process.pid,
            #         command=' '.join(cmd),
            #         streamer_id=stream.streamer_id,
            #         stream_id=stream.id,
            #         metadata={
            #             'segment_path': segment_path,
            #             'segment_count': segment_info['segment_count'],
            #             'quality': quality
            #         }
            #     )

            logger.info(
                f"Started segment recording for stream {stream.id} with PID {process.pid}"
            )

            if _monitor_handoff:
                return process

            # Send Apprise notification for recording_started (NEW)
            try:
                notification_service = self._get_external_notification_service()

                await notification_service.send_recording_notification(
                    streamer_name=streamer_name,
                    event_type="recording_started",
                    details={
                        "quality": quality,
                        "stream_title": stream.title or "N/A",
                        "category": stream.category_name or "N/A",
                    },
                )

                logger.info(
                    f"📧 Apprise notification sent: recording_started for {streamer_name}"
                )

            except Exception as apprise_error:
                logger.error(
                    f"Failed to send Apprise notification for recording_started: {apprise_error}"
                )

            return process

        except Exception as e:
            logger.error(
                "Failed to start segment recording for stream %s (%s)",
                stream.id,
                type(e).__name__,
                exc_info=True,
            )
            raise ProcessError("Failed to start segment recording") from e

    async def _monitor_long_stream(
        self,
        stream: "Stream | RecordingStream",
        segment_info: "SegmentInfo",
        quality: str,
    ) -> None:
        """Monitor a long stream and handle segmentation"""
        process_id = f"stream_{stream.id}"

        try:
            while process_id in self.active_processes:
                await asyncio.sleep(min(self.monitor_interval_seconds, 10))

                if segment_info.get("upstream_channel_key"):
                    heartbeat_ok = await self.upstream_coordinator.heartbeat(
                        channel_key=segment_info["upstream_channel_key"],
                        generation=segment_info["upstream_generation"],
                    )
                    if not heartbeat_ok:
                        logger.warning(
                            "Recording lease heartbeat was fenced for stream %s",
                            stream.id,
                        )
                        break
                    # Priority refresh/requeue is intentionally dormant. The
                    # compatibility API and DB values remain intact, but stored
                    # values cannot trigger a process handoff from this loop.
                    # Former activation path, retained fully but inactive:
                    # current_priority, _anonymous_available = (
                    #     self._recording_auth_options(stream)
                    # )
                    # if current_priority != segment_info.get(
                    #     "twitch_auth_priority", 0
                    # ):
                    #     updated = (
                    #         await self.upstream_coordinator.update_auth_priority(
                    #             channel_key=segment_info[
                    #                 "upstream_channel_key"
                    #             ],
                    #             generation=segment_info[
                    #                 "upstream_generation"
                    #             ],
                    #             priority=current_priority,
                    #         )
                    #     )
                    #     segment_info["twitch_auth_priority"] = (
                    #         updated.auth_priority
                    #     )
                    #     segment_info["auth_handoff_reason"] = (
                    #         updated.handoff_reason
                    #     )
                    try:
                        auth_transition = (
                            await self.upstream_coordinator.begin_auth_transition(
                                channel_key=segment_info["upstream_channel_key"],
                                generation=segment_info["upstream_generation"],
                            )
                        )
                    except LookupError:
                        auth_transition = None
                    except PermissionError:
                        auth_transition = None
                    if auth_transition is not None:
                        rotated = await self._rotate_segment(
                            stream,
                            segment_info,
                            quality,
                            auth_transition=auth_transition,
                        )
                        if not rotated:
                            logger.error(
                                "Authentication handoff failed for stream %s",
                                stream.id,
                            )
                        continue

                # Check if we need to start a new segment
                should_rotate = await self._should_rotate_segment(segment_info)

                if should_rotate:
                    logger.info(f"Rotating segment for stream {stream.id}")
                    rotated = await self._rotate_segment(stream, segment_info, quality)
                    if not rotated:
                        logger.error(
                            f"Segment rotation failed for stream {stream.id}; "
                            "current process ownership retained"
                        )

        except asyncio.CancelledError:
            logger.info(f"Long stream monitoring cancelled for stream {stream.id}")
        except Exception as e:
            logger.error(
                f"Error in long stream monitoring for stream {stream.id}: {e}",
                exc_info=True,
            )

    async def _should_rotate_segment(self, segment_info: "SegmentInfo") -> bool:
        """Check if we should start a new segment"""
        try:
            # Check duration
            duration = datetime.now() - segment_info["segment_start_time"]
            if duration >= timedelta(hours=self.segment_duration_hours):
                logger.info(f"Segment duration limit reached: {duration}")
                return True

            # Check file size
            current_path = segment_info["current_segment_path"]
            if await async_file.exists(current_path):
                file_size_gb = await async_file.getsize(current_path) / (1024**3)
                if file_size_gb >= self.max_file_size_gb:
                    logger.info(
                        f"Segment file size limit reached: {file_size_gb:.2f} GB"
                    )
                    return True

            return False

        except Exception as e:
            logger.error(f"Error checking segment rotation: {e}", exc_info=True)
            return False

    async def _rotate_segment(
        self,
        stream: "Stream | RecordingStream",
        segment_info: "SegmentInfo",
        quality: str,
        *,
        auth_transition: "TwitchAuthTransition | None" = None,
    ) -> bool:
        """Rotate to a new segment file"""
        process_id = f"stream_{stream.id}"
        rotation_locks = getattr(self, "rotation_locks", None)
        if rotation_locks is None:
            rotation_locks = self.rotation_locks = {}
        rotation_lock = rotation_locks.setdefault(process_id, asyncio.Lock())
        captured_process = self.active_processes.get(process_id)

        if captured_process is None:
            return False

        async with rotation_lock:
            if self.active_processes.get(process_id) is not captured_process:
                return False

            upstream_channel_key = segment_info.get("upstream_channel_key")
            rotation_generation = None
            replacement_process = None
            rotation_succeeded = False
            failure_reason = "rotation_failed"
            previous_anonymous = segment_info.get("auth_fallback_to_anonymous", False)
            try:
                if upstream_channel_key:
                    try:
                        if auth_transition is None:
                            begin_task = asyncio.create_task(
                                self.upstream_coordinator.begin_rotation(
                                    channel_key=upstream_channel_key,
                                    generation=segment_info["upstream_generation"],
                                )
                            )
                            try:
                                rotation = await asyncio.shield(begin_task)
                            except asyncio.CancelledError:
                                rotation = await begin_task
                                rotation_generation = rotation.generation
                                segment_info["upstream_generation"] = (
                                    rotation.generation
                                )
                                segment_info["upstream_rotation_generation"] = (
                                    rotation.generation
                                )
                                raise
                        else:
                            rotation = auth_transition.reservation
                        rotation_generation = rotation.generation
                        segment_info["upstream_generation"] = rotation.generation
                        segment_info["upstream_rotation_generation"] = (
                            rotation.generation
                        )
                        await self.upstream_coordinator.assert_stop_authorized(
                            channel_key=upstream_channel_key,
                            generation=rotation.generation,
                            process_pid=captured_process.pid,
                            process_group_id=segment_info["upstream_process_group_id"],
                            process_start_fingerprint=segment_info[
                                "upstream_process_start_fingerprint"
                            ],
                        )
                    except asyncio.CancelledError:
                        raise
                    except Exception as coordinator_error:
                        logger.error(
                            "Segment rotation fencing failed for stream %s (%s)",
                            stream.id,
                            type(coordinator_error).__name__,
                        )
                        return False

                wait_timeout = ASYNC_DELAYS.RECORDING_ERROR_RECOVERY
                if captured_process.returncode is None:
                    if upstream_channel_key:
                        stopped = await self._terminate_process_group(
                            captured_process,
                            segment_info["upstream_process_group_id"],
                            wait_timeout,
                            segment_info["upstream_process_start_fingerprint"],
                        )
                        if not stopped:
                            return False
                    else:
                        captured_process.terminate()
                        logger.debug(f"Sent SIGTERM to stream {stream.id} process")
                        try:
                            await asyncio.wait_for(
                                captured_process.wait(), timeout=wait_timeout
                            )
                        except TimeoutError:
                            captured_process.kill()
                            logger.debug(f"Sent SIGKILL to stream {stream.id} process")
                            await asyncio.wait_for(
                                captured_process.wait(), timeout=wait_timeout
                            )
                else:
                    await asyncio.wait_for(
                        captured_process.wait(), timeout=wait_timeout
                    )

                if captured_process.returncode is None:
                    logger.error(
                        f"Segment rotation could not confirm exit for stream {stream.id}; "
                        "retaining current ownership"
                    )
                    return False

                async with self.lock:
                    if self.active_processes.get(process_id) is not captured_process:
                        return False
                    del self.active_processes[process_id]
                segment_info["segment_count"] += 1
                base_path = Path(segment_info["base_output_path"])
                segment_filename = f"{base_path.stem}{self.SEGMENT_PART_IDENTIFIER}{segment_info['segment_count']:03d}.ts"
                next_segment_path = Path(segment_info["segment_dir"]) / segment_filename
                segment_info["current_segment_path"] = str(next_segment_path)
                segment_info["segment_start_time"] = datetime.now()
                if auth_transition is not None:
                    segment_info["auth_fallback_to_anonymous"] = (
                        auth_transition.action == "demote"
                    )

                failure_reason = "rotation_start_failed"
                try:
                    replacement_process = await self._start_segment(
                        stream, str(next_segment_path), quality, segment_info
                    )
                except asyncio.CancelledError:
                    raise
                except Exception as start_error:
                    logger.error(
                        f"Failed to start rotated segment for stream {stream.id} "
                        f"({type(start_error).__name__})"
                    )
                    return False

                if not replacement_process:
                    logger.error(f"Failed to start new segment for stream {stream.id}")
                    return False

                if upstream_channel_key:
                    failure_reason = "rotation_handoff_failed"
                    try:
                        handoff_kwargs: RotationHandoff = {
                            "channel_key": upstream_channel_key,
                            "generation": segment_info["upstream_generation"],
                            "process_pid": replacement_process.pid,
                            "process_group_id": replacement_process.pid,
                            "purpose": "RECORDING",
                        }
                        if auth_transition is not None:
                            handoff_kwargs["auth_key"] = (
                                None
                                if auth_transition.action == "demote"
                                else AUTHENTICATED_TWITCH_ACCOUNT
                            )
                        handoff_task = asyncio.create_task(
                            self.upstream_coordinator.handoff_rotation(**handoff_kwargs)
                        )
                        try:
                            handoff = await asyncio.shield(handoff_task)
                        except asyncio.CancelledError:
                            handoff = await handoff_task
                            assert handoff.process_group_id is not None
                            assert handoff.process_start_fingerprint is not None
                            segment_info["upstream_generation"] = handoff.generation
                            segment_info["upstream_process_group_id"] = (
                                handoff.process_group_id
                            )
                            segment_info["upstream_process_start_fingerprint"] = (
                                handoff.process_start_fingerprint
                            )
                            segment_info.pop("upstream_rotation_generation", None)
                            raise
                        assert handoff.process_group_id is not None
                        assert handoff.process_start_fingerprint is not None
                        segment_info["upstream_generation"] = handoff.generation
                        segment_info["upstream_process_group_id"] = (
                            handoff.process_group_id
                        )
                        segment_info["upstream_process_start_fingerprint"] = (
                            handoff.process_start_fingerprint
                        )
                        segment_info.pop("upstream_rotation_generation", None)
                    except asyncio.CancelledError:
                        raise
                    except Exception as coordinator_error:
                        logger.error(
                            "Segment rotation handoff failed for stream %s (%s)",
                            stream.id,
                            type(coordinator_error).__name__,
                        )
                        return False

                rotation_succeeded = True
                logger.info(
                    f"Successfully rotated to segment {segment_info['segment_count']} "
                    f"for stream {stream.id}"
                )
                return True
            except asyncio.CancelledError:
                failure_reason = "rotation_cancelled"
                raise
            except Exception as process_error:
                logger.error(
                    f"Segment rotation could not stop stream {stream.id} process "
                    f"({type(process_error).__name__}); retaining current ownership"
                )
                return False
            finally:
                if rotation_generation is not None and not rotation_succeeded:
                    segment_info["auth_fallback_to_anonymous"] = previous_anonymous
                    rolled_back = False
                    if auth_transition is not None:
                        rollback_task = asyncio.create_task(
                            self._rollback_failed_auth_transition(
                                stream,
                                quality,
                                process_id,
                                replacement_process,
                                segment_info,
                                previous_anonymous,
                            )
                        )
                        try:
                            rolled_back = await asyncio.shield(rollback_task)
                        except asyncio.CancelledError:
                            rolled_back = await rollback_task
                    if not rolled_back:
                        await self._cleanup_failed_rotation(
                            process_id,
                            captured_process,
                            replacement_process,
                            segment_info,
                            failure_reason,
                            wait_timeout=ASYNC_DELAYS.RECORDING_ERROR_RECOVERY,
                        )

    async def _rollback_failed_auth_transition(
        self,
        stream: "Stream | RecordingStream",
        quality: str,
        process_id: str,
        replacement_process: asyncio.subprocess.Process | None,
        segment_info: "SegmentInfo",
        previous_anonymous: bool,
    ) -> bool:
        """Restore the prior mode after a failed fenced auth handoff."""
        try:
            if (
                replacement_process is not None
                and replacement_process.returncode is None
            ):
                identity = await self.upstream_coordinator.inspect_process_identity(
                    replacement_process.pid
                )
                stopped = await self._terminate_process_group(
                    replacement_process,
                    identity.process_group_id,
                    ASYNC_DELAYS.RECORDING_ERROR_RECOVERY,
                    identity.fingerprint,
                )
                if not stopped:
                    return False
            async with self.lock:
                if self.active_processes.get(process_id) is replacement_process:
                    self.active_processes.pop(process_id, None)
            segment_info["auth_fallback_to_anonymous"] = previous_anonymous
            rollback_process = await self._start_segment(
                stream,
                segment_info["current_segment_path"],
                quality,
                segment_info,
            )
            if rollback_process is None:
                return False
            identity = await self.upstream_coordinator.inspect_process_identity(
                rollback_process.pid
            )
            restored = await self.upstream_coordinator.handoff_rotation(
                channel_key=segment_info["upstream_channel_key"],
                generation=segment_info["upstream_generation"],
                process_pid=rollback_process.pid,
                process_group_id=identity.process_group_id,
                process_started_at=identity.started_at,
                process_start_fingerprint=identity.fingerprint,
                purpose="RECORDING",
                auth_key=(None if previous_anonymous else AUTHENTICATED_TWITCH_ACCOUNT),
                transition_failure_reason="auth_handoff_failed",
            )
            assert restored.process_group_id is not None
            assert restored.process_start_fingerprint is not None
            segment_info["upstream_generation"] = restored.generation
            segment_info["upstream_process_group_id"] = restored.process_group_id
            segment_info["upstream_process_start_fingerprint"] = (
                restored.process_start_fingerprint
            )
            segment_info["auth_handoff_reason"] = restored.handoff_reason
            segment_info.pop("upstream_rotation_generation", None)
            return True
        except Exception as rollback_error:
            logger.error(
                "Authentication handoff rollback failed for stream %s (%s)",
                stream.id,
                type(rollback_error).__name__,
            )
            return False

    async def _cleanup_failed_rotation(
        self,
        process_id: str,
        captured_process: asyncio.subprocess.Process,
        replacement_process: asyncio.subprocess.Process | None,
        segment_info: "SegmentInfo",
        reason: str,
        *,
        wait_timeout: float,
    ) -> None:
        channel_key = segment_info["upstream_channel_key"]
        generation = segment_info["upstream_generation"]
        cleanup_complete = False
        try:
            tracked_process = self.active_processes.get(process_id)
            # A failed auth rollback can replace the first failed replacement
            # before its own fenced handoff fails. Always clean up the currently
            # tracked child in that case; otherwise the rollback child survives
            # after the rotating lease is released.
            process: asyncio.subprocess.Process | None
            if tracked_process not in (
                None,
                captured_process,
                replacement_process,
            ):
                process = tracked_process
            else:
                process = replacement_process or tracked_process
            if process is not None and process.returncode is None:
                if process is captured_process:
                    process_group_id = segment_info["upstream_process_group_id"]
                    fingerprint = segment_info["upstream_process_start_fingerprint"]
                else:
                    identity = await self.upstream_coordinator.inspect_process_identity(
                        process.pid
                    )
                    process_group_id = identity.process_group_id
                    fingerprint = identity.fingerprint
                try:
                    await self.upstream_coordinator.assert_stop_authorized(
                        channel_key=channel_key,
                        generation=generation,
                        process_pid=process.pid,
                        process_group_id=process_group_id,
                        process_start_fingerprint=fingerprint,
                    )
                except PermissionError:
                    if process is captured_process:
                        return
                    await self.upstream_coordinator.assert_rotation_replacement_cleanup_authorized(
                        channel_key=channel_key,
                        generation=generation,
                        process_pid=process.pid,
                        process_group_id=process_group_id,
                        process_start_fingerprint=fingerprint,
                    )
                cleanup_complete = await self._terminate_process_group(
                    process,
                    process_group_id,
                    wait_timeout,
                    fingerprint,
                )
                if cleanup_complete:
                    async with self.lock:
                        if self.active_processes.get(process_id) is process:
                            del self.active_processes[process_id]
            elif process is not None:
                await process.wait()
                async with self.lock:
                    if self.active_processes.get(process_id) is process:
                        del self.active_processes[process_id]
                cleanup_complete = True
            else:
                cleanup_complete = True
        except OSError, ProcessLookupError, KeyError, AttributeError, PermissionError:
            return
        if cleanup_complete:
            if process is not None:
                self._release_streamlink_output_secrets(process)
            await self.upstream_coordinator.release(
                channel_key=channel_key,
                generation=generation,
                reason=reason,
            )
            segment_info.pop("upstream_rotation_generation", None)

    def _get_recording_database_service(self) -> "RecordingDatabaseService":
        from app.services.recording.recording_database_service import (
            RecordingDatabaseService,
        )

        service = getattr(self, "_database_service", None)
        if service is None:
            service = RecordingDatabaseService(
                session_factory=getattr(
                    getattr(self, "config_manager", None), "_session_factory", None
                )
            )
        return service

    def _get_external_notification_service(self) -> "ExternalNotificationService":
        from app.services.notifications.external_notification_service import (
            ExternalNotificationService,
        )

        config = getattr(self, "config_manager", None)
        factory = getattr(config, "_session_factory", None)
        settings = getattr(config, "_settings", None)
        if factory is None and settings is None:
            return ExternalNotificationService()
        return ExternalNotificationService(session_factory=factory, settings=settings)

    async def monitor_process(self, process: asyncio.subprocess.Process) -> int:
        """Monitor a recording process until completion with failure detection

        Args:
            process: The process to monitor

        Returns:
            Exit code of the process (0 if segmented recording completed successfully)
        """
        from app.utils.async_db_utils import run_in_thread_pool

        known_secrets = self._get_streamlink_output_secrets(process)
        try:
            # Find if this is a segmented recording
            process_id = None
            segment_info = None

            async with self.lock:
                for pid, proc in self.active_processes.items():
                    if proc == process:
                        process_id = pid
                        break

            if process_id and process_id in self.long_stream_processes:
                segment_info = self.long_stream_processes[process_id]

            stdout, stderr = await self._collect_streamlink_output(process)
            await self._release_tracked_process(process, already_reaped=True)
            logging_service = getattr(self, "logging_service", None)
            if logging_service:
                await run_in_thread_pool(
                    logging_service.log_streamlink_output,
                    process_id or "unknown",
                    stdout,
                    stderr,
                    process.returncode,
                    known_secrets=known_secrets,
                )

            startup_handoff = (
                segment_info.get("auth_startup_handoff") if segment_info else None
            )
            should_retry_anonymously = (
                segment_info is not None
                and startup_handoff is not None
                and startup_handoff["process"] is process
                and process.returncode is not None
                and not await run_in_thread_pool(
                    self._segment_has_recording_data,
                    segment_info["current_segment_path"],
                )
                and is_twitch_auth_rejection(
                    "\n".join(
                        (
                            sanitize_streamlink_output(stdout, known_secrets),
                            sanitize_streamlink_output(stderr, known_secrets),
                        )
                    )
                )
            )

            if should_retry_anonymously:
                assert process_id is not None and segment_info is not None
                assert startup_handoff is not None
                rotation_locks = getattr(self, "rotation_locks", None)
                if rotation_locks is None:
                    rotation_locks = self.rotation_locks = {}
                rotation_lock = rotation_locks.setdefault(process_id, asyncio.Lock())

                async with rotation_lock:
                    async with self.lock:
                        if (
                            self.active_processes.get(process_id) is not process
                            or self.long_stream_processes.get(process_id)
                            is not segment_info
                        ):
                            return process.returncode or 0
                    segment_info.pop("auth_startup_handoff", None)
                    segment_info["auth_fallback_to_anonymous"] = True
                    stored_version = startup_handoff["stored_version"]
                    if stored_version is not None:
                        try:
                            await self._get_twitch_token_service().invalidate_recording_token(
                                stored_version
                            )
                        except Exception:
                            logger.warning(
                                "Could not invalidate runtime-rejected Twitch token"
                            )
                    if segment_info.get("upstream_channel_key"):
                        await self._replace_startup_reservation_with_anonymous(
                            segment_info
                        )
                    self._release_streamlink_output_secrets(process)
                    logger.warning(
                        "TWITCH_AUTH_FALLBACK_TO_H264 "
                        "reason=streamlink_auth_rejection source=%s attempt=2",
                        startup_handoff["source"] or "unknown",
                    )
                    replacement = await self._start_segment(
                        startup_handoff["stream"],
                        segment_info["current_segment_path"],
                        startup_handoff["quality"],
                        segment_info,
                        token_resolution=None,
                        _monitor_handoff=True,
                        _handoff_owner=process,
                        _proxy_settings=startup_handoff["proxy_settings"],
                        _supported_codecs=startup_handoff["supported_codecs"],
                    )
                if replacement is None:
                    raise ProcessError("Anonymous recording replacement did not start")
                # The replacement's completion needs the same rotation lock.
                return await self.monitor_process(replacement)

            # Handle segmented vs normal recording completion
            if segment_info:
                assert process_id is not None
                rotation_locks = getattr(self, "rotation_locks", None)
                if rotation_locks is None:
                    rotation_locks = self.rotation_locks = {}
                rotation_lock = rotation_locks.setdefault(process_id, asyncio.Lock())

                async with rotation_lock:
                    async with self.lock:
                        if self.active_processes.get(process_id) is not process:
                            if (
                                published := segment_info.get("publication_succeeded")
                            ) is not None:
                                return 0 if published else -1
                            return process.returncode or 0
                        del self.active_processes[process_id]

                    try:
                        # Claim the exact owner before finalization so rotation
                        # cannot replace it.
                        logger.info(
                            "Segmented capture exited for stream "
                            f"{segment_info['stream_id']}"
                        )
                        published = await self._finalize_segmented_recording(
                            segment_info
                        )
                        segment_info["publication_succeeded"] = published
                        if segment_info.get("upstream_channel_key"):
                            await self.upstream_coordinator.release(
                                channel_key=segment_info["upstream_channel_key"],
                                generation=segment_info["upstream_generation"],
                                reason="recording_process_exited",
                            )
                        return 0 if published else -1
                    finally:
                        async with self.lock:
                            if (
                                self.long_stream_processes.get(process_id)
                                is segment_info
                            ):
                                del self.long_stream_processes[process_id]
            else:
                # Normal single-file recording
                # CRITICAL: Detect recording failure and update database
                if process.returncode != 0:
                    logger.error(
                        f"🚨 Recording process failed with exit code {process.returncode} (PID: {process.pid})"
                    )

                    # Extract error message from stderr
                    error_message = "Unknown error"
                    failure_reason = "streamlink_crash"

                    if stderr:
                        stderr_text = stderr.decode("utf-8", errors="replace")
                        # Parse common failure reasons
                        if (
                            "ProxyError" in stderr_text
                            or "Tunnel connection failed" in stderr_text
                        ):
                            failure_reason = "proxy_error"
                            error_message = (
                                "Proxy connection failed (500 Internal Server Error)"
                            )
                        elif "Unable to open URL" in stderr_text:
                            failure_reason = "stream_unavailable"
                            error_message = "Stream unavailable or ended"
                        elif "No playable streams found" in stderr_text:
                            failure_reason = "no_streams"
                            error_message = "No playable streams found"
                        else:
                            error_message = (
                                f"Streamlink exited with code {process.returncode}"
                            )

                    # Update database with error information
                    await self._record_failure_in_database(
                        process_id, error_message, failure_reason
                    )

                    # Broadcast WebSocket error notification
                    await self._notify_recording_failed(process_id, error_message)

                else:
                    logger.info(
                        f"✅ Recording process completed successfully (PID: {process.pid})"
                    )

                    # Send Apprise notification for recording_completed (NEW - non-segmented)
                    try:
                        stream_id = (
                            process_id.split("_")[1]
                            if process_id and "_" in process_id
                            else None
                        )
                        if stream_id:
                            await self._get_external_notification_service().send_recording_completion(
                                int(stream_id)
                            )
                    except Exception as apprise_error:
                        logger.error(
                            "Recording completion notification failed (%s)",
                            type(apprise_error).__name__,
                        )

                return process.returncode or 0

        except Exception as e:
            logger.error(f"Error monitoring process {process.pid}: {e}", exc_info=True)
            return -1
        finally:
            # Cleanup
            await self._cleanup_process(process)

    async def _finalize_segmented_recording(
        self, segment_info: "SegmentInfo", *, recovering: bool = False
    ) -> bool:
        """Publish the concatenated TS before admitting work or removing sources."""
        if "final_output_path" in segment_info:
            return True
        segment_dir = Path(segment_info["segment_dir"])
        pending_path = segment_dir / Path(segment_info["base_output_path"]).name
        early_completion = bool(segment_info.get("completed_during_startup"))
        interrupted_before_move = False
        staging: tempfile.TemporaryDirectory[str] | None = None
        try:
            logger.info(
                f"Finalizing segmented recording for stream {segment_info['stream_id']}"
            )

            # Cancel monitoring task
            if segment_info["monitor_task"]:
                segment_info["monitor_task"].cancel()

            from app.utils.async_db_utils import run_in_thread_pool

            if early_completion:
                # Recovery reads top-level *.ts files as original segments.
                # Keep our derived TS and concat list in a private directory,
                # even if shutdown interrupts FFmpeg before the move.
                staging = tempfile.TemporaryDirectory(
                    dir=segment_dir,
                    prefix=".early-completion-",
                    ignore_cleanup_errors=True,
                )
            work_dir = Path(staging.name) if staging is not None else segment_dir

            def prepare() -> tuple[list[str], Path]:
                if segment_dir.exists():
                    # Early admission validated exactly one owned part. The
                    # regular path still includes prior-session segments.
                    all_ts_files = (
                        [Path(segment_info["current_segment_path"])]
                        if early_completion
                        else sorted(
                            segment_dir.glob("*_part*.ts"), key=lambda path: path.name
                        )
                    )
                    segment_files = [
                        str(path)
                        for path in all_ts_files
                        if path.exists() and path.stat().st_size > 0
                    ]
                    logger.info(
                        f"📦 Found {len(segment_files)} segment files in directory "
                        f"(tracked: {len(segment_info['total_segments'])}, from disk: {len(all_ts_files)})"
                    )
                else:
                    logger.warning(
                        "Segment directory not found, using tracked segments only"
                    )
                    segment_files = [
                        segment["path"]
                        for segment in segment_info["total_segments"]
                        if Path(segment["path"]).exists()
                        and Path(segment["path"]).stat().st_size > 0
                    ]
                concat_list_path = work_dir / "concat_list.txt"
                if segment_files:
                    with open(concat_list_path, "w") as file:
                        for segment_file in segment_files:
                            if early_completion:
                                segment_file = str(
                                    Path(segment_file).absolute()
                                ).replace("'", "'\\''")
                            file.write(f"file '{segment_file}'\n")
                return segment_files, concat_list_path

            segment_files, concat_list_path = await run_in_thread_pool(prepare)
            if not segment_files:
                logger.error(
                    f"No valid segment files found for stream {segment_info['stream_id']}"
                )
                return False

            # Use FFmpeg to concatenate segments
            # Concatenate inside the owned segment directory; never truncate
            # an existing destination before collision resolution/publication.
            output_path = work_dir / f".{pending_path.name}.concat"
            cmd = [
                "ffmpeg",
                "-f",
                "concat",
                "-safe",
                "0",
                "-i",
                str(concat_list_path),
                "-c",
                "copy",
                "-f",
                "mpegts",
                "-y",
                str(output_path),
            ]

            logger.info(
                f"Concatenating {len(segment_files)} segments for stream {segment_info['stream_id']}"
            )
            async with media_process(*cmd) as (process, output):
                _, stderr = await output.wait()

            if process.returncode != 0:
                logger.error(
                    f"Failed to concatenate segments: {stderr.decode('utf-8', errors='replace')[:500]}"
                )
                return False
            if early_completion:
                segment_info["startup_publication_started"] = True
            publication = asyncio.create_task(
                self._finish_segment_publication(
                    segment_info,
                    output_path,
                    tuple(segment_files) if recovering else None,
                    staging=staging,
                )
            )
            try:
                await asyncio.shield(publication)
            except asyncio.CancelledError:
                # The worker may already have published the file. Settle that
                # publication before relinquishing the capture's rotation lock.
                while not publication.done():
                    try:
                        await asyncio.shield(publication)
                    except asyncio.CancelledError:
                        continue
                publication.result()
                raise
        except asyncio.CancelledError:
            interrupted_before_move = early_completion and not segment_info.get(
                "startup_publication_started"
            )
            raise
        except Exception as e:
            logger.error(f"Error finalizing segmented recording: {e}", exc_info=True)
        finally:
            if staging is not None:
                staging.cleanup()
            recording_id = segment_info.get("recording_id")
            if (
                not interrupted_before_move
                and "final_output_path" not in segment_info
                and recording_id is not None
            ):
                database = getattr(self, "_database_service", None)
                if database is not None:
                    await database.mark_segment_publication_failed(
                        recording_id, str(pending_path)
                    )
        return "final_output_path" in segment_info

    async def _finish_segment_publication(
        self,
        segment_info: "SegmentInfo",
        stage: Path,
        recovered_sources: tuple[str, ...] | None,
        *,
        staging: tempfile.TemporaryDirectory[str] | None = None,
    ) -> None:
        from app.utils.async_db_utils import run_in_thread_pool

        await self._move_concatenated_file_to_parent(segment_info, stage=stage)
        if staging is not None:
            staging.cleanup()
        final_path = segment_info.get("final_output_path")
        if final_path is None:
            return
        try:
            started = segment_info.get("segment_start_time")
            duration = (
                int((datetime.now(started.tzinfo) - started).total_seconds())
                if started
                else 0
            )
            await self._get_external_notification_service().send_recording_completion(
                segment_info["stream_id"],
                output_path=final_path,
                duration_seconds=duration,
            )
        except Exception as error:
            logger.error(
                "Recording completion notification failed (%s)", type(error).__name__
            )
        await self._trigger_post_processing_for_segmented_recording(segment_info)
        if recovered_sources is None:
            await self._cleanup_segments(segment_info)
        else:
            await run_in_thread_pool(
                self._cleanup_segment_files,
                segment_info["segment_dir"],
                recovered_sources,
            )

    async def retry_segment_publication(
        self, recording_id: int, stream_id: int
    ) -> bool:
        """Revalidate an exited capture under the same lock as stop/monitor."""
        process_id = f"stream_{stream_id}"
        async with self.rotation_locks.setdefault(process_id, asyncio.Lock()):
            if (
                process_id in self.active_processes
                or process_id in self.long_stream_processes
            ):
                return False
            database = self._database_service
            if database is None:
                return False
            recording = await database.get_recording_by_id(recording_id)
            if (
                recording is None
                or recording.stream_id != stream_id
                or not recording.path
                or recording.failure_reason != SEGMENT_PUBLICATION_FAILED
            ):
                return False
            info: SegmentInfo = {
                "recording_id": recording_id,
                "stream_id": stream_id,
                "base_output_path": recording.path,
                "segment_dir": str(Path(recording.path).parent),
                "monitor_task": None,
                "total_segments": [],
                "current_segment_path": "",
                "segment_count": 0,
                "segment_start_time": recording.start_time,
            }
            return await self._finalize_segmented_recording(info, recovering=True)

    async def _move_concatenated_file_to_parent(
        self, segment_info: "SegmentInfo", *, stage: Path | None = None
    ) -> None:
        """Promote the TS and persist its path before exposing final_output_path."""
        from app.utils.async_db_utils import run_in_thread_pool

        final_path = await run_in_thread_pool(
            self._move_concatenated_file,
            segment_info["segment_dir"],
            segment_info["base_output_path"],
            stage,
        )
        if final_path is None:
            return
        database = getattr(self, "_database_service", None)
        recording_id = segment_info.get("recording_id")
        if stage is not None and database is not None and recording_id is not None:
            try:
                await database.update_recording_status(
                    recording_id, "completed", path=final_path
                )
            except Exception:
                # Only undo the new publication if the catalogue did not commit it.
                recording = await database.get_recording_by_id(recording_id)
                if (
                    recording is None
                    or recording.status != "completed"
                    or recording.path != final_path
                ):
                    await run_in_thread_pool(Path(final_path).unlink, missing_ok=True)
                    raise
        segment_info["final_output_path"] = final_path

    @staticmethod
    def _move_concatenated_file(
        segment_directory: str, output_path: str, stage: Path | None = None
    ) -> str | None:
        try:
            segment_dir = Path(segment_directory)
            parent_dir = segment_dir.parent
            concatenated_file = stage if stage is not None else Path(output_path)

            # Create new filename in parent directory
            final_path = parent_dir / Path(output_path).name

            if concatenated_file.stat().st_size == 0:
                return None
            if concatenated_file == final_path:
                return str(final_path)
            try:
                final_path = ProcessManager._publish_without_overwrite(
                    concatenated_file, final_path
                )
            except OSError as error:
                if error.errno != errno.EXDEV:
                    raise
                # Across mounts, copy privately on the destination filesystem.
                with tempfile.TemporaryDirectory(
                    prefix=".segment-publish-",
                    dir=parent_dir,
                    ignore_cleanup_errors=True,
                ) as stage_dir:
                    stage = Path(stage_dir) / "capture"
                    shutil.copyfile(concatenated_file, stage)
                    final_path = ProcessManager._publish_without_overwrite(
                        stage, final_path
                    )

            try:
                concatenated_file.unlink()
            except OSError:
                logger.warning(
                    "Published %s but could not remove stage %s",
                    final_path,
                    concatenated_file,
                )
            return str(final_path)

        except Exception as e:
            logger.error(f"Error moving concatenated file: {e}", exc_info=True)
        return None

    @staticmethod
    def _publish_without_overwrite(source: Path, destination: Path) -> Path:
        # A link publishes the complete inode or leaves the destination untouched.
        candidate = destination
        counter = 0
        while True:
            # A previous capture may have left its MP4 or sidecars but no TS.
            if not any(
                os.path.lexists(candidate.with_name(candidate.stem + suffix))
                for suffix in (".mp4", *RECORDING_SIDECAR_SUFFIXES)
            ):
                try:
                    os.link(source, candidate)
                    return candidate
                except FileExistsError:
                    pass
            counter += 1
            candidate = destination.with_stem(f"{destination.stem}_copy{counter}")

    async def _trigger_post_processing_for_segmented_recording(
        self, segment_info: "SegmentInfo"
    ) -> None:
        """Trigger post-processing for the segmented recording using injected callback"""
        output_path = segment_info.get("final_output_path")
        if output_path is None:
            return
        try:
            stream_id = segment_info["stream_id"]
            # Get recording_id from segment_info if available
            recording_id = segment_info.get("recording_id")

            if self.post_processing_callback and recording_id:
                # Use the injected callback to trigger post-processing with correct recording_id
                await self.post_processing_callback(recording_id, output_path)
                logger.info(
                    f"Triggered post-processing for segmented recording {recording_id} (stream {stream_id}) via callback"
                )
            else:
                # Fallback to direct service access (with circular import handling)
                logger.warning(
                    "No post-processing callback available or recording_id missing, using fallback method"
                )
                await self._fallback_trigger_post_processing(
                    stream_id, output_path, recording_id
                )

        except Exception as e:
            logger.error(
                f"Error triggering post-processing for segmented recording: {e}",
                exc_info=True,
            )

    async def _fallback_trigger_post_processing(
        self, stream_id: int, output_path: str, recording_id: Optional[int] = None
    ) -> None:
        """Fallback method for post-processing when no callback is injected"""
        try:
            # Import here to avoid circular imports (only used as fallback)
            from app.routes.recording import get_recording_service

            # Get recording service and orchestrator
            recording_service = get_recording_service()
            if recording_service and recording_service.orchestrator:
                # If recording_id is not provided, try to find it by stream_id
                if not recording_id:
                    # Look for active recording for this specific stream with path validation
                    recordings = await recording_service.orchestrator.database_service.get_recordings_by_status(
                        "recording"
                    )
                    candidate_recording_id: Optional[int] = None

                    # First pass: try to find recording that matches both stream_id and path proximity
                    for recording in recordings:
                        if recording.stream_id == stream_id:
                            # Validate this recording actually belongs to the correct stream by checking the output path
                            try:
                                # Get stream data to verify streamer
                                stream_data = await recording_service.orchestrator.database_service.get_stream_by_id(
                                    recording.stream_id
                                )
                                if stream_data:
                                    streamer_data = await recording_service.orchestrator.database_service.get_streamer_by_id(
                                        stream_data.streamer_id
                                    )
                                    if streamer_data:
                                        # Check if output_path contains the correct streamer name
                                        output_path_obj = Path(output_path)
                                        if (
                                            streamer_data.username.lower()
                                            in str(output_path_obj).lower()
                                        ):
                                            candidate_recording_id = recording.id
                                            logger.info(
                                                f"Found matching recording {recording.id} for stream {stream_id} with path validation"
                                            )
                                            break
                                        else:
                                            logger.warning(
                                                f"Recording {recording.id} belongs to stream {stream_id} but path {output_path} doesn't match streamer {streamer_data.username}"
                                            )
                            except Exception as e:
                                logger.warning(
                                    f"Error validating recording {recording.id}: {e}"
                                )

                    # If no validated candidate found, fall back to first match (with warning)
                    if not candidate_recording_id:
                        logger.warning(
                            f"No path-validated recording found for stream {stream_id}, falling back to first match"
                        )
                        for recording in recordings:
                            if recording.stream_id == stream_id:
                                candidate_recording_id = recording.id
                                break

                    recording_id = candidate_recording_id

                if recording_id:
                    # Get recording data using correct recording_id
                    recording_data = await recording_service.orchestrator.database_service.get_recording_by_id(
                        recording_id
                    )
                    if recording_data:
                        # Update recording status using correct recording_id
                        await recording_service.orchestrator.database_service.update_recording_status(
                            recording_id=recording_id,
                            status="completed",
                            path=output_path,  # Use actual recording_id
                        )

                        # Get additional data needed for post-processing
                        stream_data = await recording_service.orchestrator.database_service.get_stream_by_id(
                            recording_data.stream_id
                        )
                        if stream_data:
                            streamer_data = await recording_service.orchestrator.database_service.get_streamer_by_id(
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
                                    "recording_id": recording_id,  # Use correct recording_id
                                }

                                # Use the public enqueue_post_processing method with correct recording_id
                                await recording_service.orchestrator.enqueue_post_processing(
                                    recording_id=recording_id,  # Use actual recording_id
                                    ts_file_path=output_path,
                                    recording_data=recording_data_dict,
                                )
                                logger.info(
                                    f"Enqueued post-processing for segmented recording {recording_id} (stream {stream_id})"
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
                else:
                    logger.error(f"Could not find recording_id for stream {stream_id}")
            else:
                logger.warning(
                    "Could not trigger post-processing - recording service not available"
                )

        except Exception as e:
            logger.error(
                f"Error in fallback post-processing trigger: {e}", exc_info=True
            )

    async def _cleanup_segments(self, segment_info: "SegmentInfo") -> None:
        """Clean up segment files after successful concatenation"""
        from app.utils.async_db_utils import run_in_thread_pool

        await run_in_thread_pool(
            self._cleanup_segment_files,
            segment_info["segment_dir"],
            tuple(segment["path"] for segment in segment_info["total_segments"]),
            clean_concat_list=not segment_info.get("completed_during_startup"),
        )

    @staticmethod
    def _cleanup_segment_files(
        segment_directory: str,
        paths: tuple[str, ...],
        *,
        clean_concat_list: bool = True,
    ) -> None:
        try:
            segment_dir = Path(segment_directory)

            # Remove segment files
            for path in paths:
                try:
                    segment_path = Path(path)
                    if segment_path.exists():
                        segment_path.unlink()
                except Exception as e:
                    logger.warning(f"Could not remove segment file {path}: {e}")

            # Remove concat list file
            concat_list_path = segment_dir / "concat_list.txt"
            if clean_concat_list and concat_list_path.exists():
                concat_list_path.unlink()

            # Remove segment directory if empty
            try:
                segment_dir.rmdir()
                logger.info(f"Cleaned up segment directory: {segment_dir}")
            except OSError:
                logger.debug(f"Segment directory not empty, keeping: {segment_dir}")

        except Exception as e:
            logger.error(f"Error cleaning up segments: {e}", exc_info=True)

    async def _cleanup_process(self, process: asyncio.subprocess.Process) -> None:
        """Clean up process from tracking"""
        await self._release_tracked_process(process, already_reaped=True)
        self._release_streamlink_output_secrets(process)
        async with self.lock:
            # Remove from active processes
            for process_id, active_process in list(self.active_processes.items()):
                if active_process == process:
                    del self.active_processes[process_id]

                    # Clean up long stream tracking
                    if process_id in self.long_stream_processes:
                        segment_info = self.long_stream_processes[process_id]
                        if segment_info["monitor_task"]:
                            segment_info["monitor_task"].cancel()
                        del self.long_stream_processes[process_id]
                    break

    async def terminate_process(
        self, process_id: str, timeout: float = 10, *, recording_id: int | None = None
    ) -> bool:
        """
        Gracefully terminate a process (handles segmented recordings)

        Returns:
            bool: True if stopped and any owned segments were published.
            False if termination or segment publication failed.
        """
        rotation_locks = getattr(self, "rotation_locks", None)
        if rotation_locks is None:
            rotation_locks = self.rotation_locks = {}
        recording_lock = rotation_locks.setdefault(process_id, asyncio.Lock())
        async with recording_lock:
            async with self.lock:
                process = self.active_processes.get(process_id)
                segment_info = self.long_stream_processes.get(process_id)
                if segment_info and segment_info.get("completed_during_startup"):
                    return False  # The natural completion task owns this exited writer.
                if (
                    recording_id is not None
                    and segment_info is not None
                    and segment_info.get("recording_id") != recording_id
                ):
                    logger.warning(
                        "Refusing stop for replacement recording on %s", process_id
                    )
                    return False
            if process is None:
                # The monitor may have finalized while stop waited for this lock.
                database = getattr(self, "_database_service", None)
                if database is not None and recording_id is not None:
                    try:
                        recording = await database.get_recording_by_id(recording_id)
                    except Exception as error:
                        logger.warning(
                            "Cannot confirm segment publication (%s)",
                            type(error).__name__,
                        )
                        return False
                    if (
                        recording
                        and recording.failure_reason == SEGMENT_PUBLICATION_FAILED
                    ):
                        return False
                return True
            if segment_info and segment_info.get("upstream_channel_key"):
                if segment_info.get("upstream_activated", True):
                    try:
                        await self.upstream_coordinator.assert_stop_authorized(
                            channel_key=segment_info["upstream_channel_key"],
                            generation=segment_info["upstream_generation"],
                            process_pid=process.pid,
                            process_group_id=segment_info["upstream_process_group_id"],
                            process_start_fingerprint=segment_info[
                                "upstream_process_start_fingerprint"
                            ],
                        )
                    except PermissionError:
                        logger.warning("Refusing stale stop for process %s", process_id)
                        return False
                elif not (
                    segment_info.get("upstream_process_group_id")
                    and segment_info.get("upstream_process_start_fingerprint")
                ):
                    logger.warning(
                        "Refusing stop before process identity is available for %s",
                        process_id,
                    )
                    return False

            async with self.lock:
                if (
                    self.active_processes.get(process_id) is not process
                    or self.long_stream_processes.get(process_id) is not segment_info
                ):
                    return False
                self.active_processes.pop(process_id)
            if segment_info and segment_info["monitor_task"]:
                segment_info["monitor_task"].cancel()

            try:
                if segment_info and segment_info.get("upstream_channel_key"):
                    stopped = await self._terminate_process_group(
                        process,
                        segment_info["upstream_process_group_id"],
                        timeout,
                        segment_info["upstream_process_start_fingerprint"],
                    )
                    if not stopped:
                        async with self.lock:
                            if (
                                self.long_stream_processes.get(process_id)
                                is segment_info
                            ):
                                self.active_processes.setdefault(process_id, process)
                        return False
                else:
                    if process.returncode is None:
                        process.terminate()
                    try:
                        await asyncio.wait_for(process.wait(), timeout=timeout)
                    except asyncio.TimeoutError:
                        process.kill()
                        await process.wait()
                        logger.warning("Process %s killed after timeout", process_id)
                await self._release_tracked_process(process)
                self._release_streamlink_output_secrets(process)

                # Keep the segment owner visible until finalization/admission ends.
                # Heavy admission must never hold the global capture registry lock.
                published = True
                if segment_info:
                    published = await self._finalize_segmented_recording(segment_info)
                    segment_info["publication_succeeded"] = published

                if segment_info and segment_info.get("upstream_channel_key"):
                    await self.upstream_coordinator.release(
                        channel_key=segment_info["upstream_channel_key"],
                        generation=segment_info["upstream_generation"],
                        reason="recording_stopped",
                    )

                return published
            except asyncio.CancelledError:
                if process.returncode is None:
                    async with self.lock:
                        if self.long_stream_processes.get(process_id) is segment_info:
                            self.active_processes.setdefault(process_id, process)
                raise
            except asyncio.TimeoutError:
                process.kill()
                await process.wait()
                await self._release_tracked_process(process)
                logger.warning(f"Process {process_id} killed after timeout")
                self._release_streamlink_output_secrets(process)

                # An exited capture still needs to publish its segments.
                if segment_info:
                    published = await self._finalize_segmented_recording(segment_info)
                    segment_info["publication_succeeded"] = published
                    return published

                return True
            except Exception as e:
                if process.returncode is None:
                    async with self.lock:
                        if self.long_stream_processes.get(process_id) is segment_info:
                            self.active_processes.setdefault(process_id, process)
                else:
                    self._release_streamlink_output_secrets(process)
                logger.error(f"Failed to terminate process {process_id}: {e}")
                return False
            finally:
                async with self.lock:
                    if process.returncode is None:
                        # Cancellation/failed fencing must retain a live owner.
                        self.active_processes.setdefault(process_id, process)
                    elif self.long_stream_processes.get(process_id) is segment_info:
                        self.long_stream_processes.pop(process_id, None)

    async def _terminate_process_group(
        self,
        process: asyncio.subprocess.Process,
        process_group_id: int,
        timeout: float,
        process_start_fingerprint: str | None = None,
    ) -> bool:
        if process.returncode is not None:
            await process.wait()
            await self._release_tracked_process(process)
            return True
        if process_start_fingerprint is None:
            try:
                identity = await self.upstream_coordinator.inspect_process_identity(
                    process.pid
                )
            except Exception:
                return False
            if identity.process_group_id != process_group_id:
                return False
            process_start_fingerprint = identity.fingerprint
        elif not await self._process_identity_matches(
            process.pid,
            process_group_id,
            process_start_fingerprint,
        ):
            return False
        try:
            try:
                os.killpg(process_group_id, signal.SIGTERM)
            except ProcessLookupError:
                return process.returncode is not None
            try:
                await asyncio.wait_for(process.wait(), timeout=timeout)
            except TimeoutError:
                if not await self._process_identity_matches(
                    process.pid,
                    process_group_id,
                    process_start_fingerprint,
                ):
                    return False
                try:
                    os.killpg(process_group_id, signal.SIGKILL)
                except ProcessLookupError:
                    return process.returncode is not None
                await asyncio.wait_for(process.wait(), timeout=timeout)
            reaped = process.returncode is not None
            if reaped:
                await self._release_tracked_process(process)
            return reaped
        except asyncio.CancelledError:
            raise
        except Exception:
            return False

    async def _process_identity_matches(
        self,
        process_pid: int,
        process_group_id: int,
        process_start_fingerprint: str,
    ) -> bool:
        try:
            identity = await self.upstream_coordinator.inspect_process_identity(
                process_pid
            )
        except Exception:
            return False
        return (
            identity.pid,
            identity.process_group_id,
            identity.fingerprint,
        ) == (process_pid, process_group_id, process_start_fingerprint)

    async def cleanup_all(self) -> None:
        """Terminate all active processes"""
        process_ids = list(self.active_processes.keys())
        for process_id in process_ids:
            await self.terminate_process(process_id)

    async def capture_process_snapshot(self) -> dict[str, LocalCapture]:
        """Copy primitive child identity, without exporting live Process objects."""
        async with self.lock:
            snapshots = {}
            for process_id in (
                self.active_processes.keys() | self.long_stream_processes.keys()
            ):
                process = self.active_processes.get(process_id)
                info: SegmentInfo | None = self.long_stream_processes.get(process_id)
                snapshots[process_id] = LocalCapture(
                    process.pid if process is not None else None,
                    info.get("upstream_process_group_id") if info else None,
                    info.get("upstream_process_start_fingerprint") if info else None,
                    process is not None and process.returncode is not None,
                    segment_recording_id=info.get("recording_id") if info else None,
                    segment_directory=info.get("segment_dir") if info else None,
                )
            return snapshots

    async def is_capture_running(self, stream_id: int) -> bool | None:
        """Read local child/fencing identity without renewing or claiming a lease."""
        process_id = f"stream_{stream_id}"
        async with self.lock:
            process = self.active_processes.get(process_id)
            info = self.long_stream_processes.get(process_id)
            identity = (
                {
                    key: info.get(key)
                    for key in (
                        "upstream_generation",
                        "upstream_process_group_id",
                        "upstream_process_start_fingerprint",
                    )
                }
                if info
                else {}
            )
        if process is None:
            return None if info else False
        if process.returncode is not None:
            return False
        authorized = True
        if info and info.get("upstream_channel_key"):
            if not info.get("upstream_activated", True):
                return None
            try:
                await self.upstream_coordinator.assert_stop_authorized(
                    channel_key=info["upstream_channel_key"],
                    generation=info["upstream_generation"],
                    process_pid=process.pid,
                    process_group_id=info["upstream_process_group_id"],
                    process_start_fingerprint=info[
                        "upstream_process_start_fingerprint"
                    ],
                )
            except PermissionError, KeyError:
                authorized = False
        async with self.lock:
            if (
                self.active_processes.get(process_id) is not process
                or self.long_stream_processes.get(process_id) is not info
                or (
                    info
                    and any(info.get(key) != value for key, value in identity.items())
                )
            ):
                return None
            return authorized and process.returncode is None

    def get_active_process_count(self) -> int:
        """Get the number of active recording processes"""
        return len(self.active_processes)

    async def graceful_shutdown(self, timeout: float = 15) -> None:
        """Gracefully shutdown all recording processes

        Args:
            timeout: Maximum time to wait for processes to terminate (seconds)
        """
        logger.info("🛑 Starting graceful shutdown of Process Manager...")
        self._is_shutting_down = True

        try:
            # Get list of active processes
            active_process_count = len(self.active_processes)
            segmented_process_count = len(self.long_stream_processes)

            if active_process_count == 0 and segmented_process_count == 0:
                logger.info("No active processes to shutdown")
            else:
                logger.info(
                    f"⏳ Terminating {active_process_count} active processes and {segmented_process_count} segmented processes..."
                )

            # Terminate all active processes gracefully
            termination_tasks = []

            for process_id in list(self.active_processes):
                termination_tasks.append(
                    self.terminate_process(process_id, timeout=timeout)
                )

            # Wait for all terminations to complete
            if termination_tasks:
                await asyncio.gather(*termination_tasks, return_exceptions=True)

            # Completion and rotation monitors are process-manager-owned. They
            # must never survive process shutdown or become unobserved tasks.
            await self._get_task_supervisor().shutdown(process_timeout=timeout)

            logger.info(
                "Process Manager shutdown completed with %s fenced owners retained",
                len(self.active_processes),
            )

        except Exception as e:
            logger.error(
                f"❌ Error during Process Manager shutdown: {e}", exc_info=True
            )
        finally:
            if getattr(self, "_owns_twitch_token_service", False):
                service = self.twitch_token_service
                if service is not None:
                    await service.close()

    async def _terminate_process_gracefully(
        self, stream_id: int, process: asyncio.subprocess.Process, timeout: float
    ) -> None:
        """Gracefully terminate a single process"""
        try:
            if process.returncode is None:  # Process is still running
                logger.info(
                    f"🔄 Terminating recording process for stream {stream_id} (PID: {process.pid})"
                )

                # Send SIGTERM for graceful termination
                process.terminate()

                try:
                    # Wait for process to terminate gracefully
                    await asyncio.wait_for(process.wait(), timeout=timeout)
                    logger.info(
                        f"✅ Process for stream {stream_id} terminated gracefully"
                    )

                except asyncio.TimeoutError:
                    # Force kill if timeout
                    logger.warning(
                        f"⚠️ Process for stream {stream_id} didn't terminate gracefully, force killing..."
                    )
                    process.kill()
                    await process.wait()
                    logger.info(f"💀 Process for stream {stream_id} force killed")

            else:
                logger.info(f"Process for stream {stream_id} already terminated")

        except Exception as e:
            logger.error(f"Error terminating process for stream {stream_id}: {e}")

    def is_shutting_down(self) -> bool:
        """Check if process manager is shutting down"""
        return self._is_shutting_down

    async def _record_failure_in_database(
        self, process_id: str | None, error_message: str, failure_reason: str
    ) -> None:
        """Commit only the owning catalog's currently active recording failure."""
        try:
            stream_id = (
                process_id.split("_")[1] if process_id and "_" in process_id else None
            )
            if stream_id is None:
                return
            await self._get_recording_database_service().mark_active_stream_recording_failed(
                int(stream_id), error_message, failure_reason
            )
        except Exception as error:
            logger.error(
                "Recording failure persistence failed (%s)", type(error).__name__
            )

    async def _notify_recording_failed(
        self, process_id: str | None, error_message: str
    ) -> None:
        """Publish a closed scalar snapshot to this actor's socket and notifier."""
        try:
            from datetime import timezone

            stream_id = (
                process_id.split("_")[1] if process_id and "_" in process_id else None
            )
            if stream_id is None:
                return
            stream = await self._get_recording_database_service().get_stream_by_id(
                int(stream_id)
            )
            if stream is None or stream.streamer is None:
                return
            now = datetime.now(timezone.utc)
            try:
                manager = getattr(self, "_connection_manager", None)
                if manager is None:
                    from app.services.communication.websocket_manager import (
                        websocket_manager,
                    )

                    manager = websocket_manager
                await manager.send_notification(
                    {
                        "type": "recording_failed",
                        "data": {
                            "stream_id": stream.id,
                            "streamer_id": stream.streamer.id,
                            "streamer_name": stream.streamer.username,
                            "error_message": error_message,
                            "timestamp": now.isoformat(),
                            "stream_title": stream.title or "N/A",
                            "category": stream.category_name or "N/A",
                        },
                    }
                )
            except Exception as error:
                logger.error(
                    "Recording failure socket notification failed (%s)",
                    type(error).__name__,
                )
            try:
                await self._get_external_notification_service().send_recording_notification(
                    streamer_name=stream.streamer.username,
                    event_type="recording_failed",
                    details={
                        "error_message": error_message,
                        "timestamp": now.strftime("%Y-%m-%d %H:%M:%S UTC"),
                        "stream_title": stream.title or "N/A",
                        "category": stream.category_name or "N/A",
                    },
                )
            except Exception as error:
                logger.error(
                    "Recording failure external notification failed (%s)",
                    type(error).__name__,
                )
        except Exception as error:
            logger.error("Recording failure snapshot failed (%s)", type(error).__name__)

    async def get_recording_progress(
        self, recording_id: int
    ) -> "RecordingProgress | None":
        """Get progress information for a recording

        Args:
            recording_id: ID of the recording to check progress for

        Returns:
            Dictionary with progress information or None if not found
        """
        try:
            from app.database import SessionLocal
            from app.models import Recording
            from app.utils.async_db_utils import run_in_thread_pool

            factory = (
                getattr(self.config_manager, "_session_factory", None) or SessionLocal
            )

            def recording_stream_id() -> int | None:
                with factory() as db:
                    recording = db.get(Recording, recording_id)
                    return recording.stream_id if recording is not None else None

            stream_id = await run_in_thread_pool(recording_stream_id)
            if stream_id is None:
                return None
            process_id = f"stream_{stream_id}"

            async with self.lock:
                if process_id not in self.active_processes:
                    return None

                process = self.active_processes[process_id]

                # Check if process is still running
                if process.returncode is not None:
                    return {"status": "completed", "exit_code": process.returncode}

                # Get basic process info
                progress: RecordingProgress = {
                    "status": "running",
                    "pid": process.pid,
                    "duration": None,
                    "file_size": None,
                    "segment_count": 1,
                }

                # Add segment info if available
                if process_id in self.long_stream_processes:
                    segment_info = self.long_stream_processes[process_id]
                    progress["segment_count"] = segment_info.get("segment_count", 1)

                    # Calculate duration if we have start time
                    if "segment_start_time" in segment_info:
                        duration = datetime.now() - segment_info["segment_start_time"]
                        progress["duration"] = int(duration.total_seconds())

                    # Get file size if available
                    current_path = segment_info.get("current_segment_path")
                    if current_path and await async_file.exists(current_path):
                        file_size = await async_file.getsize(current_path)
                        progress["file_size"] = file_size

                return progress

        except Exception as e:
            logger.error(
                f"Error getting recording progress for {recording_id}: {e}",
                exc_info=True,
            )
            return None

    def set_post_processing_callback(
        self, callback: Optional[Callable[[int, str], Awaitable[None]]]
    ) -> None:
        """Set the post-processing callback for dependency injection

        Args:
            callback: Async function that takes (recording_id: int, file_path: str) parameters
        """
        self.post_processing_callback = callback
        logger.info("Post-processing callback set for ProcessManager")


# Global singleton instance - use this for all process management operations
# This ensures all RecordingOrchestrator/RecordingService instances share the same process state
process_manager = ProcessManager()
