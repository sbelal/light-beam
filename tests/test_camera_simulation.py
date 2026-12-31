"""Realistic smartphone camera photography stress tests for light-beam."""

from __future__ import annotations

from pathlib import Path

import cv2
import numpy as np
import pytest
from PIL import Image

from light_beam.batch import build_beam_plan, export_beam_plan
from light_beam.profiles import compute_canvas_geometry, get_profile
from light_beam.simulator import (
    CameraSimConfig,
    simulate_camera_capture,
    simulate_camera_capture_array,
)
from light_beam.unpacker import unpack_sources


SAMPLE_PYTHON_FILE = """\"\"\"Sample realistic Python script transferred via monitor-to-phone optical channel.\"\"\"

from __future__ import annotations

import json
import math
from dataclasses import dataclass


@dataclass
class SensorReading:
    sensor_id: str
    temperature_c: float
    humidity_pct: float

    def heat_index_c(self) -> float:
        t = self.temperature_c
        h = self.humidity_pct
        return round(t + 0.05 * h - 0.1 * math.sqrt(max(0.0, t)), 3)


def summarize(readings: list[SensorReading]) -> str:
    payload = [
        {"id": r.sensor_id, "temp": r.temperature_c, "hi": r.heat_index_c()}
        for r in readings
    ]
    return json.dumps(payload, indent=2)


if __name__ == "__main__":
    sample = [SensorReading(f"S-{i:02d}", 21.5 + i * 0.4, 48.0 + i) for i in range(10)]
    print(summarize(sample))
"""


def _encode_single(src: Path, out_dir: Path, *, encoded_path: str, profile: str) -> list[Path]:
    plan = build_beam_plan(
        [src],
        encoded_path=encoded_path,
        profile_name=profile,
        repair_ratio=0.0,
    )
    return export_beam_plan(plan, out_dir, generate_viewer=False)


@pytest.mark.parametrize("profile", ["robust", "balanced", "dense"])
def test_handheld_phone_camera_photo_all_profiles(tmp_path: Path, profile: str) -> None:
    src = tmp_path / "sensors.py"
    src.write_text(SAMPLE_PYTHON_FILE, encoding="utf-8")

    image_paths = _encode_single(
        src,
        tmp_path / f"enc_{profile}",
        encoded_path="iot/sensors.py",
        profile=profile,
    )

    sim_photos: list[Path] = []
    for idx, frame_png in enumerate(image_paths):
        photo_path = tmp_path / f"photo_{profile}_{idx}.jpg"
        cfg = CameraSimConfig(
            output_width=2400,
            output_height=1600,
            perspective_strength=0.06,
            rotation_deg=3.0 if idx % 2 == 0 else -2.5,
            blur_sigma=1.0,
            moire_amplitude=15.0,
            noise_sigma=6.5,
            brightness_gradient=0.25,
            jpeg_quality=76,
            seed=100 + idx,
        )
        simulate_camera_capture(frame_png, photo_path, config=cfg)
        sim_photos.append(photo_path)

    out_dir = tmp_path / f"dec_{profile}"
    dec = unpack_sources(sim_photos, output_dir=out_dir)
    assert len(dec.transfers) == 1
    assert dec.transfers[0].complete is True
    assert (out_dir / "iot" / "sensors.py").read_text(encoding="utf-8") == SAMPLE_PYTHON_FILE


def test_single_photo_survives_severe_glare_obliterating_entire_tile(tmp_path: Path) -> None:
    """In balanced mode (7+1 RS), wiping out 1 whole tile + camera distortion still decodes."""
    src = tmp_path / "glare_test.py"
    src.write_text(SAMPLE_PYTHON_FILE, encoding="utf-8")

    image_paths = _encode_single(
        src,
        tmp_path / "enc",
        encoded_path="tests/glare_test.py",
        profile="balanced",
    )
    assert len(image_paths) == 1

    # Paint a blinding white glare blob completely covering tile #2 on the monitor
    img = cv2.imread(str(image_paths[0]), cv2.IMREAD_COLOR)
    geom = compute_canvas_geometry(get_profile("balanced"))
    x0, y0, x1, y1 = geom.tiles[2].outer_box
    cv2.rectangle(img, (x0, y0), (x1, y1), (255, 255, 255), thickness=-1)
    glared_png = tmp_path / "glared_screen.png"
    cv2.imwrite(str(glared_png), img)

    photo = tmp_path / "glared_photo.jpg"
    simulate_camera_capture(
        glared_png,
        photo,
        config=CameraSimConfig(
            perspective_strength=0.05,
            blur_sigma=0.9,
            moire_amplitude=12.0,
            glare_spot=(0.65, 0.35, 110.0, 85.0),
            jpeg_quality=78,
            seed=7,
        ),
    )

    out_dir = tmp_path / "dec"
    dec = unpack_sources([photo], output_dir=out_dir)
    assert dec.transfers[0].complete is True
    assert (out_dir / "tests" / "glare_test.py").read_text(encoding="utf-8") == SAMPLE_PYTHON_FILE


def test_robust_mode_survives_two_completely_destroyed_tiles(tmp_path: Path) -> None:
    """In robust mode (6+2 RS), wiping out 2 entire QR tiles in one photo still decodes."""
    src = tmp_path / "robust_test.py"
    src.write_text("print('survives losing two whole tiles')\n" * 8, encoding="utf-8")

    image_paths = _encode_single(
        src,
        tmp_path / "enc",
        encoded_path="resilience/robust_test.py",
        profile="robust",
    )

    geom = compute_canvas_geometry(get_profile("robust"))
    photos = []
    for idx, png in enumerate(image_paths):
        img = cv2.imread(str(png), cv2.IMREAD_COLOR)
        for bad_tile in (1, 6):
            x0, y0, x1, y1 = geom.tiles[bad_tile].outer_box
            cv2.rectangle(img, (x0, y0), (x1, y1), (245, 245, 245), thickness=-1)
        damaged = tmp_path / f"damaged_{idx}.png"
        cv2.imwrite(str(damaged), img)
        photo = tmp_path / f"damaged_photo_{idx}.jpg"
        simulate_camera_capture(
            damaged,
            photo,
            config=CameraSimConfig(perspective_strength=0.06, blur_sigma=1.1, seed=55 + idx),
        )
        photos.append(photo)

    out_dir = tmp_path / "dec"
    dec = unpack_sources(photos, output_dir=out_dir)
    assert dec.transfers[0].complete is True
    assert (out_dir / "resilience" / "robust_test.py").read_text(encoding="utf-8") == (
        "print('survives losing two whole tiles')\n" * 8
    )


def test_multi_photo_tile_merging_recovers_heavily_occluded_shots(tmp_path: Path) -> None:
    """Two partial photos of the same frame (each missing 3 tiles) merge cleanly."""
    src = tmp_path / "merge_me.py"
    src.write_text(SAMPLE_PYTHON_FILE, encoding="utf-8")

    image_paths = _encode_single(
        src,
        tmp_path / "enc",
        encoded_path="merge/merge_me.py",
        profile="balanced",
    )
    geom = compute_canvas_geometry(get_profile("balanced"))
    orig = cv2.imread(str(image_paths[0]), cv2.IMREAD_COLOR)

    # Photo 1 loses tiles 0, 1, 2 (too many for single-shot RS)
    img1 = orig.copy()
    for t in (0, 1, 2):
        x0, y0, x1, y1 = geom.tiles[t].outer_box
        cv2.rectangle(img1, (x0, y0), (x1, y1), (255, 255, 255), thickness=-1)
    p1_src = tmp_path / "p1_src.png"
    p1_jpg = tmp_path / "p1.jpg"
    cv2.imwrite(str(p1_src), img1)
    simulate_camera_capture(p1_src, p1_jpg, config=CameraSimConfig(seed=11))

    # Photo 2 loses tiles 5, 6, 7 (also too many alone, but complements Photo 1!)
    img2 = orig.copy()
    for t in (5, 6, 7):
        x0, y0, x1, y1 = geom.tiles[t].outer_box
        cv2.rectangle(img2, (x0, y0), (x1, y1), (255, 255, 255), thickness=-1)
    p2_src = tmp_path / "p2_src.png"
    p2_jpg = tmp_path / "p2.jpg"
    cv2.imwrite(str(p2_src), img2)
    simulate_camera_capture(p2_src, p2_jpg, config=CameraSimConfig(seed=22))

    # Neither photo alone is enough
    solo = unpack_sources([p1_jpg], output_dir=tmp_path / "solo")
    assert solo.transfers[0].complete is False

    # Passing both photos merges their decoded tiles and recovers the exact file!
    merged_dir = tmp_path / "merged"
    merged = unpack_sources([p1_jpg, p2_jpg], output_dir=merged_dir)
    assert merged.transfers[0].complete is True
    assert (merged_dir / "merge" / "merge_me.py").read_text(encoding="utf-8") == SAMPLE_PYTHON_FILE


def test_exif_rotated_phone_photo_and_steep_perspective(tmp_path: Path) -> None:
    """Phone photo saved sideways with EXIF Orientation=6 and strong keystone angle."""
    src = tmp_path / "portrait_shot.py"
    src.write_text(SAMPLE_PYTHON_FILE, encoding="utf-8")

    image_paths = _encode_single(
        src,
        tmp_path / "enc",
        encoded_path="mobile/portrait_shot.py",
        profile="balanced",
    )

    sim_upright = tmp_path / "steep.jpg"
    simulate_camera_capture(
        image_paths[0],
        sim_upright,
        config=CameraSimConfig(
            output_width=2400,
            output_height=1600,
            perspective_strength=0.095,
            rotation_deg=-6.0,
            blur_sigma=1.15,
            moire_amplitude=16.0,
            brightness_gradient=0.30,
            jpeg_quality=72,
            seed=99,
        ),
    )

    # Rotate image pixels 90 deg CCW and tag EXIF Orientation=6 (rotate 90 CW on display)
    exif_photo = tmp_path / "exif_portrait.jpg"
    with Image.open(sim_upright) as im:
        rotated = im.rotate(90, expand=True)
        exif = rotated.getexif()
        exif[0x0112] = 6  # Orientation: Rotate 90 CW
        rotated.save(exif_photo, format="JPEG", quality=80, exif=exif)

    out_dir = tmp_path / "dec"
    dec = unpack_sources([exif_photo], output_dir=out_dir)
    assert dec.transfers[0].complete is True
    assert (out_dir / "mobile" / "portrait_shot.py").read_text(encoding="utf-8") == SAMPLE_PYTHON_FILE


def test_simulator_extended_optics_yuv420_barrel_and_rolling_shutter() -> None:
    """Verify generic camera simulator supports YUV 4:2:0, radial distortion, and rolling-shutter tears."""
    # Frame A: solid bright blue (BGR); Frame B: solid bright red (BGR)
    frame_a = np.full((640, 360, 3), (220, 40, 40), dtype=np.uint8)
    frame_b = np.full((640, 360, 3), (40, 40, 220), dtype=np.uint8)

    cfg = CameraSimConfig(
        output_width=540,
        output_height=960,
        screen_fill=0.80,
        perspective_strength=0.0,
        rotation_deg=0.0,
        barrel_k1=-0.12,
        blur_sigma=0.5,
        moire_amplitude=0.0,
        noise_sigma=0.0,
        brightness_gradient=0.0,
        rolling_shutter_tear=(0.50, 0.04),
        yuv420_subsample=True,
        jpeg_quality=None,
        seed=7,
    )
    out = simulate_camera_capture_array(frame_a, config=cfg, next_bgr=frame_b)
    assert out.shape == (960, 540, 3)

    # Top half of screen should remain blue-dominant; bottom half should transition to red-dominant
    top_patch = out[240:300, 240:300].mean(axis=(0, 1))
    bot_patch = out[660:720, 240:300].mean(axis=(0, 1))
    assert top_patch[0] > top_patch[2] + 80
    assert bot_patch[2] > bot_patch[0] + 80

    # Invalid inputs are rejected cleanly at the boundary
    with pytest.raises(ValueError):
        simulate_camera_capture_array(
            frame_a,
            config=CameraSimConfig(rolling_shutter_tear=(1.2, 0.05)),
        )
