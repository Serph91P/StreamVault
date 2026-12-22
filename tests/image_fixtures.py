"""Generate and validate real test images without Pillow."""

import json
from pathlib import Path
import struct
import subprocess
import zlib


def rgb_png(
    width: int, height: int, pixels: bytes, *, grayscale: bool = False
) -> bytes:
    channels = 1 if grayscale else 3
    assert len(pixels) == width * height * channels

    def chunk(tag: bytes, data: bytes) -> bytes:
        return (
            struct.pack(">I", len(data))
            + tag
            + data
            + struct.pack(">I", zlib.crc32(tag + data))
        )

    rows = b"".join(
        b"\0" + pixels[i : i + width * channels]
        for i in range(0, len(pixels), width * channels)
    )
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(
            b"IHDR",
            struct.pack(">IIBBBBB", width, height, 8, 0 if grayscale else 2, 0, 0, 0),
        )
        + chunk(b"IDAT", zlib.compress(rows))
        + chunk(b"IEND", b"")
    )


def solid_jpeg(width: int, height: int, color: str) -> bytes:
    rgb = {"red": b"\xff\0\0", "blue": b"\0\0\xff"}[color]
    return encode_jpeg(width, height, rgb * (width * height))


def encode_jpeg(width: int, height: int, pixels: bytes) -> bytes:
    assert len(pixels) == width * height * 3
    result = subprocess.run(
        [
            "ffmpeg",
            "-hide_banner",
            "-loglevel",
            "error",
            "-f",
            "rawvideo",
            "-pixel_format",
            "rgb24",
            "-video_size",
            f"{width}x{height}",
            "-i",
            "pipe:0",
            "-frames:v",
            "1",
            "-threads",
            "1",
            "-c:v",
            "mjpeg",
            "-f",
            "image2pipe",
            "pipe:1",
        ],
        input=pixels,
        capture_output=True,
        check=True,
        timeout=10,
    )
    assert result.stdout.startswith(b"\xff\xd8")
    return result.stdout


def inspect_image(path: Path | str) -> tuple[str, tuple[int, int]]:
    probe = subprocess.run(
        [
            "ffprobe",
            "-v",
            "error",
            "-select_streams",
            "v:0",
            "-show_entries",
            "stream=codec_name,width,height",
            "-of",
            "json",
            str(path),
        ],
        capture_output=True,
        check=True,
        timeout=10,
    )
    stream = json.loads(probe.stdout)["streams"][0]
    subprocess.run(
        [
            "ffmpeg",
            "-v",
            "error",
            "-xerror",
            "-i",
            str(path),
            "-frames:v",
            "1",
            "-f",
            "null",
            "-",
        ],
        capture_output=True,
        check=True,
        timeout=10,
    )
    return {"mjpeg": "JPEG", "png": "PNG"}[stream["codec_name"]], (
        stream["width"],
        stream["height"],
    )
