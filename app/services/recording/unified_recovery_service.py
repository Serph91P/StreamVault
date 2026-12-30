"""
Unified Recovery Service - Single point for all recording recovery operations

This service consolidates all recovery operations into one robust system:
- Orphaned segment recovery (segments exist but no final files)
- Failed post-processing recovery
- Database state recovery
- Active recordings recovery

Replaces multiple overlapping services with one unified approach.
"""

from __future__ import annotations

import asyncio
from app.utils.media_process import media_process
import logging
import tempfile
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import (
    Dict,
    List,
    Optional,
    Any,
    TYPE_CHECKING,
    TypedDict,
    NotRequired,
    Literal,
)
from dataclasses import dataclass

from sqlalchemy import and_, func, or_, select
from sqlalchemy.orm import Session, joinedload

from app.core.exceptions import DomainError
from app.database import SessionLocal
from app.config.settings import Settings
from app.utils.async_db_utils import run_in_thread_pool
from app.dependencies import get_recording_manager
from app.models import Recording, RecordingProcessingState, Stream, Streamer
from app.models.background_task import BackgroundTask
from app.services.recording.recording_values import SEGMENT_PUBLICATION_FAILED
from app.services.system.logging_service import LoggingService, logging_service
from app.services.init.background_queue_init import enqueue_recording_post_processing

if TYPE_CHECKING:
    from app.services.api.twitch_api import TwitchAPIService
    from app.services.background_queue_service import BackgroundQueueService
    from app.services.recording.process_manager import ProcessManager
    from app.services.recording.recording_manager import RecordingManager

logger = logging.getLogger("streamvault")

# Constants for file validation
MIN_TS_FILE_SIZE_BYTES = 1024  # Minimum valid TS file size (1KB)


@dataclass
class RecoveryStats:
    orphaned_segments: int = 0
    failed_post_processing: int = 0
    corrupted_recordings: int = 0
    recovered_recordings: int = 0
    triggered_post_processing: int = 0
    updated_database_entries: int = 0
    total_size_gb: float = 0.0


class OrphanedRecoveryInput(TypedDict):
    streamer_name: str
    segments_dir: Path
    expected_ts_path: Path
    recording_id: int | None


class OrphanedSegments(OrphanedRecoveryInput):
    expected_mp4_path: Path
    segment_files: list[Path]
    size_gb: float
    segment_time: datetime


class FailedPostProcessing(TypedDict):
    recording_id: int
    ts_path: Path
    mp4_path: Path
    type: Literal["missing_mp4", "needs_concatenation", "segment_publication"]
    streamer_name: str
    segments_dir: NotRequired[Path]
    stream_id: NotRequired[int]


@dataclass(frozen=True)
class RecoveryProcessingInput:
    stream_id: int
    started_at: str
    output_dir: str
    file_size: int


@dataclass(frozen=True)
class RecoveryResumeInput:
    stream_id: int
    streamer_id: int
    generation: int


class UnifiedRecoveryService:
    """Unified service for all recording recovery operations"""

    # Configuration constants
    DATABASE_CLEANUP_DAYS = 7  # Days after which orphaned DB records are cleaned up
    ACTIVE_RECORDING_CHECK_HOURS = (
        1  # Hours to consider recent recordings as potentially active
    )

    def __init__(
        self,
        *,
        session_factory: Callable[[], Session] | None = None,
        settings: Settings | None = None,
        recording_manager: RecordingManager | None = None,
        queue_service: BackgroundQueueService | None = None,
        twitch_api: TwitchAPIService | None = None,
        activity_logger: LoggingService | None = None,
    ) -> None:
        context = (session_factory, settings, recording_manager, queue_service)
        if any(value is not None for value in context) and any(
            value is None for value in context
        ):
            raise ValueError("Application recovery resources must be supplied together")
        self._session_factory = session_factory
        self.settings = settings
        self.recording_manager = recording_manager
        self.queue_service = queue_service
        self.twitch_api = twitch_api
        self.activity_logger = (
            activity_logger if activity_logger is not None else logging_service
        )
        self.recordings_base_path = Path(
            settings.RECORDING_DIRECTORY if settings is not None else "/recordings"
        )
        self.is_running = False

    def _sessions(self) -> Session:
        return (self._session_factory or SessionLocal)()

    def _recording_owner(self) -> RecordingManager:
        return (
            self.recording_manager
            if self.recording_manager is not None
            else get_recording_manager()
        )

    async def comprehensive_recovery_scan(
        self, max_age_hours: int = 72, dry_run: bool = False
    ) -> RecoveryStats:
        """
        Comprehensive recovery scan that handles all types of recovery

        Args:
            max_age_hours: Only process recordings newer than this
            dry_run: If True, only scan and report, don't make changes

        Returns:
            RecoveryStats with all recovery information
        """
        if self.is_running:
            logger.warning("🔄 Recovery scan already running, skipping")
            return RecoveryStats()

        self.is_running = True
        stats = RecoveryStats()

        try:
            logger.info(
                f"🔍 UNIFIED_RECOVERY_START: max_age={max_age_hours}h, dry_run={dry_run}"
            )

            # Step 1: Database consistency check and fix
            await self._fix_database_inconsistencies(stats, dry_run)

            # Step 2: Find all orphaned segments and failed recordings
            orphaned_recordings = await self._scan_orphaned_segments(max_age_hours)
            failed_recordings = await self._scan_failed_post_processing(max_age_hours)

            stats.orphaned_segments = len(orphaned_recordings)
            stats.failed_post_processing = len(failed_recordings)

            # Step 3: Process orphaned segments (concatenation needed)
            for recording_info in orphaned_recordings:
                try:
                    if not dry_run:
                        success = await self._process_orphaned_recording(recording_info)
                        if success:
                            stats.recovered_recordings += 1
                            stats.triggered_post_processing += 1

                    stats.total_size_gb += recording_info.get("size_gb", 0)

                except Exception as e:
                    logger.error(
                        f"❌ Failed to process orphaned recording {recording_info.get('recording_id')}: {e}"
                    )

            # Step 4: Process failed post-processing (files exist but post-processing failed)
            for failed_info in failed_recordings:
                try:
                    if not dry_run:
                        success = await self._retry_post_processing(failed_info)
                        if success:
                            stats.triggered_post_processing += 1
                            logger.info(
                                f"✅ POST_PROCESSING_TRIGGERED: recording_id={failed_info.get('recording_id')}"
                            )
                        else:
                            logger.warning(
                                f"⚠️ POST_PROCESSING_TRIGGER_FAILED: recording_id={failed_info.get('recording_id')}"
                            )

                except Exception as e:
                    logger.error(
                        f"❌ Failed to retry post-processing for {failed_info.get('recording_id')}: {e}",
                        exc_info=True,
                    )

            # Step 5: Final database cleanup
            if not dry_run:
                await self._final_database_cleanup(stats)

            logger.info(f"🔍 UNIFIED_RECOVERY_COMPLETE: {stats}")

            # Log to dedicated recovery file
            await run_in_thread_pool(
                self.activity_logger.log_recording_activity_to_file,
                "SYSTEM_RECOVERY",
                "UnifiedRecovery",
                f"Recovery scan completed: orphaned={stats.orphaned_segments}, "
                f"failed_pp={stats.failed_post_processing}, recovered={stats.recovered_recordings}, "
                f"triggered_pp={stats.triggered_post_processing}, size={stats.total_size_gb:.1f}GB",
            )

            return stats

        except Exception as e:
            logger.error("Comprehensive recovery scan failed (%s)", type(e).__name__)
            raise RuntimeError("Recovery scan failed") from e
        finally:
            self.is_running = False

    async def _scan_orphaned_segments(
        self, max_age_hours: int
    ) -> list[OrphanedSegments]:
        try:
            paths = await self._get_active_recording_paths()
            return await run_in_thread_pool(
                self._scan_orphaned_segments_sync, max_age_hours, paths
            )
        except Exception as error:
            logger.error("Error scanning orphaned segments (%s)", type(error).__name__)
            raise RuntimeError("Recovery catalogue is unavailable") from error

    def _scan_orphaned_segments_sync(
        self, max_age_hours: int, active_recording_paths: set[str]
    ) -> list[OrphanedSegments]:
        """Scan for orphaned segment directories that need concatenation"""
        orphaned: list[OrphanedSegments] = []
        cutoff_time = datetime.now() - timedelta(hours=max_age_hours)

        try:
            if not self.recordings_base_path.exists():
                return orphaned

            # Collect all potential orphaned recordings first, then batch DB queries
            potential_orphans: list[OrphanedSegments] = []

            for streamer_dir in self.recordings_base_path.iterdir():
                if not streamer_dir.is_dir():
                    continue

                logger.debug(f"🔍 Scanning streamer directory: {streamer_dir.name}")

                for season_dir in streamer_dir.iterdir():
                    if not season_dir.is_dir():
                        continue

                    # Look for segment directories
                    for item in season_dir.iterdir():
                        if item.is_dir() and item.name.endswith("_segments"):
                            # Check if segments exist
                            segment_files = list(item.glob("*.ts"))
                            if not segment_files:
                                continue

                            # Check age
                            newest_segment = max(
                                segment_files, key=lambda f: f.stat().st_mtime
                            )
                            segment_time = datetime.fromtimestamp(
                                newest_segment.stat().st_mtime
                            )

                            if segment_time < cutoff_time:
                                continue

                            # Check if final files exist
                            expected_ts = season_dir / item.name.replace(
                                "_segments", ".ts"
                            )
                            expected_mp4 = season_dir / item.name.replace(
                                "_segments", ".mp4"
                            )

                            # CRITICAL: Skip if this recording is currently active
                            if str(expected_ts) in active_recording_paths:
                                logger.info(
                                    f"⚠️ SKIPPING_ACTIVE_RECORDING: {expected_ts} is currently being recorded"
                                )
                                continue

                            if not expected_ts.exists() and not expected_mp4.exists():
                                # This is orphaned - has segments but no final files
                                total_size = sum(
                                    f.stat().st_size for f in segment_files
                                )

                                potential_orphans.append(
                                    {
                                        "streamer_name": streamer_dir.name,
                                        "recording_id": None,
                                        "segments_dir": item,
                                        "expected_ts_path": expected_ts,
                                        "expected_mp4_path": expected_mp4,
                                        "segment_files": segment_files,
                                        "size_gb": total_size / (1024**3),
                                        "segment_time": segment_time,
                                    }
                                )

            # Batch query all recording IDs at once
            if potential_orphans:
                pending_directories = self._unpublished_segment_directories()
                potential_orphans = [
                    orphan
                    for orphan in potential_orphans
                    if orphan["segments_dir"] not in pending_directories
                ]
                expected_paths = [
                    str(orphan["expected_ts_path"]) for orphan in potential_orphans
                ]
                recording_map = self._batch_find_recordings_by_paths_sync(
                    expected_paths
                )

                # Now combine the data
                for orphan_data in potential_orphans:
                    expected_ts_str = str(orphan_data["expected_ts_path"])
                    recording_id = recording_map.get(expected_ts_str)

                    logger.info(
                        f"🔍 FOUND_ORPHANED: streamer={orphan_data['streamer_name']}, recording_id={recording_id}, size={orphan_data['size_gb']:.1f}GB"
                    )

                    orphan_data["recording_id"] = recording_id
                    orphaned.append(orphan_data)

        except Exception as e:
            logger.error("Error scanning orphaned segments (%s)", type(e).__name__)
            raise RuntimeError("Recovery catalogue is unavailable") from e

        logger.info(
            f"🔍 ORPHANED_SCAN_COMPLETE: Found {len(orphaned)} orphaned recordings across all streamers"
        )
        return orphaned

    def _unpublished_segment_directories(self) -> set[Path]:
        with self._sessions() as db:
            paths = db.scalars(
                select(Recording.path).where(
                    Recording.failure_reason == SEGMENT_PUBLICATION_FAILED
                )
            )
            return {Path(path).parent for path in paths if path}

    async def _scan_failed_post_processing(
        self, max_age_hours: int
    ) -> list[FailedPostProcessing]:
        try:
            paths = await self._get_active_recording_paths()
            return await run_in_thread_pool(
                self._scan_failed_post_processing_sync, max_age_hours, paths
            )
        except Exception as error:
            logger.error(
                "Error scanning failed post-processing (%s)", type(error).__name__
            )
            raise RuntimeError("Recovery catalogue is unavailable") from error

    def _scan_failed_post_processing_sync(
        self, max_age_hours: int, active_recording_paths: set[str]
    ) -> list[FailedPostProcessing]:
        """Scan for recordings where .ts exists but .mp4 is missing or failed"""
        failed: list[FailedPostProcessing] = []
        cutoff_time = datetime.now() - timedelta(hours=max_age_hours)

        try:
            with self._sessions() as db:
                # Find recordings that are completed but may have failed post-processing
                recent_recordings = (
                    db.query(Recording)
                    .join(Stream)
                    .join(Streamer)
                    .options(joinedload(Recording.stream).joinedload(Stream.streamer))
                    .filter(
                        or_(
                            and_(
                                Recording.status.in_(["completed", "stopped"]),
                                Recording.start_time >= cutoff_time,
                            ),
                            and_(
                                Recording.failure_reason == SEGMENT_PUBLICATION_FAILED,
                                func.coalesce(
                                    Recording.failure_timestamp, Recording.end_time
                                )
                                >= cutoff_time,
                            ),
                        ),
                    )
                    .all()
                )

                for recording in recent_recordings:
                    if not recording.path:
                        continue

                    # CRITICAL: Skip if this recording is currently active
                    if recording.path in active_recording_paths:
                        logger.info(
                            f"⚠️ SKIPPING_ACTIVE_RECORDING: {recording.path} is currently being recorded"
                        )
                        continue

                    ts_path = Path(recording.path)
                    mp4_path = ts_path.with_suffix(".mp4")
                    if recording.failure_reason == SEGMENT_PUBLICATION_FAILED:
                        failed.append(
                            {
                                "recording_id": recording.id,
                                "stream_id": recording.stream_id,
                                "ts_path": ts_path,
                                "mp4_path": mp4_path,
                                "type": "segment_publication",
                                "streamer_name": recording.stream.streamer.username,
                            }
                        )
                        continue

                    # Case 1: TS file exists but no MP4 (post-processing never started or failed)
                    if ts_path.exists() and not mp4_path.exists():
                        logger.info(
                            f"🔍 FOUND_FAILED_PP: recording_id={recording.id}, streamer={recording.stream.streamer.username}, missing MP4"
                        )
                        failed.append(
                            {
                                "recording_id": recording.id,
                                "ts_path": ts_path,
                                "mp4_path": mp4_path,
                                "type": "missing_mp4",
                                "streamer_name": recording.stream.streamer.username,
                            }
                        )

                    # Case 2: Neither TS nor MP4 exists but segments might exist
                    elif not ts_path.exists() and not mp4_path.exists():
                        segments_dir = Path(str(ts_path).replace(".ts", "_segments"))
                        if segments_dir.exists() and list(segments_dir.glob("*.ts")):
                            logger.info(
                                f"🔍 FOUND_FAILED_PP: recording_id={recording.id}, streamer={recording.stream.streamer.username}, needs concatenation"
                            )
                            failed.append(
                                {
                                    "recording_id": recording.id,
                                    "segments_dir": segments_dir,
                                    "ts_path": ts_path,
                                    "mp4_path": mp4_path,
                                    "type": "needs_concatenation",
                                    "streamer_name": recording.stream.streamer.username,
                                }
                            )
                        else:
                            logger.debug(
                                f"🔍 SKIP_UNRECOVERABLE: recording_id={recording.id}, no TS file and no segments found"
                            )

        except Exception as e:
            logger.error("Error scanning failed post-processing (%s)", type(e).__name__)
            raise RuntimeError("Recovery catalogue is unavailable") from e

        logger.info(
            f"🔍 FAILED_PP_SCAN_COMPLETE: Found {len(failed)} failed post-processing recordings across all streamers"
        )
        return failed

    def _segment_count(self, directory: Path) -> int:
        return sum(1 for _ in directory.glob("*.ts"))

    async def _process_orphaned_recording(
        self, recording_info: OrphanedRecoveryInput
    ) -> bool:
        """Process a single orphaned recording intelligently

        CRITICAL LOGIC:
        - If streamer LIVE: Resume recording (new segment) → Post-processing happens when stream ends naturally
        - If streamer OFFLINE: Only then concatenate existing segments and trigger post-processing

        This prevents premature post-processing while stream is still active!
        """
        try:
            segments_dir = recording_info["segments_dir"]
            expected_ts_path = recording_info["expected_ts_path"]
            recording_id = recording_info["recording_id"]
            streamer_name = recording_info["streamer_name"]
            if segments_dir in await run_in_thread_pool(
                self._unpublished_segment_directories
            ):
                return False

            if str(expected_ts_path) in await self._get_active_recording_paths():
                return False

            if recording_id is None:
                recording_id = await self._adopt_recording(str(expected_ts_path))
                if recording_id is None:
                    return False
                recording_info["recording_id"] = recording_id

            logger.info(
                f"🔄 PROCESSING_ORPHANED: recording_id={recording_id}, streamer={streamer_name}"
            )

            # STEP 1: Check if streamer is still live
            is_still_live = await self._check_if_streamer_still_live(recording_id)

            if is_still_live:
                # Streamer is LIVE - resume recording, let normal workflow handle post-processing
                logger.info(
                    f"📡 Streamer {streamer_name} is still LIVE - resuming recording"
                )
                logger.info(
                    "📌 Existing segments will be merged when stream ends (normal workflow)"
                )

                # First check if there's already an active recording for this stream
                # If so, we should NOT try to resume - instead concatenate the old segments
                has_active_recording = await self._check_if_stream_has_active_recording(
                    recording_id
                )

                if has_active_recording:
                    # Another recording is already running for this stream
                    # The old segments belong to a previous episode - concatenate them now
                    logger.info(
                        "📡 Stream already has an active recording - processing old segments separately"
                    )
                    logger.info(
                        "📌 Old segments will be concatenated as a separate episode"
                    )
                    # Fall through to concatenation logic below
                else:
                    success = await self._resume_live_recording(
                        recording_id, segments_dir, streamer_name
                    )
                    if success:
                        logger.info(
                            "✅ Recording resumed - segments will be handled by ProcessManager"
                        )
                        # DO NOT trigger post-processing here - it happens when recording stops!
                        return True
                    else:
                        logger.warning(
                            f"⚠️ Failed to resume recording for {streamer_name}"
                        )
                        # If resume failed, check if maybe a recording started in the meantime
                        has_active_now = (
                            await self._check_if_stream_has_active_recording(
                                recording_id
                            )
                        )
                        if has_active_now:
                            logger.info(
                                "📡 Another recording started - processing old segments separately"
                            )
                            # Fall through to concatenation logic below
                        else:
                            logger.info(
                                "📌 Segments remain on disk - will retry on next recovery scan"
                            )
                            return False

            # STEP 2: Streamer is OFFLINE or has a different recording running
            # Post-process these orphaned segments NOW
            if not is_still_live:
                logger.info(
                    f"🛑 Streamer {streamer_name} is OFFLINE - starting post-processing for orphaned segments"
                )
            else:
                logger.info(
                    f"🛑 Streamer {streamer_name} has active recording - processing old segments as separate episode"
                )
            count = await run_in_thread_pool(self._segment_count, segments_dir)
            logger.info("This will concatenate %s segments in background", count)

            # Log to dedicated file
            await run_in_thread_pool(
                self.activity_logger.log_post_processing_activity,
                "CONCATENATION_START",
                streamer_name,
                f"Starting concatenation for orphaned recording {recording_id}: {segments_dir.name}",
            )

            # Use async FFmpeg concatenation (non-blocking)
            # This runs in background and doesn't block frontend startup
            result = await self._concatenate_segments_util(
                segments_dir, expected_ts_path
            )

            result_exists = (
                await run_in_thread_pool(result.exists) if result is not None else False
            )
            if result_exists:
                logger.info(f"✅ CONCATENATION_SUCCESS: {expected_ts_path}")

                # Update database if we have a recording_id
                if recording_id:
                    await self._update_recording_after_concatenation(
                        recording_id, str(expected_ts_path)
                    )

                # Trigger post-processing
                accepted = await self._trigger_post_processing(
                    recording_id, str(expected_ts_path), streamer_name
                )

                await run_in_thread_pool(
                    self.activity_logger.log_post_processing_activity,
                    "CONCATENATION_SUCCESS",
                    streamer_name,
                    f"Successfully concatenated orphaned recording {recording_id}",
                )

                return accepted
            else:
                logger.error(f"❌ CONCATENATION_FAILED: {segments_dir}")
                await run_in_thread_pool(
                    self.activity_logger.log_post_processing_activity,
                    "CONCATENATION_FAILED",
                    streamer_name,
                    f"Failed to concatenate orphaned recording {recording_id}",
                )
                return False

        except Exception as e:
            logger.error(f"❌ Error processing orphaned recording: {e}")
            return False

    async def retry_failed_recordings(self, max_age_hours: int = 72) -> int:
        """Admit native scanned DTOs through the existing owned recovery producer."""
        admitted = 0
        for recording_info in await self._scan_failed_post_processing(max_age_hours):
            if await self._retry_post_processing(recording_info):
                admitted += 1
        return admitted

    async def _retry_post_processing(
        self, recording_info: FailedPostProcessing
    ) -> bool:
        """Retry post-processing for a failed recording"""
        try:
            recording_id = recording_info["recording_id"]
            ts_path = recording_info["ts_path"]
            streamer_name = recording_info["streamer_name"]

            logger.info(f"🔄 RETRY_POST_PROCESSING: recording_id={recording_id}")

            if recording_info["type"] == "segment_publication":
                manager: ProcessManager = self._recording_owner().process_manager
                return await manager.retry_segment_publication(
                    recording_id, recording_info["stream_id"]
                )

            # If we need concatenation first
            if recording_info["type"] == "needs_concatenation":
                segments_dir = recording_info.get("segments_dir")
                if segments_dir is None:
                    return False
                result = await self._process_orphaned_recording(
                    {
                        "recording_id": recording_id,
                        "segments_dir": segments_dir,
                        "expected_ts_path": ts_path,
                        "streamer_name": streamer_name,
                    }
                )
                return result

            # The native producer preparation revalidates file existence and size.
            return await self._trigger_post_processing(
                recording_id, str(ts_path), streamer_name
            )

        except Exception as e:
            logger.error(f"❌ Error retrying post-processing: {e}")
            return False

    def _prepare_post_processing(
        self, recording_id: int, ts_file_path: str
    ) -> RecoveryProcessingInput | None:
        path = Path(ts_file_path)
        if not path.exists():
            logger.warning(
                "SKIP_POST_PROCESSING: recording_id=%s, TS file does not exist: %s",
                recording_id,
                path,
            )
            return None
        size = path.stat().st_size
        if size < MIN_TS_FILE_SIZE_BYTES:
            logger.warning(
                "SKIP_POST_PROCESSING: recording_id=%s, TS file too small (%s bytes): %s",
                recording_id,
                size,
                path,
            )
            return None
        with self._sessions() as db:
            recording = db.get(Recording, recording_id)
            if recording is None:
                logger.error("Recording %s not found in database", recording_id)
                return None
            if recording.failure_reason == SEGMENT_PUBLICATION_FAILED:
                return None
            state = db.scalar(
                select(RecordingProcessingState).where(
                    RecordingProcessingState.recording_id == recording_id
                )
            )
            if state is not None:
                ids = state.get_task_ids()
                if isinstance(ids, dict) and isinstance(
                    remux_id := ids.get("mp4_remux"), str
                ):
                    task_ids = [
                        value for value in ids.values() if isinstance(value, str)
                    ]
                    statuses = {
                        task_id: status
                        for task_id, status in db.execute(
                            select(BackgroundTask.id, BackgroundTask.status).where(
                                BackgroundTask.id.in_(task_ids)
                            )
                        )
                    }
                    if (
                        len(statuses) == len(ids)
                        and statuses.get(remux_id, "")
                        in {"pending", "running", "retrying"}
                        and "failed" not in statuses.values()
                    ):
                        # The durable chain owns this retry unless a step needs revival.
                        return None
            if recording.start_time is None:
                logger.warning(
                    "Recording %s has no start_time; cannot trigger post-processing accurately",
                    recording_id,
                )
                return None
            value = RecoveryProcessingInput(
                recording.stream_id,
                recording.start_time.isoformat(),
                str(path.parent),
                size,
            )
        if not path.parent.exists():
            logger.error("Output directory does not exist: %s", path.parent)
            return None
        try:
            with tempfile.TemporaryFile(dir=path.parent):
                pass
        except Exception as error:
            logger.error("Cannot write to output directory %s: %s", path.parent, error)
            return None
        return value

    async def _trigger_post_processing(
        self, recording_id: Optional[int], ts_file_path: str, streamer_name: str
    ) -> bool:
        """Trigger post-processing for a recording"""
        try:
            if ts_file_path in await self._get_active_recording_paths():
                return False
            # Skip if no recording_id
            if recording_id is None:
                logger.warning(
                    f"⚠️ Cannot trigger post-processing without recording_id for {ts_file_path}"
                )
                return False

            value = await run_in_thread_pool(
                self._prepare_post_processing, recording_id, ts_file_path
            )
            if value is None:
                return False

            logger.info(
                "TRIGGERING_POST_PROCESSING: recording_id=%s, file_size=%.1fMB",
                recording_id,
                value.file_size / 1024 / 1024,
            )
            # Use the background queue system directly
            success = await enqueue_recording_post_processing(
                stream_id=value.stream_id,
                recording_id=recording_id,
                ts_file_path=ts_file_path,
                output_dir=value.output_dir,
                streamer_name=streamer_name,
                started_at=value.started_at,
                cleanup_ts_file=True,
                settings=self.settings,
                session_factory=self._session_factory,
                queue_service=self.queue_service,
            )

            if success:
                logger.info(
                    f"✅ POST_PROCESSING_TRIGGERED: recording_id={recording_id}"
                )
                await run_in_thread_pool(
                    self.activity_logger.log_post_processing_activity,
                    "POST_PROCESSING_START",
                    streamer_name,
                    f"Successfully triggered post-processing for recording {recording_id}",
                )
            else:
                logger.error(
                    f"❌ POST_PROCESSING_TRIGGER_FAILED: recording_id={recording_id}"
                )

            return bool(success)

        except Exception as e:
            logger.error(f"❌ Error triggering post-processing: {e}", exc_info=True)
            return False

    async def _find_recording_by_path(self, file_path: str) -> Optional[int]:
        return await run_in_thread_pool(self._find_recording_by_path_sync, file_path)

    def _find_recording_by_path_sync(self, file_path: str) -> int | None:
        """Find recording ID by file path"""
        try:
            with self._sessions() as db:
                recording = (
                    db.query(Recording).filter(Recording.path == file_path).first()
                )
                return recording.id if recording else None
        except Exception:
            return None

    async def _batch_find_recordings_by_paths(
        self, file_paths: List[str]
    ) -> Dict[str, Optional[int]]:
        return await run_in_thread_pool(
            self._batch_find_recordings_by_paths_sync, file_paths
        )

    def _batch_find_recordings_by_paths_sync(
        self, file_paths: list[str]
    ) -> dict[str, int | None]:
        """Batch find recording IDs by file paths for improved performance

        Enhanced lookup strategy:
        1. Try exact path match first
        2. If no match, try matching by filename pattern in the same directory
        Missing rows remain undiscovered identities until explicit recovery adopts them.
        """
        result: dict[str, int | None] = {}
        try:
            with self._sessions() as db:
                # Query all recordings with matching paths in one go (exact match)
                recordings = (
                    db.query(Recording).filter(Recording.path.in_(file_paths)).all()
                )

                # Create a mapping of path -> recording_id
                path_to_id = {r.path: r.id for r in recordings}

                # For paths still not found, try filename-based lookup
                for path in file_paths:
                    if path in path_to_id:
                        result[path] = path_to_id[path]
                        continue

                    # Try to find by filename pattern (without extension)
                    filename_stem = Path(path).stem
                    if filename_stem:
                        # Search for recordings with similar filename in same season folder
                        parent_dir = str(Path(path).parent)
                        matching_rec = (
                            db.query(Recording)
                            .filter(
                                Recording.path.ilike(f"%{parent_dir}%"),
                                Recording.path.ilike(f"%{filename_stem}%"),
                            )
                            .first()
                        )
                        if matching_rec:
                            result[path] = matching_rec.id
                            logger.info(
                                f"Found recording {matching_rec.id} via filename pattern match for {path}"
                            )
                            continue

                    result[path] = None

        except Exception as e:
            logger.error(f"Error in batch recording lookup: {e}")
            # Fallback to empty results
            for path in file_paths:
                result[path] = None

        return result

    def _parse_timestamp_from_filename(self, filename: str) -> Optional[datetime]:
        """Extract stream start timestamp from filename

        Expected format: "StreamerName - S202601E19 - 2026-01-08T22-00-00.ts"
        The timestamp at the end represents when the stream started.
        """
        import re

        # Pattern for ISO-like timestamp: YYYY-MM-DDTHH-MM-SS
        pattern = r"(\d{4})-(\d{2})-(\d{2})T(\d{2})-(\d{2})-(\d{2})"
        match = re.search(pattern, filename)

        if match:
            try:
                year, month, day, hour, minute, second = map(int, match.groups())
                return datetime(year, month, day, hour, minute, second)
            except ValueError:
                pass

        return None

    def _parse_episode_info_from_filename(
        self, filename: str
    ) -> Optional[Dict[str, Any]]:
        """Extract season and episode info from filename

        Expected format: "StreamerName - S202601E19 - 2026-01-08T22-00-00.ts"
        S202601 = Season (Year 2026, Month 01)
        E19 = Episode number 19

        Returns dict with: year, month, episode_number
        """
        import re

        # Pattern for season/episode: S[YYYYMM]E[number]
        pattern = r"S(\d{4})(\d{2})E(\d+)"
        match = re.search(pattern, filename)

        if match:
            try:
                year = int(match.group(1))
                month = int(match.group(2))
                episode = int(match.group(3))
                return {
                    "year": year,
                    "month": month,
                    "episode_number": episode,
                }
            except ValueError:
                pass

        return None

    async def _adopt_recording(self, file_path: str) -> int | None:
        return await run_in_thread_pool(self._adopt_recording_sync, file_path)

    def _adopt_recording_sync(self, file_path: str) -> int | None:
        with self._sessions() as db:
            # SQLite has no row locks; serialize adoption before its first catalog read.
            if db.get_bind().dialect.name == "sqlite":
                db.connection().exec_driver_sql("BEGIN IMMEDIATE")
            return self._create_recording_from_orphaned_path(db, file_path)

    def _create_recording_from_orphaned_path(
        self, db: Session, file_path: str
    ) -> Optional[int]:
        """Create a new Recording entry for an orphaned segments directory

        This is needed when:
        - Segments exist on disk but no Recording entry in DB
        - Usually happens after server restart during recording

        Matching logic (in order of priority):
        1. BEST: Match by episode_number + year/month from filename (S202601E19)
           - If Stream with same episode_number exists in that month, use it
        2. GOOD: Match by timestamp within ±15 minutes
        3. FALLBACK: Match newest incomplete stream (if no filename info)
        4. LAST RESORT: Create new Stream entry
        """
        recovery_time = datetime.now(timezone.utc)
        try:
            path = Path(file_path)
            if self.settings is not None:
                # An application root need not be literally named recordings.
                try:
                    relative_parts = path.relative_to(self.recordings_base_path).parts
                except ValueError:
                    return None
                if len(relative_parts) < 2:
                    return None
                streamer_name = relative_parts[0]
            else:
                # Preserve the explicit standalone legacy path parser.
                parts = path.parts
                rec_idx = None
                for i, part in enumerate(parts):
                    if part == "recordings" and i + 1 < len(parts):
                        rec_idx = i
                        break
                if rec_idx is None or rec_idx + 1 >= len(parts):
                    logger.debug(f"Cannot extract streamer from path: {file_path}")
                    return None
                streamer_name = parts[rec_idx + 1]

            # Find streamer in database
            streamer = (
                db.query(Streamer)
                .filter(Streamer.username.ilike(streamer_name))
                .with_for_update()
                .first()
            )
            if not streamer:
                logger.warning(
                    f"Streamer '{streamer_name}' not found in database for path {file_path}"
                )
                return None

            # The existing streamer row serializes same-channel adoption across workers.
            existing = db.query(Recording).filter(Recording.path == file_path).first()
            if existing is not None:
                return existing.id

            # Extract info from filename
            filename_timestamp = self._parse_timestamp_from_filename(path.name)
            episode_info = self._parse_episode_info_from_filename(path.name)
            matched_stream = None

            # PRIORITY 1: Match by episode number (most reliable)
            if episode_info:
                episode_num = episode_info["episode_number"]
                year = episode_info["year"]
                month = episode_info["month"]

                # Find stream with matching episode number in the same month
                # The month boundaries help ensure we don't match wrong streams
                month_start = datetime(year, month, 1)
                if month == 12:
                    month_end = datetime(year + 1, 1, 1)
                else:
                    month_end = datetime(year, month + 1, 1)

                matched_stream = (
                    db.query(Stream)
                    .filter(
                        Stream.streamer_id == streamer.id,
                        Stream.episode_number == episode_num,
                        Stream.started_at >= month_start,
                        Stream.started_at < month_end,
                    )
                    .outerjoin(Recording, Recording.stream_id == Stream.id)
                    .filter(Recording.id.is_(None) | (Recording.status != "completed"))
                    .first()
                )

                if matched_stream:
                    logger.info(
                        f"✅ Matched orphaned recording by EPISODE NUMBER: Stream {matched_stream.id} "
                        f"(episode={episode_num}, month={year}-{month:02d})"
                    )

            # PRIORITY 2: Match by timestamp if episode didn't match
            if not matched_stream and filename_timestamp:
                # Look for a stream that started within ±15 minutes of the filename timestamp
                time_tolerance = timedelta(minutes=15)
                min_time = filename_timestamp - time_tolerance
                max_time = filename_timestamp + time_tolerance

                matched_stream = (
                    db.query(Stream)
                    .filter(
                        Stream.streamer_id == streamer.id,
                        Stream.started_at >= min_time,
                        Stream.started_at <= max_time,
                    )
                    .outerjoin(Recording, Recording.stream_id == Stream.id)
                    .filter(Recording.id.is_(None) | (Recording.status != "completed"))
                    .order_by(Stream.started_at.desc())
                    .first()
                )

                if matched_stream:
                    logger.info(
                        f"✅ Matched orphaned recording by TIMESTAMP: Stream {matched_stream.id} "
                        f"(filename_ts={filename_timestamp}, stream_started={matched_stream.started_at})"
                    )

            # PRIORITY 3: Fallback - newest incomplete stream (only if no info in filename)
            if not matched_stream and not filename_timestamp and not episode_info:
                logger.debug(
                    "No info in filename, falling back to newest incomplete stream"
                )
                matched_stream = (
                    db.query(Stream)
                    .filter(Stream.streamer_id == streamer.id)
                    .outerjoin(Recording, Recording.stream_id == Stream.id)
                    .filter(Recording.id.is_(None) | (Recording.status != "completed"))
                    .order_by(Stream.started_at.desc())
                    .first()
                )

                if matched_stream:
                    logger.info(
                        f"⚠️ Matched orphaned recording by FALLBACK (newest incomplete): "
                        f"Stream {matched_stream.id}"
                    )

            # LAST RESORT: Create new stream
            if not matched_stream:
                stream_started_at = (
                    filename_timestamp if filename_timestamp else recovery_time
                )
                episode_num_for_new = (
                    episode_info["episode_number"] if episode_info else None
                )

                logger.info(
                    f"📝 Creating NEW Stream entry for orphaned recording of {streamer_name} "
                    f"(started_at={stream_started_at}, episode={episode_num_for_new})"
                )
                matched_stream = Stream(
                    streamer_id=streamer.id,
                    title=path.stem,  # Use filename as title
                    started_at=stream_started_at,
                    episode_number=episode_num_for_new,
                    ended_at=recovery_time,
                )
                db.add(matched_stream)
                db.flush()

            # Create recording entry with proper timestamp
            recording_start_time = (
                filename_timestamp if filename_timestamp else recovery_time
            )

            new_recording = Recording(
                stream_id=matched_stream.id,
                path=file_path,
                status="stopped",  # Will be updated to completed after concatenation
                start_time=recording_start_time,
            )
            db.add(new_recording)
            db.commit()

            logger.info(
                f"Created Recording id={new_recording.id} for orphaned segments: "
                f"streamer={streamer_name}, stream_id={matched_stream.id}, "
                f"episode={matched_stream.episode_number}, start_time={recording_start_time}"
            )

            return new_recording.id

        except Exception as e:
            logger.error(
                f"Error creating recording from orphaned path: {e}", exc_info=True
            )
            try:
                db.rollback()
            except Exception:
                pass
            raise DomainError(
                message="Unable to persist orphaned recording; inspect recovery logs and retry.",
                code="recovery_adoption_failed",
                status_code=500,
            ) from e

    async def _update_recording_after_concatenation(
        self, recording_id: int, file_path: str
    ) -> None:
        await run_in_thread_pool(
            self._update_recording_after_concatenation_sync, recording_id, file_path
        )

    def _update_recording_after_concatenation_sync(
        self, recording_id: int, file_path: str
    ) -> None:
        """Update recording in database after successful concatenation"""
        try:
            with self._sessions() as db:
                recording = (
                    db.query(Recording).filter(Recording.id == recording_id).first()
                )
                if recording:
                    recording.status = "completed"
                    recording.path = file_path
                    if not recording.end_time:
                        recording.end_time = datetime.now(timezone.utc)
                    db.commit()
                    logger.info(
                        f"✅ Updated recording {recording_id} status to completed"
                    )
        except Exception as e:
            logger.error(f"❌ Error updating recording {recording_id}: {e}")

    async def _fix_database_inconsistencies(
        self, stats: RecoveryStats, dry_run: bool
    ) -> None:
        """Repair only positive death evidence, serialized with capture admission."""
        if dry_run:
            return
        from app.services.recording.media_ownership import CaptureState, capture_state

        manager = self._recording_owner().process_manager
        cursor = 0
        while True:

            def read_batch() -> tuple[int, dict[int, str]]:
                with self._sessions() as db:
                    rows = (
                        db.query(Recording.id, Recording.path)
                        .filter(
                            Recording.status == "recording",
                            Recording.id > cursor,
                        )
                        .order_by(Recording.id)
                        .limit(100)
                        .all()
                    )
                # Storage I/O must not hold the global capture admission guard.
                return (rows[-1][0] if rows else cursor), {
                    rid: path for rid, path in rows if path and Path(path).exists()
                }

            next_cursor, candidates = await run_in_thread_pool(read_batch)
            if next_cursor == cursor:
                break
            cursor = next_cursor
            snapshots = await manager.capture_process_snapshot()

            def repair(db: Session) -> int:
                updated = 0
                recordings = (
                    db.query(Recording)
                    .filter(
                        Recording.id.in_(candidates),
                        Recording.status == "recording",
                    )
                    .order_by(Recording.id)
                    .with_for_update()
                    .all()
                )
                for recording in recordings:
                    if recording.path != candidates[recording.id]:
                        continue
                    if (
                        capture_state(
                            db,
                            recording,
                            snapshots.get(f"stream_{recording.stream_id}"),
                        )
                        is not CaptureState.DEAD
                    ):
                        continue
                    recording.status = "completed"
                    if not recording.end_time:
                        recording.end_time = datetime.now(timezone.utc)
                    updated += 1
                return updated

            stats.updated_database_entries += (
                await manager.upstream_coordinator.run_capture_maintenance(repair)
            )
            await asyncio.sleep(0)

    async def _final_database_cleanup(self, stats: RecoveryStats) -> None:
        """Remove old empty rows only after guarded positive capture-death evidence."""
        from app.services.recording.media_ownership import CaptureState, capture_state

        try:
            manager = self._recording_owner().process_manager
            snapshots = await manager.capture_process_snapshot()

            def cleanup(db: Session) -> int:
                cutoff = datetime.now(timezone.utc) - timedelta(
                    days=self.DATABASE_CLEANUP_DAYS
                )
                candidates = (
                    db.query(Recording)
                    .filter(
                        Recording.status == "recording",
                        Recording.start_time < cutoff,
                        Recording.path.is_(None),
                    )
                    .with_for_update()
                    .all()
                )
                removed = 0
                for recording in candidates:
                    if (
                        capture_state(
                            db,
                            recording,
                            snapshots.get(f"stream_{recording.stream_id}"),
                        )
                        is not CaptureState.DEAD
                    ):
                        continue
                    logger.warning(
                        "Removing proven-dead orphaned DB record: recording_id=%s",
                        recording.id,
                    )
                    db.delete(recording)
                    removed += 1
                return removed

            stats.updated_database_entries += (
                await manager.upstream_coordinator.run_capture_maintenance(cleanup)
            )
        except Exception as error:
            logger.error("Error in final database cleanup: %s", error)

    def _prepare_concat(
        self, segments_dir: Path, output_path: Path, owned_paths: list[Path]
    ) -> tuple[Path, Path] | None:
        segments = sorted(segments_dir.glob("*.ts"), key=lambda path: path.name)
        if not segments or output_path.exists():
            return None
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            prefix=".recovery-",
            suffix=".ffconcat",
            dir=segments_dir,
            delete=False,
        ) as manifest:
            manifest_path = Path(manifest.name)
            owned_paths.append(manifest_path)
            for segment in segments:
                name = str(segment.absolute())
                if "\n" in name or "\r" in name:
                    raise ValueError("Concat filenames cannot contain line breaks")
                escaped = name.replace("'", "'\\''")
                manifest.write(f"file '{escaped}'\n")
        with tempfile.NamedTemporaryFile(
            prefix=".recovery-",
            suffix=output_path.suffix,
            dir=output_path.parent,
            delete=False,
        ) as output:
            temporary_output = Path(output.name)
            owned_paths.append(temporary_output)
        return manifest_path, temporary_output

    def _publish_concat(self, temporary: Path, output: Path) -> bool:
        if not temporary.is_file() or temporary.stat().st_size == 0:
            return False
        # Same-directory link publishes atomically without replacing an existing target.
        output.hardlink_to(temporary)
        return True

    def _cleanup_concat_paths(self, paths: list[Path]) -> None:
        for path in paths:
            try:
                path.unlink(missing_ok=True)
            except OSError as error:
                logger.warning("Could not remove owned concat temporary: %s", error)

    async def _concatenate_segments_util(
        self, segments_dir: Path, output_path: Path
    ) -> Optional[Path]:
        """Concatenate closed segments; own the child and only operation-local files."""
        owned_paths: list[Path] = []
        interrupted = False
        try:
            prepared = await run_in_thread_pool(
                self._prepare_concat, segments_dir, output_path, owned_paths
            )
            if prepared is None:
                return None
            manifest, temporary = prepared
            async with media_process(
                "ffmpeg",
                "-nostdin",
                "-y",
                "-f",
                "concat",
                "-safe",
                "0",
                "-i",
                str(manifest),
                "-c",
                "copy",
                "-avoid_negative_ts",
                "make_zero",
                str(temporary),
            ) as (process, output):
                _, stderr = await asyncio.wait_for(output.wait(), timeout=3600)
            if process.returncode != 0:
                logger.error(
                    "FFmpeg concatenation failed: %s", stderr.decode(errors="replace")
                )
                return None
            if await run_in_thread_pool(self._publish_concat, temporary, output_path):
                return output_path
            return None
        except asyncio.TimeoutError:
            logger.error("FFmpeg concatenation timeout (1 hour)")
            return None
        except Exception as error:
            logger.error("Error in segment concatenation: %s", error)
            return None
        finally:

            async def cleanup() -> None:
                await run_in_thread_pool(self._cleanup_concat_paths, owned_paths)

            drain = asyncio.create_task(cleanup())
            while not drain.done():
                try:
                    await asyncio.shield(drain)
                except asyncio.CancelledError:
                    interrupted = True
            await drain
            if interrupted:
                raise asyncio.CancelledError

    def _live_twitch_id(self, recording_id: int) -> str | None:
        with self._sessions() as db:
            return db.scalar(
                select(Streamer.twitch_id)
                .join(Stream, Stream.streamer_id == Streamer.id)
                .join(Recording, Recording.stream_id == Stream.id)
                .where(Recording.id == recording_id)
            )

    async def _check_if_streamer_still_live(self, recording_id: int) -> bool:
        """Close the catalog scope before consulting this owner's provider."""
        try:
            twitch_id = await run_in_thread_pool(self._live_twitch_id, recording_id)
            if twitch_id is None:
                return False
            client = self.twitch_api
            if client is None:
                from app.services.api.twitch_api import twitch_api

                client = twitch_api
            is_live = bool(await client.get_streams(user_ids=[twitch_id]))
            logger.info(
                "Live status check for recording %s: %s",
                recording_id,
                "LIVE" if is_live else "OFFLINE",
            )
            return is_live
        except Exception:
            logger.error("Live status check failed for recording %s", recording_id)
            return False  # Assume offline on error

    async def _check_if_stream_has_active_recording(
        self, orphaned_recording_id: int
    ) -> bool:
        """Check if the stream already has a different active recording running.

        This is important when we find orphaned segments but a new recording
        has already started for the same stream. In this case, we should NOT
        try to resume (which would fail), but instead concatenate the old
        segments immediately.
        """
        try:
            activity = await run_in_thread_pool(
                self._stream_recording_activity, orphaned_recording_id
            )
            if activity is None:
                return False
            stream_id, active_id = activity
            if active_id is not None:
                logger.info(
                    "Found active recording %s for stream %s (orphaned recording: %s)",
                    active_id,
                    stream_id,
                    orphaned_recording_id,
                )
                return True

            # The app-local cache stays on its owning loop; durable leases remain authority.
            try:
                active_recordings = self._recording_owner().get_active_recordings()
                for rec_id, rec_data in active_recordings.items():
                    if (
                        rec_data.get("stream_id") == stream_id
                        and rec_id != orphaned_recording_id
                    ):
                        logger.info(
                            "Found in-memory active recording %s for stream %s (orphaned recording: %s)",
                            rec_id,
                            stream_id,
                            orphaned_recording_id,
                        )
                        return True
            except Exception as error:
                logger.debug("Could not check in-memory recordings: %s", error)
            return False
        except Exception as error:
            logger.error("Error checking for active recording: %s", error)
            return False

    def _stream_recording_activity(
        self, recording_id: int
    ) -> tuple[int, int | None] | None:
        with self._sessions() as db:
            recording = db.get(Recording, recording_id)
            if recording is None:
                return None
            active = (
                db.query(Recording)
                .filter(
                    Recording.stream_id == recording.stream_id,
                    Recording.id != recording_id,
                    Recording.status == "recording",
                )
                .first()
            )
            return recording.stream_id, active.id if active is not None else None

    def _prepare_resume(self, recording_id: int) -> RecoveryResumeInput | None:
        from app.models import TwitchUpstreamLease

        with self._sessions() as db:
            recording = db.get(Recording, recording_id)
            if recording is None:
                logger.error("Recording %s not found", recording_id)
                return None
            stream = db.get(Stream, recording.stream_id)
            if stream is None or stream.streamer is None:
                logger.error("Recording stream or streamer not found during recovery")
                return None
            generation = db.scalar(
                select(TwitchUpstreamLease.generation).where(
                    TwitchUpstreamLease.channel_key == stream.streamer.twitch_id,
                    TwitchUpstreamLease.recording_id == recording_id,
                )
            )
            if generation is None:
                logger.warning(
                    "No persisted upstream generation for recording %s; deferring recovery",
                    recording_id,
                )
                return None
            return RecoveryResumeInput(stream.id, stream.streamer_id, generation)

    def _finish_prior_recording_after_resume(self, recording_id: int) -> None:
        with self._sessions() as db:
            recording = db.get(Recording, recording_id)
            if recording is not None and recording.status == "recording":
                now_utc = datetime.now(timezone.utc)
                recording.status = "stopped"
                recording.end_time = now_utc
                if recording.start_time:
                    start_time = recording.start_time
                    if start_time.tzinfo is None:
                        start_time = start_time.replace(tzinfo=timezone.utc)
                    recording.duration = int((now_utc - start_time).total_seconds())
                db.commit()

    async def _resume_live_recording(
        self, recording_id: int, segments_dir: Path, streamer_name: str
    ) -> bool:
        """Resume a live recording that was interrupted"""
        try:
            recording_manager = self._recording_owner()

            # Resume the recording (this will create a new segment in the same directory)
            logger.info(
                f"🔄 Attempting to resume live recording for {streamer_name} (recording_id={recording_id})"
            )

            value = await run_in_thread_pool(self._prepare_resume, recording_id)
            if value is None:
                return False

            # Start recording - this will automatically handle segment continuation
            resumed_recording_id = await recording_manager.start_recording(
                value.stream_id,
                value.streamer_id,
                resume_segments_dir=str(segments_dir),
                recovery_generation=value.generation,
            )

            if resumed_recording_id:
                try:
                    await run_in_thread_pool(
                        self._finish_prior_recording_after_resume, recording_id
                    )
                except Exception as bookkeeping_error:
                    logger.error(
                        "Recording %s resumed but prior-row bookkeeping failed: %s",
                        recording_id,
                        bookkeeping_error,
                    )
                logger.info(f"✅ Successfully resumed recording for {streamer_name}")
                await run_in_thread_pool(
                    self.activity_logger.log_post_processing_activity,
                    "RECORDING_RESUMED",
                    streamer_name,
                    f"Resumed live recording {recording_id} that was interrupted during restart",
                )
                return True
            logger.error(f"❌ Failed to resume recording for {streamer_name}")
            return False

        except Exception as e:
            logger.error(f"❌ Error resuming recording: {e}")
            return False

    async def _get_active_recording_paths(self) -> set[str]:
        """Protect live/uncertain captures; age and stale caches are not authority."""
        from app.services.recording.media_ownership import CaptureState, capture_state

        try:
            manager = self._recording_owner()
            cached_paths = {
                str(data["file_path"])
                for data in manager.get_active_recordings().values()
                if data.get("file_path")
            }
            snapshots = await manager.process_manager.capture_process_snapshot()

            def protected_paths() -> set[str]:
                paths = set(cached_paths)
                with self._sessions() as db:
                    for recording in (
                        db.query(Recording).filter(Recording.path.isnot(None)).all()
                    ):
                        if recording.path is None:
                            continue
                        state = capture_state(
                            db,
                            recording,
                            snapshots.get(f"stream_{recording.stream_id}"),
                        )
                        if state is CaptureState.DEAD:
                            paths.discard(recording.path)
                        elif (
                            state in {CaptureState.ALIVE, CaptureState.UNKNOWN}
                            or recording.status == "recording"
                        ):
                            paths.add(recording.path)
                # Resumed captures can own a directory not named after Recording.path.
                for local in snapshots.values():
                    if local.segment_directory:
                        directory = Path(local.segment_directory)
                        paths.add(
                            str(
                                directory.with_name(
                                    directory.name.replace("_segments", ".ts")
                                )
                            )
                        )
                return paths

            return await run_in_thread_pool(protected_paths)
        except Exception as error:
            raise RuntimeError(
                "Cannot safely inspect capture ownership for recovery"
            ) from error


# Singleton instance
_unified_recovery_service = None


async def get_unified_recovery_service() -> UnifiedRecoveryService:
    """Get the singleton unified recovery service"""
    global _unified_recovery_service
    if _unified_recovery_service is None:
        _unified_recovery_service = UnifiedRecoveryService()
    return _unified_recovery_service
