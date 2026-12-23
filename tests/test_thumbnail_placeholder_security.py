"""Placeholder classification should not require the vulnerable Pillow runtime."""

import random
from unittest.mock import Mock

import pytest
from tests.image_fixtures import encode_jpeg, rgb_png
from app.services.media.thumbnail_service import ThumbnailService


@pytest.mark.asyncio
async def test_placeholder_classification_without_pillow():
    service = ThumbnailService()
    gray = rgb_png(128, 128, bytes([100, 100, 100]) * (128 * 128))
    randomizer = random.Random(842)
    pixels = bytes(
        c
        for _ in range(128 * 128)
        for c in (
            randomizer.randrange(200, 256),
            randomizer.randrange(180),
            randomizer.randrange(190),
        )
    )
    color = rgb_png(128, 128, pixels)
    jpeg = encode_jpeg(128, 128, pixels)
    assert len(jpeg) > 5120
    assert await service._is_placeholder_image(gray) is True
    assert await service._is_placeholder_image(color) is False
    assert await service._is_placeholder_image(jpeg) is False
    assert await service._is_placeholder_image(b"not an image") is False


@pytest.mark.asyncio
async def test_placeholder_decoder_rejects_oversized_images():
    image = rgb_png(2049, 2049, bytes([100, 100, 100]) * (2049 * 2049))
    assert await ThumbnailService()._is_placeholder_image(image) is False


@pytest.mark.parametrize(
    "ppm",
    [
        b"P5\n1 1\n255\nabc",
        b"P6\n0 1\n255\n",
        b"P6\n1 1\n255\nab",
        b"P6\n2049 2049\n255\nabc",
        b"P6\n1 1\n256\nabc",
    ],
)
def test_decoded_rgb_header_and_payload_must_agree(ppm):
    with pytest.raises(ValueError):
        ThumbnailService._rgb_statistics(ppm)


def test_rgb_statistics_count_all_pixels_and_channels():
    average, ratio = ThumbnailService._rgb_statistics(
        b"P6\n2 1\n255\n" + bytes([20, 40, 60, 40, 40, 100])
    )
    assert average == (30, 40, 80)
    assert ratio == pytest.approx(4 / 6)


@pytest.mark.asyncio
@pytest.mark.parametrize("size", [0, ThumbnailService._MAX_THUMBNAIL_BYTES + 1])
async def test_empty_or_oversized_input_never_starts_decoder(monkeypatch, size):
    decoder = Mock(side_effect=AssertionError("decoder must not start"))
    monkeypatch.setattr("app.services.media.thumbnail_service.media_process", decoder)
    assert await ThumbnailService()._is_placeholder_image(b"x" * size) is False
    decoder.assert_not_called()


@pytest.mark.asyncio
async def test_missing_plex_source_does_not_create_thumbnails(tmp_path):
    await ThumbnailService()._create_plex_compatible_thumbnails(
        str(tmp_path / "capture.mp4"), tmp_path / "missing.jpg"
    )
    assert list(tmp_path.iterdir()) == []


@pytest.mark.asyncio
async def test_plex_copy_preserves_existing_valid_artwork(tmp_path):
    existing = tmp_path / "poster.jpg"
    source = tmp_path / "source.jpg"
    pixels = random.Random(123).randbytes(128 * 128 * 3)
    existing.write_bytes(encode_jpeg(128, 128, pixels))
    original = existing.read_bytes()
    source.write_bytes(
        encode_jpeg(128, 128, random.Random(124).randbytes(128 * 128 * 3))
    )
    await ThumbnailService()._create_plex_compatible_thumbnails(
        str(tmp_path / "capture.mp4"), source
    )
    assert existing.read_bytes() == original
    assert (tmp_path / "capture-thumb.jpg").read_bytes() == source.read_bytes()
