"""Target-local remux scratch; released queue locks are the only cleanup proof."""

import fcntl
import os
import stat
from collections.abc import Iterator
from contextlib import contextmanager
from hashlib import file_digest, sha256
from itertools import islice
from pathlib import Path
from uuid import UUID, uuid4
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from app.utils.queue_ownership import QueueOwnerFile


def _uuid(value: str) -> bool:
    try:
        return str(UUID(value)) == value
    except ValueError:
        return False


def prepare_remux_stage(output: str, owner: "QueueOwnerFile") -> str:
    root = _stage_root(Path(output))
    root.mkdir(mode=0o700, exist_ok=True)
    reap_remux_stages(Path(output), owner)
    directory = root / owner.token
    if directory.is_symlink():
        raise OSError("Remux owner scratch must not be a symlink")
    directory.mkdir(mode=0o700, exist_ok=True)
    path = directory / f"{uuid4()}.mp4"
    with path.open("xb"):
        pass
    return str(path)


def reap_remux_stages(output: Path, owner: "QueueOwnerFile") -> None:
    root = _stage_root(output)
    if not root.is_dir():
        return
    # Bounded, target-local cleanup, never a global scan or expiry-based steal.
    for directory in islice(root.iterdir(), 32):
        if (
            directory.is_symlink()
            or not directory.is_dir()
            or not _uuid(directory.name)
        ):
            continue
        if directory.name == owner.token:
            continue
        with owner.dead_owner(directory.name) as dead:
            if not dead:
                continue
            for file in islice(directory.iterdir(), 32):
                if file.suffix in {".mp4", ".ffmeta"} and _uuid(file.stem):
                    file.unlink(missing_ok=True)
            try:
                directory.rmdir()
            except OSError:
                pass  # Unknown files or a bounded remainder stay untouched.


def _stage_root(output: Path) -> Path:
    root = output.with_name(f".{output.name}.processing")
    if root.is_symlink():
        raise OSError("Remux scratch root must not be a symlink")
    return root


@contextmanager
def remux_publication_lock(output: Path) -> Iterator[None]:
    """Serialize short publish/register steps, not FFmpeg, across workers."""
    fd = os.open(output.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def pending_remux_receipt(output: Path, recording_id: int) -> Path | None:
    paths = _stage_root(output).glob(f"pending-{recording_id}-*")
    receipt = next(paths, None)
    if next(paths, None) is not None:
        raise ValueError("Ambiguous remux publication receipt")
    return receipt


def _target_fingerprint(previous: os.stat_result | None) -> str:
    identity = (
        (previous.st_dev, previous.st_ino, previous.st_ctime_ns) if previous else None
    )
    return sha256(repr(identity).encode()).hexdigest()


def _media_fingerprint(
    media: Path, output: Path, source: Path, recording_id: int
) -> str:
    source_stat = source.lstat()
    if not stat.S_ISREG(source_stat.st_mode):
        raise ValueError("Published TS is not a regular file")
    with open(
        media,
        "rb",
        opener=lambda name, flags: os.open(name, flags | os.O_NOFOLLOW | os.O_NONBLOCK),
    ) as file:
        before = os.fstat(file.fileno())
        if not stat.S_ISREG(before.st_mode):
            raise ValueError("Remux output is not a regular file")
        digest = file_digest(file, "sha256")
        if before.st_ctime_ns != os.fstat(file.fileno()).st_ctime_ns:
            raise ValueError("Remux output changed while checking its receipt")
    digest.update(
        repr(
            (
                str(output),
                str(source),
                recording_id,
                source_stat.st_dev,
                source_stat.st_ino,
                source_stat.st_mtime_ns,
                before.st_dev,
                before.st_ino,
                before.st_mtime_ns,
            )
        ).encode()
    )
    return digest.hexdigest()


def _stream_fingerprint(stream_path: str | None) -> str:
    return sha256(repr(stream_path).encode()).hexdigest()


def remux_receipt(
    media: Path,
    output: Path,
    source: Path,
    recording_id: int,
    stream_path: str | None,
    previous: os.stat_result | None,
) -> Path:
    """Bind the witness to the media, the old catalog path and the pre-move target."""
    media_key = _media_fingerprint(media, output, source, recording_id)
    stream_key = _stream_fingerprint(stream_path)
    target_key = _target_fingerprint(previous)
    return (
        _stage_root(output)
        / f"pending-{recording_id}-{media_key}-{stream_key}-{target_key}"
    )


def remux_receipt_matches(
    receipt: Path,
    media: Path,
    output: Path,
    source: Path,
    recording_id: int,
    stream_path: str | None,
    *,
    before_move: bool = False,
    previous: os.stat_result | None = None,
) -> bool:
    parts = receipt.name.removeprefix(f"pending-{recording_id}-").split("-")
    if len(parts) != 3 or any(
        len(part) != 64 or any(char not in "0123456789abcdef" for char in part)
        for part in parts
    ):
        return False
    media_key, stream_key, target_key = parts
    return (
        (stream_path == str(output) or stream_key == _stream_fingerprint(stream_path))
        and (not before_move or target_key == _target_fingerprint(previous))
        and media_key == _media_fingerprint(media, output, source, recording_id)
    )


def create_remux_receipt(stage: Path, receipt: Path) -> None:
    receipt.parent.mkdir(mode=0o700, exist_ok=True)
    # Keep an independent name for this inode across queue owner/process changes.
    # Queue staging GC only visits the UUID subdirectories below this root.
    os.link(stage, receipt, follow_symlinks=False)
