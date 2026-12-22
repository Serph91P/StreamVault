"""Placeholder classification should not require the vulnerable Pillow runtime."""

import random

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
