"""Realistic smartphone camera-of-monitor simulator for testing and validation.

Simulates photographing a laptop screen or desktop monitor displaying a 1080p
light-beam frame: dark monitor bezel & room border, 3D perspective keystone tilt,
LCD moiré interference, optical lens blur, uneven illumination / vignetting,
specular reflection glare, camera sensor noise, and lossy JPEG compression.
"""

from __future__ import annotations

import io
import os
from dataclasses import dataclass
from pathlib import Path

import cv2
import numpy as np
from PIL import Image


@dataclass(frozen=True)
class CameraSimConfig:
    """Parameters describing a simulated smartphone capture of a display."""

    output_width: int = 2400
    output_height: int = 1600
    # Target fraction of camera output dimensions filled by the displayed canvas
    screen_fill: float = 0.80
    # Normalized corner shift magnitude (0.0 = straight on, 0.08 = strong handheld tilt)
    perspective_strength: float = 0.055
    rotation_deg: float = 2.5
    # Radial lens distortion coefficients (k1 < 0 simulates smartphone wide-angle barrel distortion)
    barrel_k1: float = 0.0
    barrel_k2: float = 0.0
    blur_sigma: float = 1.0
    moire_amplitude: float = 14.0
    moire_freq: float = 0.35
    noise_sigma: float = 6.0
    brightness_gradient: float = 0.22
    glare_spot: tuple[float, float, float, float] | None = None  # (nx, ny, radius_px, intensity)
    # Simulated camera Bayer-filter channel crosstalk fraction (0.0..0.35) & AWB RGB gains
    color_crosstalk: float = 0.0
    wb_gains: tuple[float, float, float] = (1.0, 1.0, 1.0)
    # Optional rolling-shutter mid-frame display tear: (tear_y_norm, blend_band_norm)
    rolling_shutter_tear: tuple[float, float] | None = None
    # Simulate smartphone YUV 4:2:0 (YUV_420_888 / 420v) 2x2 chroma subsampling
    yuv420_subsample: bool = False
    # Optional JPEG re-encoding quality (None disables JPEG compression for raw YUV capture)
    jpeg_quality: int | None = 78
    seed: int = 42


def _apply_radial_distortion(img: np.ndarray, k1: float, k2: float) -> np.ndarray:
    """Apply radial barrel/pincushion lens distortion in normalized camera coordinates."""
    if abs(k1) < 1e-7 and abs(k2) < 1e-7:
        return img
    h, w = img.shape[:2]
    cx = (w - 1) * 0.5
    cy = (h - 1) * 0.5
    norm_scale = max(cx, cy, 1.0)

    yy, xx = np.mgrid[0:h, 0:w].astype(np.float32)
    nx = (xx - cx) / norm_scale
    ny = (yy - cy) / norm_scale
    r2 = nx * nx + ny * ny
    # Inverse radial mapping so k1 < 0 produces outward barrel curvature on captured image
    factor = 1.0 - (k1 * r2 + k2 * r2 * r2)
    map_x = (nx * factor * norm_scale + cx).astype(np.float32)
    map_y = (ny * factor * norm_scale + cy).astype(np.float32)
    return cv2.remap(
        img,
        map_x,
        map_y,
        interpolation=cv2.INTER_LINEAR,
        borderMode=cv2.BORDER_REPLICATE,
    )


def _apply_yuv420_subsample(bgr: np.ndarray) -> np.ndarray:
    """Round-trip a BGR uint8 frame through YUV 4:2:0 (I420) 2x2 chroma subsampling."""
    h, w = bgr.shape[:2]
    pad_h = h % 2
    pad_w = w % 2
    work = (
        cv2.copyMakeBorder(bgr, 0, pad_h, 0, pad_w, cv2.BORDER_REPLICATE)
        if (pad_h or pad_w)
        else bgr
    )
    i420 = cv2.cvtColor(work, cv2.COLOR_BGR2YUV_I420)
    restored = cv2.cvtColor(i420, cv2.COLOR_YUV2BGR_I420)
    return restored[:h, :w]


def simulate_camera_capture_array(
    src_bgr: np.ndarray,
    config: CameraSimConfig | None = None,
    *,
    next_bgr: np.ndarray | None = None,
    output_path: str | os.PathLike[str] | None = None,
) -> np.ndarray:
    """Apply realistic smartphone camera-of-display distortions to an in-memory BGR image.

    Supports optional rolling-shutter mid-frame tearing when ``config.rolling_shutter_tear``
    and ``next_bgr`` are provided. Returns the resulting BGR uint8 numpy array.
    """
    if src_bgr is None or src_bgr.ndim != 3 or src_bgr.shape[2] != 3:
        raise ValueError("src_bgr must be a 3-channel (H, W, 3) BGR image")

    cfg = config or CameraSimConfig()
    if cfg.output_width <= 0 or cfg.output_height <= 0:
        raise ValueError("output_width and output_height must be positive")
    if not (0.1 <= cfg.screen_fill <= 0.98):
        raise ValueError("screen_fill must be in [0.1, 0.98]")

    rng = np.random.default_rng(cfg.seed)
    sh, sw = src_bgr.shape[:2]

    # 1. Embed the screen inside a dark monitor/phone bezel + background
    out_w, out_h = cfg.output_width, cfg.output_height
    bg = np.full((out_h, out_w, 3), (28, 30, 34), dtype=np.uint8)

    # Fit the screen into `cfg.screen_fill` of the camera frame
    scale = min((out_w * cfg.screen_fill) / sw, (out_h * cfg.screen_fill) / sh)
    disp_w, disp_h = sw * scale, sh * scale
    cx, cy = out_w / 2.0, out_h / 2.0

    dst_quad = np.array(
        [
            [cx - disp_w / 2.0, cy - disp_h / 2.0],
            [cx + disp_w / 2.0, cy - disp_h / 2.0],
            [cx + disp_w / 2.0, cy + disp_h / 2.0],
            [cx - disp_w / 2.0, cy + disp_h / 2.0],
        ],
        dtype=np.float32,
    )

    # Apply handheld rotation
    if abs(cfg.rotation_deg) > 1e-4:
        theta = np.deg2rad(cfg.rotation_deg)
        rot = np.array(
            [[np.cos(theta), -np.sin(theta)], [np.sin(theta), np.cos(theta)]],
            dtype=np.float32,
        )
        centered = dst_quad - np.array([[cx, cy]], dtype=np.float32)
        dst_quad = (centered @ rot.T) + np.array([[cx, cy]], dtype=np.float32)

    # Apply 3D keystone/perspective corner offsets
    if cfg.perspective_strength > 0:
        jitter_x = rng.uniform(-1.0, 1.0, size=4) * disp_w * cfg.perspective_strength
        jitter_y = rng.uniform(-1.0, 1.0, size=4) * disp_h * cfg.perspective_strength
        dst_quad[:, 0] += jitter_x.astype(np.float32)
        dst_quad[:, 1] += jitter_y.astype(np.float32)

    src_quad = np.array(
        [[0, 0], [sw - 1, 0], [sw - 1, sh - 1], [0, sh - 1]], dtype=np.float32
    )
    h_mat = cv2.getPerspectiveTransform(src_quad, dst_quad)

    # Slightly darker bezel polygon around the screen
    bezel_quad = dst_quad.copy()
    bezel_center = bezel_quad.mean(axis=0, keepdims=True)
    bezel_quad = bezel_center + (bezel_quad - bezel_center) * 1.04
    cv2.fillConvexPoly(bg, bezel_quad.astype(np.int32), (10, 10, 12))

    warped = cv2.warpPerspective(
        src_bgr,
        h_mat,
        (out_w, out_h),
        flags=cv2.INTER_LINEAR,
        borderMode=cv2.BORDER_CONSTANT,
        borderValue=(0, 0, 0),
    )

    # 1b. Optional rolling-shutter mid-frame display tear / exposure blend
    if cfg.rolling_shutter_tear is not None:
        tear_y_norm, blend_band_norm = cfg.rolling_shutter_tear
        if not (0.0 < tear_y_norm < 1.0):
            raise ValueError("rolling_shutter_tear[0] (tear_y_norm) must be in (0, 1)")
        if blend_band_norm < 0.0:
            raise ValueError("rolling_shutter_tear[1] (blend_band_norm) must be >= 0")
        if next_bgr is not None:
            if next_bgr.shape[:2] != (sh, sw):
                next_resized = cv2.resize(next_bgr, (sw, sh), interpolation=cv2.INTER_LINEAR)
            else:
                next_resized = next_bgr
        else:
            # Synthesize an inverted/shifted second frame if caller did not supply next_bgr
            next_resized = 255 - src_bgr
        warped_next = cv2.warpPerspective(
            next_resized,
            h_mat,
            (out_w, out_h),
            flags=cv2.INTER_LINEAR,
            borderMode=cv2.BORDER_CONSTANT,
            borderValue=(0, 0, 0),
        )
        yy_norm = np.linspace(0.0, 1.0, out_h, dtype=np.float32)
        half_band = max(1e-5, blend_band_norm * 0.5)
        alpha = np.clip((yy_norm - (tear_y_norm - half_band)) / (2.0 * half_band), 0.0, 1.0)
        warped = np.clip(
            warped.astype(np.float32) * (1.0 - alpha[:, None, None])
            + warped_next.astype(np.float32) * alpha[:, None, None],
            0,
            255,
        ).astype(np.uint8)

    mask = cv2.warpPerspective(
        np.full((sh, sw), 255, dtype=np.uint8),
        h_mat,
        (out_w, out_h),
        flags=cv2.INTER_NEAREST,
    )
    composed = bg.copy()
    composed[mask > 0] = warped[mask > 0]

    # 1c. Optional radial lens barrel/pincushion distortion
    if abs(cfg.barrel_k1) > 1e-7 or abs(cfg.barrel_k2) > 1e-7:
        composed = _apply_radial_distortion(composed, cfg.barrel_k1, cfg.barrel_k2)

    img_f = composed.astype(np.float32)

    # 2. LCD RGB subpixel moiré interference wave
    if cfg.moire_amplitude > 0:
        yy, xx = np.mgrid[0:out_h, 0:out_w].astype(np.float32)
        wave1 = np.sin(2.0 * np.pi * cfg.moire_freq * (xx * 0.92 + yy * 0.39))
        wave2 = np.sin(2.0 * np.pi * (cfg.moire_freq * 0.73) * (yy * 0.96 - xx * 0.28))
        moire = (wave1 * 0.65 + wave2 * 0.35) * cfg.moire_amplitude
        img_f += moire[:, :, None]

    # 2b. Simulated Bayer filter color crosstalk + monitor/phone Auto White Balance tint
    if cfg.color_crosstalk > 0.0 or cfg.wb_gains != (1.0, 1.0, 1.0):
        c = float(cfg.color_crosstalk)
        # BGR crosstalk mixing matrix (each primary bleeds fraction c into neighboring channels)
        mix_bgr = np.array(
            [
                [1.0 - c, c * 0.75, c * 0.25],
                [c * 0.50, 1.0 - c, c * 0.50],
                [c * 0.25, c * 0.75, 1.0 - c],
            ],
            dtype=np.float32,
        )
        # Apply white-balance gains (specified in RGB order -> convert to BGR)
        gains_bgr = np.array(
            [cfg.wb_gains[2], cfg.wb_gains[1], cfg.wb_gains[0]], dtype=np.float32
        )
        img_f = np.tensordot(img_f, mix_bgr.T, axes=([2], [0])) * gains_bgr[None, None, :]

    # 3. Uneven monitor illumination / camera vignetting
    if cfg.brightness_gradient > 0:
        yy, xx = np.mgrid[0:out_h, 0:out_w].astype(np.float32)
        nx = (xx / max(1, out_w - 1)) * 2.0 - 1.0
        ny = (yy / max(1, out_h - 1)) * 2.0 - 1.0
        vignette = 1.0 - cfg.brightness_gradient * (0.45 * nx * nx + 0.45 * ny * ny + 0.25 * nx)
        img_f *= vignette[:, :, None]

    # 4. Optional bright specular glare spot (e.g. ceiling light / window reflection)
    if cfg.glare_spot is not None:
        gx_norm, gy_norm, radius, intensity = cfg.glare_spot
        gx = gx_norm * out_w
        gy = gy_norm * out_h
        yy, xx = np.mgrid[0:out_h, 0:out_w].astype(np.float32)
        dist2 = (xx - gx) ** 2 + (yy - gy) ** 2
        glare = np.exp(-dist2 / (2.0 * max(1.0, radius) ** 2)) * intensity
        img_f += glare[:, :, None]

    # 5. Optical defocus / handshake blur
    if cfg.blur_sigma > 0:
        img_f = cv2.GaussianBlur(img_f, (0, 0), cfg.blur_sigma)

    # 6. Camera sensor noise
    if cfg.noise_sigma > 0:
        noise = rng.normal(0.0, cfg.noise_sigma, size=img_f.shape).astype(np.float32)
        img_f += noise

    clipped = np.clip(img_f, 0, 255).astype(np.uint8)

    # 6b. Optional YUV 4:2:0 chroma subsampling (CameraX YUV_420_888 / iOS 420v)
    if cfg.yuv420_subsample:
        clipped = _apply_yuv420_subsample(clipped)

    # 7. Optional lossy JPEG re-encoding (like smartphone camera photo output)
    if cfg.jpeg_quality is not None:
        rgb = cv2.cvtColor(clipped, cv2.COLOR_BGR2RGB)
        pil_img = Image.fromarray(rgb)
        buf = io.BytesIO()
        pil_img.save(buf, format="JPEG", quality=int(cfg.jpeg_quality))
        buf.seek(0)

        if output_path is not None:
            out_p = Path(output_path)
            out_p.parent.mkdir(parents=True, exist_ok=True)
            out_p.write_bytes(buf.getvalue())

        decoded_bgr = cv2.imdecode(
            np.frombuffer(buf.getvalue(), dtype=np.uint8), cv2.IMREAD_COLOR
        )
        return decoded_bgr

    if output_path is not None:
        out_p = Path(output_path)
        out_p.parent.mkdir(parents=True, exist_ok=True)
        cv2.imwrite(str(out_p), clipped)
    return clipped


def simulate_camera_capture(
    source_image_path: str | os.PathLike[str],
    output_path: str | os.PathLike[str] | None = None,
    config: CameraSimConfig | None = None,
    *,
    next_image_path: str | os.PathLike[str] | None = None,
) -> np.ndarray:
    """Apply realistic monitor-photo distortions to a rendered light-beam image.

    Returns the resulting BGR numpy image (and saves it to `output_path` if provided).
    """
    src_bgr = cv2.imread(str(source_image_path), cv2.IMREAD_COLOR)
    if src_bgr is None:
        raise FileNotFoundError(f"Could not read source image: {source_image_path}")

    next_bgr: np.ndarray | None = None
    if next_image_path is not None:
        next_bgr = cv2.imread(str(next_image_path), cv2.IMREAD_COLOR)
        if next_bgr is None:
            raise FileNotFoundError(f"Could not read next frame image: {next_image_path}")

    return simulate_camera_capture_array(
        src_bgr,
        config=config,
        next_bgr=next_bgr,
        output_path=output_path,
    )
