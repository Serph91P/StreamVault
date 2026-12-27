import os
import asyncio
from pathlib import Path

from app.utils.media_process import media_process
import logging
import time
from collections import Counter
from typing import Optional
from collections.abc import Callable

from sqlalchemy.orm import Session, joinedload

from app.database import SessionLocal
from app.models import Stream, StreamMetadata
from app.utils.async_db_utils import run_in_thread_pool

# unified_image_service imported lazily to avoid directory creation at import time

logger = logging.getLogger("streamvault")


class ThumbnailService:
    def __init__(self, *, session_factory: Callable[[], Session] | None = None):
        self._session_factory = session_factory

    def _sessions(self) -> Session:
        return (self._session_factory or SessionLocal)()

    def _persist_thumbnail(self, stream_id: int, thumbnail_path: str) -> None:
        with self._sessions() as db:
            metadata: StreamMetadata | None = (
                db.query(StreamMetadata)
                .filter(StreamMetadata.stream_id == stream_id)
                .first()
            )
            if metadata is None:
                metadata = StreamMetadata(stream_id=stream_id)
                db.add(metadata)
            metadata.thumbnail_path = thumbnail_path
            db.commit()

    @staticmethod
    def _valid_thumbnail(path: str, minimum_size: int = 1000) -> bool:
        return os.path.exists(path) and os.path.getsize(path) > minimum_size

    async def close(self) -> None:
        """Close resources (now handled by unified_image_service)"""

    async def get_stream_thumbnail(
        self, username: str, width: int = 1280, height: int = 720
    ) -> str:
        """Generiert Twitch-Vorschaubild-URL für einen laufenden Stream"""
        # Füge einen Timestamp-Parameter hinzu, um Caching zu vermeiden
        timestamp = int(time.time())
        return f"https://static-cdn.jtvnw.net/previews-ttv/live_user_{username}-{width}x{height}.jpg?t={timestamp}"

    async def download_thumbnail(
        self, stream_id: int, output_dir: str
    ) -> str | Path | None:
        """Lädt das Stream-Thumbnail herunter und erstellt nur das korrekte Format"""
        with SessionLocal() as db:
            stream = (
                db.query(Stream)
                .options(joinedload(Stream.streamer))
                .filter(Stream.id == stream_id)
                .first()
            )
            if not stream:
                logger.warning(
                    f"Stream with ID {stream_id} not found in thumbnail_service"
                )
                return None

            # Streamer via relationship (already loaded)
            streamer = stream.streamer
            if not streamer:
                logger.warning(
                    f"Streamer not found for stream {stream_id} in thumbnail_service"
                )
                return None

            # Verwende das korrekte Format basierend auf der recording_path
            if stream.recording_path:
                recording_path = Path(stream.recording_path)
                base_filename = recording_path.stem
                video_dir = recording_path.parent
                thumbnail_path = video_dir / f"{base_filename}-thumb.jpg"
            else:
                # Fallback to output_dir if no recording_path
                os.makedirs(output_dir, exist_ok=True)
                thumbnail_path = Path(output_dir) / f"{streamer.username}_thumbnail.jpg"

            # Prüfen, ob bereits ein Thumbnail existiert
            if thumbnail_path.exists():
                logger.debug(f"Thumbnail already exists: {thumbnail_path}")
                return str(thumbnail_path)

            # URL generieren
            url = await self.get_stream_thumbnail(streamer.username)

            try:
                # Lazy import to avoid directory creation at module load time
                from app.services.unified_image_service import unified_image_service

                # Use unified_image_service for download
                session = await unified_image_service._get_session()
                async with session.stream(
                    "GET", url, follow_redirects=True
                ) as response:
                    if response.status_code == 200:
                        content_type = response.headers.get("content-type", "")
                        if "image" in content_type:
                            image_data = b"".join(
                                [chunk async for chunk in response.chunks]
                            )

                            # Prüfen, ob es ein Platzhalter-Bild ist
                            if await self._is_placeholder_image(image_data):
                                logger.warning(
                                    f"Thumbnail for stream {stream_id} is a placeholder image, skipping"
                                )
                                return None

                            with open(thumbnail_path, "wb") as f:
                                f.write(image_data)

                            # Metadata aktualisieren
                            metadata = stream.stream_metadata
                            if not metadata:
                                metadata = StreamMetadata(stream_id=stream_id)
                                db.add(metadata)

                            metadata.thumbnail_path = str(thumbnail_path)
                            metadata.thumbnail_url = url
                            db.commit()
                        else:
                            logger.warning(
                                f"Invalid content type for thumbnail: {content_type}"
                            )
                            return None

                        # Auch in das Verzeichnis mit dem Video kopieren, falls es schon existiert
                        try:
                            if metadata.json_path:
                                metadata_video_dir = os.path.dirname(metadata.json_path)
                                base_filename = os.path.splitext(
                                    os.path.basename(metadata.json_path)
                                )[0]
                                base_filename = base_filename.replace(
                                    ".info", ""
                                )  # Entferne ".info" wenn vorhanden

                                # Kopiere in verschiedene Standard-Formate für Plex und andere Media Server
                                import shutil

                                plex_thumbnail_path = os.path.join(
                                    metadata_video_dir, f"{base_filename}-thumb.jpg"
                                )
                                poster_path = os.path.join(
                                    metadata_video_dir, "poster.jpg"
                                )

                                shutil.copy2(thumbnail_path, plex_thumbnail_path)
                                shutil.copy2(thumbnail_path, poster_path)
                                logger.info(
                                    f"Copied thumbnail to Plex format: {plex_thumbnail_path}"
                                )
                        except Exception as e:
                            logger.error(
                                f"Error copying thumbnail to video directory: {e}",
                                exc_info=True,
                            )

                        logger.info(
                            f"Downloaded thumbnail for stream {stream_id} to {thumbnail_path}"
                        )
                        return thumbnail_path
                    else:
                        logger.warning(
                            f"Failed to download thumbnail, status: {response.status_code}"
                        )
            except Exception as e:
                logger.error(f"Error downloading thumbnail: {e}")

            return None

    # Twitch delivers thumbnails at 1280x720. Bound the decode scope even for
    # malformed or unexpectedly large images, and use only already-shipped FFmpeg.
    _MAX_THUMBNAIL_BYTES = 16 * 1024 * 1024
    _MAX_THUMBNAIL_PIXELS = 4 * 1024 * 1024

    @staticmethod
    def _rgb_statistics(ppm: bytes) -> tuple[tuple[int, int, int], float]:
        """Read FFmpeg's P6 RGB output and calculate per-channel statistics."""
        magic, dimensions, maximum, pixels = ppm.split(b"\n", 3)
        width, height = (int(value) for value in dimensions.split())
        count = width * height
        if (
            magic != b"P6"
            or maximum != b"255"
            or width <= 0
            or height <= 0
            or count > ThumbnailService._MAX_THUMBNAIL_PIXELS
            or len(pixels) != count * 3
        ):
            raise ValueError("Invalid or oversized decoded thumbnail")
        channels = [Counter(pixels[offset::3]) for offset in range(3)]
        averages = tuple(
            sum(value * frequency for value, frequency in channel.items()) // count
            for channel in channels
        )
        dominant_ratio = sum(max(channel.values()) for channel in channels) / (
            count * 3
        )
        return (averages[0], averages[1], averages[2]), dominant_ratio

    async def _is_placeholder_image(self, image_data: bytes) -> bool:
        """Classify a thumbnail using an isolated, bounded FFmpeg image decode."""
        try:
            if not image_data or len(image_data) > self._MAX_THUMBNAIL_BYTES:
                raise ValueError("Thumbnail input exceeds decode limits")
            # This child owns stdin/stdout via communicate; the process supervisor
            # owns admission, timeout/cancellation cleanup and parent-death handling.
            async with asyncio.timeout(10):
                async with media_process(
                    "ffmpeg",
                    "-hide_banner",
                    "-loglevel",
                    "error",
                    "-xerror",
                    "-protocol_whitelist",
                    "pipe",
                    "-f",
                    "image2pipe",
                    "-codec_whitelist",
                    "mjpeg,png,webp,gif,bmp",
                    "-max_pixels",
                    str(self._MAX_THUMBNAIL_PIXELS),
                    "-threads",
                    "1",
                    "-i",
                    "pipe:0",
                    "-frames:v",
                    "1",
                    "-an",
                    "-sn",
                    "-dn",
                    "-c:v",
                    "ppm",
                    "-threads",
                    "1",
                    "-f",
                    "image2pipe",
                    "pipe:1",
                    kind="probe",
                    drain=False,
                    stdin=asyncio.subprocess.PIPE,
                ) as (process, _):
                    ppm, _ = await process.communicate(image_data)
                    if process.returncode != 0:
                        raise ValueError("FFmpeg could not decode thumbnail")
            avg_color, dominant_ratio = await run_in_thread_pool(
                self._rgb_statistics, ppm
            )
            r, g, b = avg_color
            is_gray_placeholder = (
                80 <= r <= 140
                and 80 <= g <= 140
                and 80 <= b <= 140
                and abs(r - g) < 20
                and abs(g - b) < 20
                and abs(r - b) < 20
            )
            is_too_small = len(image_data) < 5120
            is_low_contrast = dominant_ratio > 0.7
            result = is_gray_placeholder or is_too_small or is_low_contrast
            if result:
                logger.info(
                    f"Detected placeholder image: gray={is_gray_placeholder}, small={is_too_small}, low_contrast={is_low_contrast}, avg_color={avg_color}, size={len(image_data)} bytes"
                )
            return result
        except Exception as e:
            logger.warning(f"Error checking for placeholder image: {e}")
            # Preserve the legacy contract when decoding failed.
            return False

    async def ensure_thumbnail(
        self, stream_id: int, output_dir: str
    ) -> str | Path | None:
        """Stellt sicher, dass ein Thumbnail existiert - versucht zuerst Twitch, dann Video-Extraktion"""
        with SessionLocal() as db:
            stream = (
                db.query(Stream)
                .options(joinedload(Stream.streamer))
                .filter(Stream.id == stream_id)
                .first()
            )
            if not stream:
                logger.warning(
                    f"Stream with ID {stream_id} not found in ensure_thumbnail"
                )
                return None

            # Streamer via relationship (already loaded)
            streamer = stream.streamer
            if not streamer:
                logger.warning(
                    f"Streamer not found for stream {stream_id} in ensure_thumbnail"
                )
                return None

            # Verzeichnis erstellen
            os.makedirs(output_dir, exist_ok=True)
            thumbnail_path = os.path.join(
                output_dir, f"{streamer.username}_thumbnail.jpg"
            )

            # Zuerst versuchen, das Twitch-Thumbnail zu laden
            twitch_thumbnail = await self.download_thumbnail(stream_id, output_dir)

            # Wenn das fehlschlägt, versuche die Extraktion aus dem Video
            if (
                not twitch_thumbnail
                or not os.path.exists(twitch_thumbnail)
                or os.path.getsize(twitch_thumbnail) < 1000
            ):
                logger.info(
                    f"Twitch thumbnail failed, trying video extraction for stream {stream_id}"
                )

                # Suche nach der MP4-Datei
                metadata: StreamMetadata | None = (
                    db.query(StreamMetadata)
                    .filter(StreamMetadata.stream_id == stream_id)
                    .first()
                )
                if metadata and metadata.json_path:
                    video_dir = os.path.dirname(metadata.json_path)
                    video_files = [
                        f for f in os.listdir(video_dir) if f.endswith(".mp4")
                    ]

                    if video_files:
                        video_path = os.path.join(video_dir, video_files[0])
                        # FFmpeg-Befehl zum Extrahieren eines besseren Frames
                        # Nehme Frame bei 10% der Videolänge für ein besseres Bild
                        cmd = [
                            "ffmpeg",
                            "-i",
                            video_path,
                            "-ss",
                            "00:00:30",  # 30 Sekunden ins Video
                            "-vframes",
                            "1",
                            "-q:v",
                            "1",  # Höchste Qualität
                            "-y",
                            thumbnail_path,
                        ]

                        try:
                            # Use the logging service to create per-streamer logs
                            from app.services.system.logging_service import (
                                logging_service,
                            )

                            if logging_service:
                                streamer_log_path = logging_service.log_ffmpeg_start(
                                    "thumbnail_extract", cmd, streamer.username
                                )
                                logger.info(
                                    f"FFmpeg logs will be written to: {streamer_log_path}"
                                )

                            async with media_process(*cmd) as (process, output):
                                stdout, stderr = await output.wait()

                            # Log the FFmpeg output using the logging service
                            if logging_service:
                                logging_service.log_ffmpeg_output(
                                    "thumbnail_extract",
                                    stdout,
                                    stderr,
                                    process.returncode,
                                    streamer.username,
                                )

                            if (
                                os.path.exists(thumbnail_path)
                                and os.path.getsize(thumbnail_path) > 1000
                            ):
                                # Aktualisiere Metadaten
                                if not metadata:
                                    metadata = StreamMetadata(stream_id=stream_id)
                                    db.add(metadata)

                                metadata.thumbnail_path = thumbnail_path
                                db.commit()

                                # Kopiere das Thumbnail auch in das Verzeichnis mit dem passenden Namen für Plex
                                if metadata.json_path:
                                    try:
                                        video_dir = os.path.dirname(metadata.json_path)
                                        base_filename = os.path.splitext(
                                            os.path.basename(metadata.json_path)
                                        )[0]
                                        base_filename = base_filename.replace(
                                            ".info", ""
                                        )  # Entferne ".info" wenn vorhanden

                                        # Kopiere in verschiedene Standard-Formate für Plex und andere Media Server
                                        import shutil

                                        plex_thumbnail_path = os.path.join(
                                            video_dir, f"{base_filename}-thumb.jpg"
                                        )
                                        poster_path = os.path.join(
                                            video_dir, "poster.jpg"
                                        )

                                        shutil.copy2(
                                            thumbnail_path, plex_thumbnail_path
                                        )
                                        shutil.copy2(thumbnail_path, poster_path)
                                        logger.info(
                                            f"Copied extracted thumbnail to Plex format: {plex_thumbnail_path}"
                                        )
                                    except Exception as e:
                                        logger.error(
                                            f"Error copying extracted thumbnail to video directory: {e}",
                                            exc_info=True,
                                        )

                                logger.info(
                                    f"Successfully extracted thumbnail from video for stream {stream_id}"
                                )
                                return thumbnail_path
                        except Exception as e:
                            logger.error(
                                f"Error extracting thumbnail from video: {e}",
                                exc_info=True,
                            )

            # Wenn wir hier sind, haben wir entweder ein Twitch-Thumbnail oder gar keins
            # Prüfe nochmal, ob wir ein Thumbnail in den Metadaten haben, falls alles andere fehlgeschlagen ist
            if (
                metadata
                and metadata.thumbnail_path
                and os.path.exists(metadata.thumbnail_path)
            ):
                logger.info(
                    f"Using existing thumbnail from metadata for stream {stream_id}"
                )

                # Stelle sicher, dass das Thumbnail auch mit dem richtigen Namen im Verzeichnis liegt,
                # damit die Plex-Integration es korrekt findet
                if metadata.json_path:
                    try:
                        video_dir = os.path.dirname(metadata.json_path)
                        base_filename = os.path.splitext(
                            os.path.basename(metadata.json_path)
                        )[0]
                        base_filename = base_filename.replace(
                            ".info", ""
                        )  # Entferne ".info" wenn vorhanden

                        # Kopiere das Thumbnail in das Verzeichnis mit standardisierten Namen für Plex
                        plex_thumbnail_path = os.path.join(
                            video_dir, f"{base_filename}-thumb.jpg"
                        )
                        poster_path = os.path.join(video_dir, "poster.jpg")

                        import shutil

                        if (
                            not os.path.exists(plex_thumbnail_path)
                            or os.path.getsize(plex_thumbnail_path) < 1000
                        ):
                            shutil.copy2(metadata.thumbnail_path, plex_thumbnail_path)
                            logger.info(
                                f"Copied thumbnail to Plex-friendly format: {plex_thumbnail_path}"
                            )

                        if not os.path.exists(poster_path):
                            shutil.copy2(metadata.thumbnail_path, poster_path)
                            logger.info(
                                f"Copied thumbnail to Plex poster: {poster_path}"
                            )
                    except Exception as e:
                        logger.error(
                            f"Error copying thumbnail to standardized location: {e}",
                            exc_info=True,
                        )

                return metadata.thumbnail_path

            return twitch_thumbnail

    async def extract_thumbnail_from_video(
        self, video_path: str, output_path: str, timestamp: str = "00:05:00"
    ) -> bool:
        """Extrahiert ein Thumbnail aus der Video-Datei an einer bestimmten Zeitstelle"""
        process: asyncio.subprocess.Process | None = None
        communicated = False
        cancelled = False
        try:
            # Verwende FFmpeg, um ein Frame aus der Mitte des Videos zu extrahieren
            cmd = [
                "ffmpeg",
                "-ss",
                timestamp,  # Springe zu dieser Zeitstelle (5 Minuten in den Stream)
                "-i",
                video_path,
                "-vframes",
                "1",  # Nur ein Frame
                "-q:v",
                "2",  # Hohe Qualität
                "-y",  # Überschreibe existierende Datei
                output_path,
            ]

            async with media_process(*cmd) as (process, output):
                stdout, stderr = await output.wait()
            communicated = True
            if process.returncode == 0 and await run_in_thread_pool(
                self._valid_thumbnail, output_path
            ):
                logger.info(
                    f"Successfully extracted thumbnail from video at {timestamp}: {output_path}"
                )
                return True
            else:
                logger.warning(
                    f"Failed to extract thumbnail from video. Return code: {process.returncode}"
                )
                if stderr:
                    logger.warning(
                        f"FFmpeg stderr: {stderr.decode('utf-8', errors='ignore')}"
                    )
                return False

        except asyncio.CancelledError:
            cancelled = True
            raise
        except Exception as e:
            logger.error(f"Error extracting thumbnail from video: {e}", exc_info=True)
            return False
        finally:

            async def cleanup() -> None:
                try:
                    if process is not None and not communicated:
                        if process.returncode is None:
                            try:
                                process.kill()
                            except ProcessLookupError:
                                pass
                        await process.communicate()
                finally:
                    if cancelled and process is not None:
                        await run_in_thread_pool(
                            Path(output_path).unlink, missing_ok=True
                        )

            drain = asyncio.create_task(cleanup())
            interrupted = False
            while not drain.done():
                try:
                    await asyncio.shield(drain)
                except asyncio.CancelledError:
                    cancelled = True
                    interrupted = True
            drain.result()
            if interrupted:
                raise asyncio.CancelledError

    async def ensure_thumbnail_with_fallback(
        self, stream_id: int, output_dir: str, video_path: str | None = None
    ) -> str | Path | None:
        """Stellt sicher, dass ein hochwertiges Thumbnail existiert - mit Video-Fallback bei Placeholder"""
        with SessionLocal() as db:
            stream = (
                db.query(Stream)
                .options(joinedload(Stream.streamer))
                .filter(Stream.id == stream_id)
                .first()
            )
            if not stream:
                logger.warning(
                    f"Stream with ID {stream_id} not found in ensure_thumbnail_with_fallback"
                )
                return None

            # Streamer via relationship (already loaded)
            streamer = stream.streamer
            if not streamer:
                logger.warning(
                    f"Streamer not found for stream {stream_id} in ensure_thumbnail_with_fallback"
                )
                return None

            # Verzeichnis erstellen
            os.makedirs(output_dir, exist_ok=True)
            thumbnail_path = os.path.join(
                output_dir, f"{streamer.username}_thumbnail.jpg"
            )

            # Zuerst versuchen, das Twitch-Thumbnail zu laden
            twitch_thumbnail = await self.download_thumbnail(stream_id, output_dir)

            # Wenn das fehlschlägt, versuche die Extraktion aus dem Video
            if (
                not twitch_thumbnail
                or not os.path.exists(twitch_thumbnail)
                or os.path.getsize(twitch_thumbnail) < 1000
            ):
                logger.info(
                    f"Twitch thumbnail failed, trying video extraction for stream {stream_id}"
                )

                # Suche nach der MP4-Datei
                metadata: StreamMetadata | None = (
                    db.query(StreamMetadata)
                    .filter(StreamMetadata.stream_id == stream_id)
                    .first()
                )
                if metadata and metadata.json_path:
                    video_dir = os.path.dirname(metadata.json_path)
                    video_files = [
                        f for f in os.listdir(video_dir) if f.endswith(".mp4")
                    ]

                    if video_files:
                        video_path = os.path.join(video_dir, video_files[0])
                        # Versuche, ein Thumbnail aus dem Video zu extrahieren
                        success = await self.extract_thumbnail_from_video(
                            video_path, thumbnail_path
                        )

                        if success:
                            # Aktualisiere Metadaten
                            if not metadata:
                                metadata = StreamMetadata(stream_id=stream_id)
                                db.add(metadata)

                            metadata.thumbnail_path = thumbnail_path
                            db.commit()

                            # Kopiere das Thumbnail auch in das Verzeichnis mit dem passenden Namen für Plex
                            if metadata.json_path:
                                try:
                                    video_dir = os.path.dirname(metadata.json_path)
                                    base_filename = os.path.splitext(
                                        os.path.basename(metadata.json_path)
                                    )[0]
                                    base_filename = base_filename.replace(
                                        ".info", ""
                                    )  # Entferne ".info" wenn vorhanden

                                    # Kopiere in verschiedene Standard-Formate für Plex und andere Media Server
                                    import shutil

                                    plex_thumbnail_path = os.path.join(
                                        video_dir, f"{base_filename}-thumb.jpg"
                                    )
                                    poster_path = os.path.join(video_dir, "poster.jpg")

                                    shutil.copy2(thumbnail_path, plex_thumbnail_path)
                                    shutil.copy2(thumbnail_path, poster_path)
                                    logger.info(
                                        f"Copied extracted thumbnail to Plex format: {plex_thumbnail_path}"
                                    )
                                except Exception as e:
                                    logger.error(
                                        f"Error copying extracted thumbnail to video directory: {e}",
                                        exc_info=True,
                                    )

                            logger.info(
                                f"Successfully extracted thumbnail from video for stream {stream_id}"
                            )
                            return thumbnail_path

            # Wenn wir hier sind, haben wir entweder ein Twitch-Thumbnail oder gar keins
            # Prüfe nochmal, ob wir ein Thumbnail in den Metadaten haben, falls alles andere fehlgeschlagen ist
            if (
                metadata
                and metadata.thumbnail_path
                and os.path.exists(metadata.thumbnail_path)
            ):
                logger.info(
                    f"Using existing thumbnail from metadata for stream {stream_id}"
                )

                # Stelle sicher, dass das Thumbnail auch mit dem richtigen Namen im Verzeichnis liegt,
                # damit die Plex-Integration es korrekt findet
                if metadata.json_path:
                    try:
                        video_dir = os.path.dirname(metadata.json_path)
                        base_filename = os.path.splitext(
                            os.path.basename(metadata.json_path)
                        )[0]
                        base_filename = base_filename.replace(
                            ".info", ""
                        )  # Entferne ".info" wenn vorhanden

                        # Kopiere das Thumbnail in das Verzeichnis mit standardisierten Namen für Plex
                        plex_thumbnail_path = os.path.join(
                            video_dir, f"{base_filename}-thumb.jpg"
                        )
                        poster_path = os.path.join(video_dir, "poster.jpg")

                        import shutil

                        if (
                            not os.path.exists(plex_thumbnail_path)
                            or os.path.getsize(plex_thumbnail_path) < 1000
                        ):
                            shutil.copy2(metadata.thumbnail_path, plex_thumbnail_path)
                            logger.info(
                                f"Copied thumbnail to Plex-friendly format: {plex_thumbnail_path}"
                            )

                        if not os.path.exists(poster_path):
                            shutil.copy2(metadata.thumbnail_path, poster_path)
                            logger.info(
                                f"Copied thumbnail to Plex poster: {poster_path}"
                            )
                    except Exception as e:
                        logger.error(
                            f"Error copying thumbnail to standardized location: {e}",
                            exc_info=True,
                        )

                return metadata.thumbnail_path

            return twitch_thumbnail

    async def create_unified_thumbnail(
        self, stream_id: int, mp4_path: str
    ) -> Optional[str]:
        """Create a single, unified thumbnail in the correct format

        This replaces all the complex thumbnail generation with a simple, unified approach.
        Only creates {base_filename}-thumb.jpg next to the video file.

        Args:
            stream_id: Stream ID for database updates
            mp4_path: Path to the MP4 file

        Returns:
            Path to the generated thumbnail or None on failure
        """
        try:
            mp4_path_obj = Path(mp4_path)
            if not await run_in_thread_pool(mp4_path_obj.exists):
                logger.error(f"MP4 file not found: {mp4_path}")
                return None

            # Generate the unified thumbnail path
            base_filename = mp4_path_obj.stem
            video_dir = mp4_path_obj.parent
            thumbnail_path = video_dir / f"{base_filename}-thumb.jpg"

            logger.info(f"Creating unified thumbnail: {mp4_path} -> {thumbnail_path}")

            # Check if thumbnail already exists and is valid
            if await run_in_thread_pool(
                self._valid_thumbnail, str(thumbnail_path), 1024
            ):
                logger.debug(f"Valid thumbnail already exists: {thumbnail_path}")
                return str(thumbnail_path)

            # Extract thumbnail from video at 5-second mark
            success = await self.extract_thumbnail_from_video(
                str(mp4_path), str(thumbnail_path), "00:00:05"
            )

            if success and await run_in_thread_pool(thumbnail_path.exists):
                # Update database metadata
                await run_in_thread_pool(
                    self._persist_thumbnail, stream_id, str(thumbnail_path)
                )

                logger.info(f"Successfully created unified thumbnail: {thumbnail_path}")
                return str(thumbnail_path)
            else:
                logger.error(f"Failed to extract thumbnail from {mp4_path}")
                return None

        except Exception as e:
            logger.error(f"Error creating unified thumbnail for {mp4_path}: {e}")
            return None

    async def generate_thumbnail_from_mp4(
        self, stream_id: int, mp4_path: str
    ) -> str | Path | None:
        """Generate thumbnail from MP4 file with all Plex/Emby compatibility features

        Args:
            stream_id: Stream ID for database updates
            mp4_path: Path to the MP4 file

        Returns:
            Path to the generated thumbnail or None on failure
        """
        try:
            # Get stream info from database with eager loading
            with SessionLocal() as db:
                stream = (
                    db.query(Stream)
                    .options(joinedload(Stream.streamer))
                    .filter(Stream.id == stream_id)
                    .first()
                )
                if not stream:
                    logger.warning(
                        f"Stream {stream_id} not found for thumbnail generation"
                    )
                    return None

                streamer = stream.streamer
                if not streamer:
                    logger.warning(
                        f"Streamer for stream {stream_id} not found for thumbnail generation"
                    )
                    return None

            # Create output directory for thumbnail
            output_dir = os.path.dirname(mp4_path)
            os.makedirs(output_dir, exist_ok=True)

            # Generate thumbnail path
            thumbnail_path = os.path.join(
                output_dir, f"{streamer.username}_thumbnail.jpg"
            )

            # Try different timestamps to find a good frame
            timestamps = ["00:02:00", "00:05:00", "00:01:00", "00:10:00", "00:00:30"]

            for timestamp in timestamps:
                logger.info(
                    f"Attempting to extract thumbnail from MP4 at {timestamp} for {streamer.username}"
                )

                success = await self.extract_thumbnail_from_video(
                    video_path=mp4_path, output_path=thumbnail_path, timestamp=timestamp
                )

                if (
                    success
                    and os.path.exists(thumbnail_path)
                    and os.path.getsize(thumbnail_path) > 1000
                ):
                    logger.info(
                        f"Successfully extracted thumbnail from MP4 at {timestamp}: {thumbnail_path}"
                    )

                    # Update database with thumbnail path
                    with SessionLocal() as db:
                        metadata: StreamMetadata | None = (
                            db.query(StreamMetadata)
                            .filter(StreamMetadata.stream_id == stream_id)
                            .first()
                        )
                        if not metadata:
                            metadata = StreamMetadata(stream_id=stream_id)
                            db.add(metadata)

                        metadata.thumbnail_path = thumbnail_path
                        db.commit()

                    # Create Plex-compatible thumbnail files
                    await self._create_plex_compatible_thumbnails(
                        mp4_path, thumbnail_path
                    )

                    logger.info(
                        f"THUMBNAIL_SUCCESS: Generated from MP4 at {timestamp} for {streamer.username}"
                    )
                    return thumbnail_path

            # If all timestamps failed, try Twitch thumbnail as fallback
            logger.warning(
                f"Failed to extract thumbnail from MP4, trying Twitch fallback for {streamer.username}"
            )

            twitch_thumbnail = await self.download_thumbnail(stream_id, output_dir)
            if twitch_thumbnail and os.path.exists(twitch_thumbnail):
                logger.info(
                    f"Successfully downloaded Twitch fallback thumbnail: {twitch_thumbnail}"
                )
                await self._create_plex_compatible_thumbnails(
                    mp4_path, twitch_thumbnail
                )
                return twitch_thumbnail
            else:
                logger.error(
                    f"Both MP4 extraction and Twitch download failed for {streamer.username}"
                )
                return None

        except Exception as e:
            logger.error(f"Error generating thumbnail from MP4: {e}", exc_info=True)
            return None

    async def _create_plex_compatible_thumbnails(
        self, mp4_path: str, source_thumbnail_path: str | Path
    ) -> None:
        """Create Plex/Emby-compatible thumbnail files in multiple formats"""
        try:
            if not os.path.exists(source_thumbnail_path):
                logger.warning(
                    f"Source thumbnail does not exist: {source_thumbnail_path}"
                )
                return

            video_dir = os.path.dirname(mp4_path)
            base_filename = os.path.splitext(os.path.basename(mp4_path))[0]

            # Create various thumbnail formats for different media servers
            thumbnail_formats = [
                f"{base_filename}-thumb.jpg",  # Plex thumbnail
                f"{base_filename}.jpg",  # Alternative format
                "poster.jpg",  # Plex poster
                "folder.jpg",  # Generic folder image
            ]

            import shutil

            for format_name in thumbnail_formats:
                target_path = os.path.join(video_dir, format_name)
                try:
                    if (
                        not os.path.exists(target_path)
                        or os.path.getsize(target_path) < 1000
                    ):
                        shutil.copy2(source_thumbnail_path, target_path)
                        logger.debug(f"Created thumbnail format: {target_path}")
                except Exception as e:
                    logger.warning(
                        f"Failed to create thumbnail format {format_name}: {e}"
                    )

            logger.info(f"Created Plex-compatible thumbnails in {video_dir}")

        except Exception as e:
            logger.error(f"Error creating Plex-compatible thumbnails: {e}")


# Global thumbnail service instance
thumbnail_service = ThumbnailService()
