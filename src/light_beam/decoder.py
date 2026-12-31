"""Camera-resilient decoder for light-beam images and smartphone photos.

Decoding pipeline per image:
  1. Load with EXIF orientation normalization.
  2. Pass 1: Fast direct multi-QR detection via zxing-cpp.
  3. Pass 2: De-moiré smoothing, CLAHE contrast normalization, GlobalHistogram
     binarization, and area-downscaled anti-aliasing (for high-MP phone photos).
  4. Pass 3: Perspective dewarping (anchored via already-decoded QR corners or
     the 4 concentric corner fiducial markers) followed by per-tile ROI
     cropping and adaptive thresholding / sharpening / multi-scale decoding.
  5. Tile-level merging across multiple photos + Reed-Solomon erasure recovery
     + SHA-256 verification and safe path reconstruction.
"""

from __future__ import annotations

import os
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path

import cv2
import numpy as np
import zxingcpp
from PIL import Image, ImageOps

from .base45 import Base45Error, b45decode
from .erasure import ErasureDecodeError, decode_shards
from .profiles import (
    DEFAULT_PROFILE,
    MAX_IMAGE_HEIGHT,
    MAX_IMAGE_WIDTH,
    PROFILES,
    CanvasGeometry,
    compute_canvas_geometry,
)
from .protocol import (
    FrameBlock,
    FrameMetadata,
    ProtocolError,
    RepairBlock,
    TilePacket,
    reassemble_file,
    reconstruct_payload_from_tiles,
    sanitize_output_relpath,
    unpack_frame_block,
    unpack_tile,
)

IMAGE_EXTENSIONS = {".png", ".jpg", ".jpeg", ".webp", ".bmp", ".tif", ".tiff"}
VIDEO_EXTENSIONS = {".mp4", ".mov", ".mkv", ".webm", ".avi", ".m4v"}


@dataclass
class DetectedTile:
    """A valid light-beam tile along with its detected pixel corners in the photo."""

    packet: TilePacket
    # (TL, TR, BR, BL) corners in source image coordinates, or None if unavailable
    corners: np.ndarray | None = None


@dataclass
class ImageScanReport:
    """Diagnostic summary of scanning a single image or camera photo."""

    image_path: Path
    image_size: tuple[int, int]
    tiles_found: dict[tuple[int, int], dict[int, TilePacket]]
    passes_used: list[str]
    frames_reconstructed: dict[tuple[int, int], FrameBlock]
    repairs_reconstructed: dict[tuple[int, int], RepairBlock] = field(default_factory=dict)


@dataclass
class TransferStatus:
    """Progress and reconstruction state for a single transfer_id."""

    transfer_id: int
    total_frames: int
    file_name: str | None = None
    file_path: str | None = None
    file_size: int | None = None
    sha256_hex: str | None = None
    decoded_frames: list[int] = field(default_factory=list)
    missing_frames: list[int] = field(default_factory=list)
    partial_frames: dict[int, tuple[int, int]] = field(default_factory=dict)
    complete: bool = False
    output_file: Path | None = None
    error: str | None = None
    batch_id: int | None = None
    batch_total_frames: int | None = None
    batch_frame_indices: list[int] = field(default_factory=list)


@dataclass
class BatchSetStatus:
    """Whole-set capture progress and completion state for a beamed batch_id."""

    batch_id: int
    total_frames: int
    captured_frames: list[int] = field(default_factory=list)
    missing_frames: list[int] = field(default_factory=list)
    transfer_ids: list[int] = field(default_factory=list)
    complete: bool = False
    repair_frames_received: int = 0
    recovered_via_repair: int = 0


@dataclass
class DecodeResult:
    """Aggregate result of decoding one or more images/photos."""

    scanned_images: list[ImageScanReport]
    transfers: list[TransferStatus]
    recovered_files: list[Path]
    batches: list[BatchSetStatus] = field(default_factory=list)

    @property
    def is_complete(self) -> bool:
        """True when >=1 transfer was seen and every transfer and whole set is complete."""
        if not self.transfers:
            return False
        if not all(t.complete for t in self.transfers):
            return False
        if self.batches and not all(b.complete for b in self.batches):
            return False
        return True


def _load_bgr_image(path: Path) -> np.ndarray:
    """Load an image applying EXIF orientation tags and return uint8 BGR."""
    with Image.open(path) as pil_img:
        pil_img = ImageOps.exif_transpose(pil_img)
        if pil_img.mode == "L":
            gray = np.array(pil_img, dtype=np.uint8)
            return cv2.cvtColor(gray, cv2.COLOR_GRAY2BGR)
        rgb = np.array(pil_img.convert("RGB"), dtype=np.uint8)
        return cv2.cvtColor(rgb, cv2.COLOR_RGB2BGR)


def has_color_qr_chroma(bgr: np.ndarray) -> bool:
    """Fast (<0.3ms) detector for 3-channel RGB-multiplexed color QR frames."""
    if bgr.ndim != 3 or bgr.shape[2] < 3:
        return False
    # Point-sample (not INTER_AREA average!) so small RGB QR modules do not blur into gray
    h, w = bgr.shape[:2]
    sy = max(1, h // 90)
    sx = max(1, w // 160)
    small = bgr[::sy, ::sx, :3].astype(np.int16)
    b, g, r = small[:, :, 0], small[:, :, 1], small[:, :, 2]
    c_max = np.maximum(r, np.maximum(g, b))
    c_min = np.minimum(r, np.minimum(g, b))
    vivid = (c_max - c_min) >= 35
    if float(np.mean(vivid)) < 0.06:
        return False
    # Require all 3 vivid primaries (at >=0.3% each) so warm desks/walls around monochrome frames
    # never false-trigger while warm Night-Light AWB + glare color frames always pass.
    r_dom = float(np.mean((r - np.maximum(g, b)) >= 20))
    g_dom = float(np.mean((g - np.maximum(r, b)) >= 20))
    b_dom = float(np.mean((b - np.maximum(r, g)) >= 20))
    return r_dom >= 0.003 and g_dom >= 0.003 and b_dom >= 0.003


def _stretch_channel(ch: np.ndarray) -> np.ndarray:
    """Percentile-normalize a single uint8 channel to full 0..255 dynamic range."""
    p02, p98 = np.percentile(ch, (2.0, 98.0))
    span = float(p98 - p02)
    if span < 12.0:
        return ch
    out = np.clip((ch.astype(np.float32) - float(p02)) * (255.0 / span), 0.0, 255.0)
    return out.astype(np.uint8)


def _chroma_deconvolve_bgr(bgr: np.ndarray) -> np.ndarray:
    """Restore 4:2:0 subsampled Cr/Cb sharpness and remove sharp Green ghosting from R and B.

    Smartphone cameras & JPEG/MP4 encode Y at full resolution while Cr/Cb are 2x2 low-pass
    filtered. Sharpening Cr/Cb and lightly matching Y bandwidth for R/B (while keeping G sharp)
    recovers all 24/24 tiles on real-world phone photos.
    """
    ycrcb = cv2.cvtColor(bgr[:, :, :3], cv2.COLOR_BGR2YCrCb).astype(np.float32)
    y = ycrcb[:, :, 0]
    cr = ycrcb[:, :, 1] - 128.0
    cb = ycrcb[:, :, 2] - 128.0

    y_blur = cv2.GaussianBlur(y, (0, 0), 1.1)
    cr_blur = cv2.GaussianBlur(cr, (0, 0), 1.5)
    cb_blur = cv2.GaussianBlur(cb, (0, 0), 1.5)

    cr_s = cr + 1.6 * (cr - cr_blur)
    cb_s = cb + 1.8 * (cb - cb_blur)

    r_rec = np.clip(y_blur + 1.4025 * cr_s, 0.0, 255.0)
    g_rec = bgr[:, :, 1].astype(np.float32)
    b_rec = np.clip(y_blur + 1.7730 * cb_s, 0.0, 255.0)
    return np.stack([b_rec, g_rec, r_rec], axis=2).astype(np.uint8)


def _unmix_bgr_with_primaries(
    bgr: np.ndarray,
    k_rgb: np.ndarray,
    r_rgb: np.ndarray,
    g_rgb: np.ndarray,
    b_rgb: np.ndarray,
    *,
    damping: float = 0.72,
) -> tuple[np.ndarray, np.ndarray, np.ndarray] | None:
    """Invert the 3x3 observed primary matrix [R-K, G-K, B-K] with damping to cancel crosstalk & AWB."""
    mat = np.column_stack([r_rgb - k_rgb, g_rgb - k_rgb, b_rgb - k_rgb]).astype(np.float64)
    try:
        if not np.all(np.isfinite(mat)) or np.linalg.cond(mat) > 25.0:
            return None
        inv = np.linalg.inv(mat).astype(np.float32) * 255.0
    except np.linalg.LinAlgError:
        return None

    diag = np.diag(
        [
            255.0 / max(20.0, float(r_rgb[0] - k_rgb[0])),
            255.0 / max(20.0, float(g_rgb[1] - k_rgb[1])),
            255.0 / max(20.0, float(b_rgb[2] - k_rgb[2])),
        ]
    ).astype(np.float32)
    blend = (damping * inv + (1.0 - damping) * diag).astype(np.float32)

    rgb = bgr[:, :, 2::-1].astype(np.float32)
    shifted = rgb - k_rgb.astype(np.float32)
    unmixed = np.tensordot(shifted, blend.T, axes=([2], [0]))
    unmixed_u8 = np.clip(unmixed, 0.0, 255.0).astype(np.uint8)
    return (
        np.ascontiguousarray(unmixed_u8[:, :, 0]),
        np.ascontiguousarray(unmixed_u8[:, :, 1]),
        np.ascontiguousarray(unmixed_u8[:, :, 2]),
    )


def _estimate_blind_color_unmix(
    bgr: np.ndarray,
) -> tuple[np.ndarray, np.ndarray, np.ndarray] | None:
    """Chroma-deconvolve 4:2:0 subsampling, then estimate screen-bounded (K, R, G, B) primaries."""
    clean_bgr = _chroma_deconvolve_bgr(bgr)
    small = cv2.resize(clean_bgr, (320, 180), interpolation=cv2.INTER_AREA)
    c_max = np.max(small, axis=2)
    c_min = np.min(small, axis=2)
    ys, xs = np.nonzero((c_max - c_min) >= 35)
    if ys.size >= 40:
        y0, y1 = int(ys.min()), int(ys.max())
        x0, x1 = int(xs.min()), int(xs.max())
        if (x1 - x0) > 48 and (y1 - y0) > 27:
            pad_x = int((x1 - x0) * 0.05)
            pad_y = int((y1 - y0) * 0.05)
            small = small[y0 + pad_y : y1 - pad_y + 1, x0 + pad_x : x1 - pad_x + 1]

    rgb = small[:, :, ::-1].reshape(-1, 3).astype(np.float32)
    n = rgb.shape[0]
    if n < 64:
        return None
    k_count = max(12, n // 40)

    luma = rgb[:, 0] + rgb[:, 1] + rgb[:, 2]
    dark_idx = np.argpartition(luma, k_count)[:k_count]
    k_raw = np.mean(rgb[dark_idx], axis=0)

    r_score = rgb[:, 0] - np.maximum(rgb[:, 1], rgb[:, 2])
    g_score = rgb[:, 1] - np.maximum(rgb[:, 0], rgb[:, 2])
    b_score = rgb[:, 2] - np.maximum(rgb[:, 0], rgb[:, 1])

    p_count = max(12, n // 65)
    r_rgb = np.mean(rgb[np.argpartition(r_score, n - p_count)[-p_count:]], axis=0)
    g_rgb = np.mean(rgb[np.argpartition(g_score, n - p_count)[-p_count:]], axis=0)
    b_rgb = np.mean(rgb[np.argpartition(b_score, n - p_count)[-p_count:]], axis=0)
    k_rgb = np.array(
        [
            min(float(k_raw[0]), float(g_rgb[0]), float(b_rgb[0])),
            min(float(k_raw[1]), float(r_rgb[1]), float(b_rgb[1])),
            min(float(k_raw[2]), float(r_rgb[2]), float(g_rgb[2])),
        ],
        dtype=np.float32,
    )
    return _unmix_bgr_with_primaries(clean_bgr, k_rgb, r_rgb, g_rgb, b_rgb)


def _estimate_swatch_color_unmix(
    warped_bgr: np.ndarray,
    geometry: CanvasGeometry,
) -> tuple[np.ndarray, np.ndarray, np.ndarray] | None:
    """Measure the stationary 5-patch (W, K, R, G, B) calibration bars on a warped 1080p frame."""
    boxes = geometry.color_swatch_boxes
    if len(boxes) < 5:
        return None
    clean_bgr = _chroma_deconvolve_bgr(warped_bgr)
    h, w = clean_bgr.shape[:2]
    best_primaries: tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray] | None = None
    best_score = -1.0

    for row_start in range(0, len(boxes) - 4, 5):
        samples: list[np.ndarray] = []
        valid_row = True
        for sx0, sy0, sx1, sy1 in boxes[row_start : row_start + 5]:
            pw, ph = sx1 - sx0, sy1 - sy0
            ix0 = max(0, sx0 + pw // 4)
            iy0 = max(0, sy0 + ph // 4)
            ix1 = min(w, sx1 - pw // 4)
            iy1 = min(h, sy1 - ph // 4)
            if ix1 <= ix0 or iy1 <= iy0:
                valid_row = False
                break
            patch = clean_bgr[iy0:iy1, ix0:ix1, 2::-1]
            samples.append(np.median(patch.reshape(-1, 3), axis=0).astype(np.float32))
        if not valid_row:
            continue
        _w_rgb, k_rgb, r_rgb, g_rgb, b_rgb = samples
        score = float(
            min(
                r_rgb[0] - max(r_rgb[1], r_rgb[2]),
                g_rgb[1] - max(g_rgb[0], g_rgb[2]),
                b_rgb[2] - max(b_rgb[0], b_rgb[1]),
            )
        )
        if score > best_score:
            best_score = score
            best_primaries = (k_rgb, r_rgb, g_rgb, b_rgb)

    if best_primaries is None or best_score < 20.0:
        return None
    return _unmix_bgr_with_primaries(clean_bgr, *best_primaries)


def _extract_corners(barcode: zxingcpp.Barcode) -> np.ndarray | None:
    pos = getattr(barcode, "position", None)
    if pos is None:
        return None
    try:
        pts = np.array(
            [
                [pos.top_left.x, pos.top_left.y],
                [pos.top_right.x, pos.top_right.y],
                [pos.bottom_right.x, pos.bottom_right.y],
                [pos.bottom_left.x, pos.bottom_left.y],
            ],
            dtype=np.float32,
        )
        return pts
    except Exception:
        return None


def _parse_barcodes(barcodes: list[zxingcpp.Barcode]) -> list[DetectedTile]:
    found: list[DetectedTile] = []
    for bc in barcodes:
        text = bc.text
        if not text:
            continue
        try:
            raw = b45decode(text.strip())
            pkt = unpack_tile(raw)
        except (Base45Error, ProtocolError):
            continue
        found.append(DetectedTile(packet=pkt, corners=_extract_corners(bc)))
    return found


def _scan_array(
    img: np.ndarray,
    *,
    binarizer: zxingcpp.Binarizer = zxingcpp.Binarizer.LocalAverage,
    try_denoise: bool = False,
    try_downscale: bool = True,
    try_rotate: bool = True,
) -> list[DetectedTile]:
    barcodes = zxingcpp.read_barcodes(
        img,
        formats=zxingcpp.BarcodeFormat.QRCode,
        try_rotate=try_rotate,
        try_downscale=try_downscale,
        try_invert=False,
        binarizer=binarizer,
        try_denoise=try_denoise,
    )
    return _parse_barcodes(barcodes)


def _merge_detected(
    store: dict[tuple[int, int], dict[int, DetectedTile]],
    detected: list[DetectedTile],
    scale_x: float = 1.0,
    scale_y: float = 1.0,
    keep_corners: bool = True,
) -> int:
    added = 0
    for item in detected:
        key = (item.packet.transfer_id, item.packet.frame_index)
        frame_map = store[key]
        if item.packet.tile_index not in frame_map:
            corners = None
            if keep_corners and item.corners is not None:
                corners = item.corners.copy()
                corners[:, 0] *= scale_x
                corners[:, 1] *= scale_y
            frame_map[item.packet.tile_index] = DetectedTile(
                packet=item.packet, corners=corners
            )
            added += 1
        elif (
            keep_corners
            and frame_map[item.packet.tile_index].corners is None
            and item.corners is not None
        ):
            corners = item.corners.copy()
            corners[:, 0] *= scale_x
            corners[:, 1] *= scale_y
            frame_map[item.packet.tile_index].corners = corners
    return added


def _all_frames_recoverable(store: dict[tuple[int, int], dict[int, DetectedTile]]) -> bool:
    if not store:
        return False
    for frame_map in store.values():
        if not frame_map:
            return False
        sample = next(iter(frame_map.values())).packet
        if len(frame_map) < sample.data_tiles:
            return False
    return True


def _geometry_for_tile_count(total_tiles: int) -> CanvasGeometry:
    """Return canonical 1920x1080 geometry matching the detected tile count."""
    for name in (DEFAULT_PROFILE, *PROFILES.keys()):
        prof = PROFILES[name]
        if prof.total_tiles == total_tiles:
            return compute_canvas_geometry(prof, MAX_IMAGE_WIDTH, MAX_IMAGE_HEIGHT)
    return compute_canvas_geometry(PROFILES[DEFAULT_PROFILE], MAX_IMAGE_WIDTH, MAX_IMAGE_HEIGHT)


def _compute_homography_from_tiles(
    frame_tiles: dict[int, DetectedTile],
    geometry: CanvasGeometry,
) -> np.ndarray | None:
    """Estimate perspective homography from >=2 already-decoded QR tiles."""
    src_pts: list[list[float]] = []
    dst_pts: list[list[float]] = []
    phys_count = len(geometry.tiles)
    seen_phys: set[int] = set()
    for tile_idx, det in frame_tiles.items():
        if det.corners is None:
            continue
        # Map 3-channel logical tile indices (0..23) onto physical grid positions (0..7)
        channels = max(1, det.packet.total_tiles // max(1, phys_count))
        phys_idx = tile_idx // channels
        if phys_idx >= phys_count or phys_idx in seen_phys:
            continue
        seen_phys.add(phys_idx)
        x0, y0, x1, y1 = geometry.tiles[phys_idx].inner_box
        canonical = [
            [float(x0), float(y0)],
            [float(x1), float(y0)],
            [float(x1), float(y1)],
            [float(x0), float(y1)],
        ]
        for s_pt, d_pt in zip(det.corners, canonical):
            src_pts.append([float(s_pt[0]), float(s_pt[1])])
            dst_pts.append(d_pt)

    if len(src_pts) < 8:
        return None

    src_arr = np.array(src_pts, dtype=np.float32)
    dst_arr = np.array(dst_pts, dtype=np.float32)
    h_mat, _mask = cv2.findHomography(src_arr, dst_arr, cv2.RANSAC, 12.0)
    return h_mat


def _order_quad_points(pts: np.ndarray) -> np.ndarray:
    """Order 4 points consistently as (TL, TR, BR, BL)."""
    pts = np.asarray(pts, dtype=np.float32)
    s = pts.sum(axis=1)
    diff = np.diff(pts, axis=1).ravel()
    tl = pts[np.argmin(s)]
    br = pts[np.argmax(s)]
    tr = pts[np.argmin(diff)]
    bl = pts[np.argmax(diff)]
    return np.array([tl, tr, br, bl], dtype=np.float32)


def _detect_fiducial_homography(
    gray: np.ndarray,
    geometry: CanvasGeometry,
) -> np.ndarray | None:
    """Locate the 4 corner concentric-square fiducial markers and return homography."""
    h, w = gray.shape[:2]
    # Work on a reasonable working scale for speed and noise suppression
    scale = 1.0
    work = gray
    if max(h, w) > 2000:
        scale = 2000.0 / max(h, w)
        work = cv2.resize(
            gray, (int(round(w * scale)), int(round(h * scale))), interpolation=cv2.INTER_AREA
        )

    blurred = cv2.GaussianBlur(work, (5, 5), 0)
    thresh = cv2.adaptiveThreshold(
        blurred,
        255,
        cv2.ADAPTIVE_THRESH_GAUSSIAN_C,
        cv2.THRESH_BINARY_INV,
        31,
        8,
    )

    contours, hierarchy = cv2.findContours(thresh, cv2.RETR_TREE, cv2.CHAIN_APPROX_SIMPLE)
    if hierarchy is None or len(contours) < 4:
        return None
    hier = hierarchy[0]

    candidates: list[tuple[float, float]] = []
    min_area = max(64.0, (work.shape[0] * work.shape[1]) * 0.00004)
    max_area = (work.shape[0] * work.shape[1]) * 0.05

    for idx, cnt in enumerate(contours):
        child = hier[idx][2]
        if child < 0:
            continue
        grandchild = hier[child][2]
        if grandchild < 0:
            continue

        area_outer = cv2.contourArea(cnt)
        if not (min_area <= area_outer <= max_area):
            continue
        area_mid = cv2.contourArea(contours[child])
        area_inner = cv2.contourArea(contours[grandchild])
        if area_mid <= 0 or area_inner <= 0:
            continue

        # Concentric ratio check (matches both 6:4:2 fiducials and 7:5:3 QR finders)
        r1 = area_mid / area_outer
        r2 = area_inner / area_outer
        if not (0.25 <= r1 <= 0.72 and 0.04 <= r2 <= 0.35):
            continue

        m_outer = cv2.moments(cnt)
        m_inner = cv2.moments(contours[grandchild])
        if m_outer["m00"] == 0 or m_inner["m00"] == 0:
            continue
        cx_o, cy_o = m_outer["m10"] / m_outer["m00"], m_outer["m01"] / m_outer["m00"]
        cx_i, cy_i = m_inner["m10"] / m_inner["m00"], m_inner["m01"] / m_inner["m00"]

        _, _, bw, bh = cv2.boundingRect(cnt)
        aspect = bw / max(1.0, float(bh))
        if not (0.55 <= aspect <= 1.85):
            continue

        dist = float(np.hypot(cx_o - cx_i, cy_o - cy_i))
        if dist > 0.20 * max(bw, bh):
            continue

        candidates.append((cx_o / scale, cy_o / scale))

    if len(candidates) < 4:
        return None

    pts = np.array(candidates, dtype=np.float32)
    # Deduplicate very close centroids
    unique_pts: list[np.ndarray] = []
    for p in pts:
        if all(np.hypot(p[0] - q[0], p[1] - q[1]) > 15.0 for q in unique_pts):
            unique_pts.append(p)
    if len(unique_pts) < 4:
        return None

    pts_arr = np.array(unique_pts, dtype=np.float32)
    hull = cv2.convexHull(pts_arr).reshape(-1, 2)
    if len(hull) < 4:
        return None

    # Approximate the convex hull to 4 corners (the 4 outer frame fiducials)
    peri = cv2.arcLength(hull.reshape(-1, 1, 2), True)
    quad = None
    for eps_factor in (0.02, 0.04, 0.06, 0.08, 0.12):
        approx = cv2.approxPolyDP(hull.reshape(-1, 1, 2), eps_factor * peri, True)
        if len(approx) == 4:
            quad = approx.reshape(4, 2)
            break

    if quad is None:
        # Fallback: pick the 4 extreme points on the convex hull
        quad = _order_quad_points(hull)
    else:
        quad = _order_quad_points(quad)

    # Sanity check that the quad covers a meaningful area
    if cv2.contourArea(quad) < (w * h) * 0.04:
        return None

    dst = np.array(geometry.fiducial_centers, dtype=np.float32)
    return cv2.getPerspectiveTransform(quad, dst)


def _decode_tile_crop(crop: np.ndarray) -> list[DetectedTile]:
    """Run an aggressive multi-filter cascade on a single cropped QR tile ROI."""
    if crop.size == 0 or min(crop.shape[:2]) < 40:
        return []

    # 1. Raw grayscale crop with denoise enabled
    found = _scan_array(crop, binarizer=zxingcpp.Binarizer.LocalAverage, try_denoise=True)
    if found:
        return found

    # 2. De-moiré Gaussian blur + CLAHE contrast normalization
    clahe = cv2.createCLAHE(clipLimit=2.5, tileGridSize=(6, 6))
    enhanced = clahe.apply(cv2.GaussianBlur(crop, (0, 0), 1.1))
    found = _scan_array(enhanced, binarizer=zxingcpp.Binarizer.LocalAverage, try_denoise=True)
    if found:
        return found

    # 3. Global histogram binarizer (resilient against directional glare gradients)
    found = _scan_array(enhanced, binarizer=zxingcpp.Binarizer.GlobalHistogram, try_denoise=True)
    if found:
        return found

    # 4. Adaptive Gaussian thresholding at two window sizes
    for block_size, c_val in ((31, 8), (51, 10)):
        th = cv2.adaptiveThreshold(
            enhanced,
            255,
            cv2.ADAPTIVE_THRESH_GAUSSIAN_C,
            cv2.THRESH_BINARY,
            block_size,
            c_val,
        )
        found = _scan_array(th, binarizer=zxingcpp.Binarizer.FixedThreshold)
        if found:
            return found

    # 5. Unsharp mask sharpening (helps slightly defocused camera shots)
    blur_sharp = cv2.GaussianBlur(crop, (0, 0), 2.0)
    sharpened = cv2.addWeighted(crop, 1.8, blur_sharp, -0.8, 0)
    found = _scan_array(sharpened, binarizer=zxingcpp.Binarizer.LocalAverage, try_denoise=True)
    if found:
        return found

    # 6. Area-downscaled anti-aliasing (suppresses stubborn LCD subpixel moiré)
    h, w = crop.shape[:2]
    if min(h, w) >= 180:
        small = cv2.resize(
            crop, (int(w * 0.65), int(h * 0.65)), interpolation=cv2.INTER_AREA
        )
        found = _scan_array(small, binarizer=zxingcpp.Binarizer.LocalAverage, try_denoise=True)
        if found:
            return found

    return []


def _scan_warped_tiles(
    warped: np.ndarray,
    geometry: CanvasGeometry,
    store: dict[tuple[int, int], dict[int, DetectedTile]],
    target_key: tuple[int, int] | None = None,
) -> int:
    """Crop and aggressively decode missing tiles from a dewarped 1920x1080 image."""
    h, w = warped.shape[:2]
    pad = 40
    added = 0

    existing_indices: set[int] = set()
    if target_key is not None and target_key in store:
        existing_indices = set(store[target_key].keys())

    # First try a quick full-frame scan on the clean dewarped image
    direct = _scan_array(warped, binarizer=zxingcpp.Binarizer.LocalAverage, try_denoise=True)
    added += _merge_detected(store, direct, keep_corners=False)
    if _all_frames_recoverable(store):
        return added

    if target_key is not None and target_key in store:
        existing_indices = set(store[target_key].keys())

    for tile_geom in geometry.tiles:
        if tile_geom.tile_index in existing_indices:
            continue
        x0, y0, x1, y1 = tile_geom.outer_box
        cx0 = max(0, x0 - pad)
        cy0 = max(0, y0 - pad)
        cx1 = min(w, x1 + pad)
        cy1 = min(h, y1 + pad)
        crop = warped[cy0:cy1, cx0:cx1]
        found = _decode_tile_crop(crop)
        added += _merge_detected(store, found, keep_corners=False)
        if _all_frames_recoverable(store):
            break

    return added


def scan_gray_array(
    gray: np.ndarray,
    source_label: str | os.PathLike[str] = "<frame>",
    *,
    max_passes: int = 3,
) -> ImageScanReport:
    """Scan an in-memory uint8 grayscale image array and extract all valid light-beam tiles.

    Every extracted tile is strictly Base45-validated and IEEE CRC-32 verified;
    reconstructed frames undergo Reed-Solomon erasure recovery.
    """
    path = Path(source_label)
    if gray.ndim == 3:
        gray = cv2.cvtColor(gray, cv2.COLOR_BGR2GRAY)
    if gray.dtype != np.uint8:
        gray = np.clip(gray, 0, 255).astype(np.uint8)
    h, w = gray.shape[:2]

    store: dict[tuple[int, int], dict[int, DetectedTile]] = defaultdict(dict)
    passes_used: list[str] = []

    # Pass 1: Fast direct multi-QR scan
    passes_used.append("direct")
    _merge_detected(store, _scan_array(gray, binarizer=zxingcpp.Binarizer.LocalAverage))

    # Pass 2: De-moiré + contrast normalization + anti-alias downscale (if needed)
    if max_passes >= 2 and not _all_frames_recoverable(store):
        passes_used.append("demoire_clahe")
        clahe = cv2.createCLAHE(clipLimit=2.5, tileGridSize=(8, 8))
        smooth = cv2.GaussianBlur(gray, (0, 0), 1.1)
        enhanced = clahe.apply(smooth)
        _merge_detected(
            store,
            _scan_array(
                enhanced,
                binarizer=zxingcpp.Binarizer.LocalAverage,
                try_denoise=True,
            ),
        )

    if max_passes >= 2 and not _all_frames_recoverable(store):
        passes_used.append("global_histogram")
        smooth2 = cv2.GaussianBlur(gray, (0, 0), 1.5)
        _merge_detected(
            store,
            _scan_array(
                smooth2,
                binarizer=zxingcpp.Binarizer.GlobalHistogram,
                try_denoise=True,
            ),
        )

    if max_passes >= 2 and not _all_frames_recoverable(store) and max(w, h) > 2200:
        passes_used.append("downscale_antialias")
        factor = 1920.0 / max(w, h)
        nw, nh = int(round(w * factor)), int(round(h * factor))
        resized = cv2.resize(gray, (nw, nh), interpolation=cv2.INTER_AREA)
        _merge_detected(
            store,
            _scan_array(
                resized,
                binarizer=zxingcpp.Binarizer.LocalAverage,
                try_denoise=True,
            ),
            scale_x=w / float(nw),
            scale_y=h / float(nh),
        )

    # Pass 3A: Perspective dewarping anchored on >=2 already-decoded QR tiles
    # (Also runs when max_passes == 2 if >=2 valid tiles were already spotted, since
    # that confirms this is a real frame rather than a mid-transition blur.)
    if max_passes >= 2 and not _all_frames_recoverable(store) and store:
        for key, frame_map in list(store.items()):
            sample = next(iter(frame_map.values())).packet
            if len(frame_map) >= sample.data_tiles:
                continue
            geom = _geometry_for_tile_count(sample.total_tiles)
            h_mat = _compute_homography_from_tiles(frame_map, geom)
            if h_mat is not None:
                passes_used.append("qr_homography_dewarp")
                warped = cv2.warpPerspective(
                    gray, h_mat, (geom.width, geom.height), flags=cv2.INTER_CUBIC
                )
                _scan_warped_tiles(warped, geom, store, target_key=key)

    # Pass 3B: Perspective dewarping anchored on the 4 corner fiducial markers
    if max_passes >= 3 and not _all_frames_recoverable(store):
        geom = compute_canvas_geometry(
            PROFILES[DEFAULT_PROFILE], MAX_IMAGE_WIDTH, MAX_IMAGE_HEIGHT
        )
        h_mat = _detect_fiducial_homography(gray, geom)
        if h_mat is not None:
            passes_used.append("fiducial_dewarp")
            warped = cv2.warpPerspective(
                gray, h_mat, (geom.width, geom.height), flags=cv2.INTER_CUBIC
            )
            _scan_warped_tiles(warped, geom, store)

    # Try reconstructing any recoverable frame or inter-frame repair block immediately
    tiles_plain: dict[tuple[int, int], dict[int, TilePacket]] = {}
    frames_reconstructed: dict[tuple[int, int], FrameBlock] = {}
    repairs_reconstructed: dict[tuple[int, int], RepairBlock] = {}
    for key, frame_map in store.items():
        pkt_map = {idx: det.packet for idx, det in frame_map.items()}
        tiles_plain[key] = pkt_map
        sample = next(iter(pkt_map.values()))
        if len(pkt_map) >= sample.data_tiles:
            try:
                reconstructed_obj = reconstruct_payload_from_tiles(pkt_map)
                if isinstance(reconstructed_obj, RepairBlock):
                    repairs_reconstructed[key] = reconstructed_obj
                else:
                    frames_reconstructed[key] = reconstructed_obj
            except (ErasureDecodeError, ProtocolError):
                pass

    return ImageScanReport(
        image_path=path,
        image_size=(w, h),
        tiles_found=tiles_plain,
        passes_used=passes_used,
        frames_reconstructed=frames_reconstructed,
        repairs_reconstructed=repairs_reconstructed,
    )


def _finalize_scan_report(
    path: Path,
    w: int,
    h: int,
    store: dict[tuple[int, int], dict[int, DetectedTile]],
    passes_used: list[str],
) -> ImageScanReport:
    """Reconstruct any complete frames or repair blocks from collected tile packets."""
    tiles_plain: dict[tuple[int, int], dict[int, TilePacket]] = {}
    frames_reconstructed: dict[tuple[int, int], FrameBlock] = {}
    repairs_reconstructed: dict[tuple[int, int], RepairBlock] = {}
    for key, frame_map in store.items():
        pkt_map = {idx: det.packet for idx, det in frame_map.items()}
        tiles_plain[key] = pkt_map
        sample = next(iter(pkt_map.values()))
        if len(pkt_map) >= sample.data_tiles:
            try:
                reconstructed_obj = reconstruct_payload_from_tiles(pkt_map)
                if isinstance(reconstructed_obj, RepairBlock):
                    repairs_reconstructed[key] = reconstructed_obj
                else:
                    frames_reconstructed[key] = reconstructed_obj
            except (ErasureDecodeError, ProtocolError):
                pass

    return ImageScanReport(
        image_path=path,
        image_size=(w, h),
        tiles_found=tiles_plain,
        passes_used=passes_used,
        frames_reconstructed=frames_reconstructed,
        repairs_reconstructed=repairs_reconstructed,
    )


def scan_color_array(
    bgr: np.ndarray,
    source_label: str | os.PathLike[str] = "<frame>",
    *,
    max_passes: int = 3,
) -> ImageScanReport:
    """Scan an in-memory BGR image array, auto-detecting 3-channel RGB color QR frames.

    Monochrome frames delegate directly to ``scan_gray_array`` with zero overhead.
    Color frames run fast RGB separation, blind 3x3 crosstalk unmixing, and
    fiducial/QR-homography 5-patch swatch calibration unmixing.
    """
    if bgr.ndim == 2 or not has_color_qr_chroma(bgr):
        return scan_gray_array(bgr, source_label=source_label, max_passes=max_passes)

    path = Path(source_label)
    if bgr.dtype != np.uint8:
        bgr = np.clip(bgr, 0, 255).astype(np.uint8)
    h, w = bgr.shape[:2]

    store: dict[tuple[int, int], dict[int, DetectedTile]] = defaultdict(dict)
    passes_used: list[str] = []

    def _scan_rgb_triplet(
        channels: tuple[np.ndarray, np.ndarray, np.ndarray],
        *,
        binarizer: zxingcpp.Binarizer = zxingcpp.Binarizer.LocalAverage,
        try_denoise: bool = False,
        scale_x: float = 1.0,
        scale_y: float = 1.0,
        keep_corners: bool = True,
    ) -> None:
        for ch in channels:
            _merge_detected(
                store,
                _scan_array(ch, binarizer=binarizer, try_denoise=try_denoise),
                scale_x=scale_x,
                scale_y=scale_y,
                keep_corners=keep_corners,
            )

    # Pass 1: Fast direct RGB channel split (handles clean PNGs, videos & mild tint)
    passes_used.append("color_direct")
    raw_rgb = (
        _stretch_channel(np.ascontiguousarray(bgr[:, :, 2])),
        _stretch_channel(np.ascontiguousarray(bgr[:, :, 1])),
        _stretch_channel(np.ascontiguousarray(bgr[:, :, 0])),
    )
    _scan_rgb_triplet(raw_rgb)

    # Pass 2: Blind 3x3 color-crosstalk unmixing + CLAHE enhancement
    if max_passes >= 2 and not _all_frames_recoverable(store):
        unmixed = _estimate_blind_color_unmix(bgr)
        if unmixed is not None:
            passes_used.append("color_blind_unmix")
            _scan_rgb_triplet(unmixed, try_denoise=True)
            if not _all_frames_recoverable(store):
                passes_used.append("color_blind_clahe")
                clahe = cv2.createCLAHE(clipLimit=2.5, tileGridSize=(8, 8))
                enhanced = tuple(
                    clahe.apply(cv2.GaussianBlur(ch, (0, 0), 1.0)) for ch in unmixed
                )
                _scan_rgb_triplet(
                    enhanced,  # type: ignore[arg-type]
                    binarizer=zxingcpp.Binarizer.LocalAverage,
                    try_denoise=True,
                )

    # Pass 3: Perspective dewarp (QR or fiducial homography) + exact 5-patch swatch 3x3 unmixing
    if max_passes >= 2 and not _all_frames_recoverable(store):
        color_geom = compute_canvas_geometry(
            PROFILES["color"], MAX_IMAGE_WIDTH, MAX_IMAGE_HEIGHT
        )
        h_mat: np.ndarray | None = None
        for _key, frame_map in list(store.items()):
            h_mat = _compute_homography_from_tiles(frame_map, color_geom)
            if h_mat is not None:
                break
        if h_mat is None and max_passes >= 3:
            gray_lum = cv2.cvtColor(bgr[:, :, :3], cv2.COLOR_BGR2GRAY)
            h_mat = _detect_fiducial_homography(gray_lum, color_geom)

        if h_mat is not None:
            warped_bgr = cv2.warpPerspective(
                bgr[:, :, :3],
                h_mat,
                (color_geom.width, color_geom.height),
                flags=cv2.INTER_CUBIC,
            )
            swatch_channels = _estimate_swatch_color_unmix(warped_bgr, color_geom)
            if swatch_channels is None:
                swatch_channels = _estimate_blind_color_unmix(warped_bgr)
            if swatch_channels is None:
                swatch_channels = (
                    _stretch_channel(np.ascontiguousarray(warped_bgr[:, :, 2])),
                    _stretch_channel(np.ascontiguousarray(warped_bgr[:, :, 1])),
                    _stretch_channel(np.ascontiguousarray(warped_bgr[:, :, 0])),
                )
            passes_used.append("color_swatch_dewarp")
            _scan_rgb_triplet(swatch_channels, try_denoise=True, keep_corners=False)

            if not _all_frames_recoverable(store):
                # Per-tile ROI crop fallback on each unmixed channel
                passes_used.append("color_tile_crops")
                pad = 24
                for ch_idx, ch in enumerate(swatch_channels):
                    for tile_geom in color_geom.tiles:
                        x0, y0, x1, y1 = tile_geom.outer_box
                        crop = ch[
                            max(0, y0 - pad) : min(color_geom.height, y1 + pad),
                            max(0, x0 - pad) : min(color_geom.width, x1 + pad),
                        ]
                        _merge_detected(store, _decode_tile_crop(crop), keep_corners=False)
                        if _all_frames_recoverable(store):
                            break
                    if _all_frames_recoverable(store):
                        break

    return _finalize_scan_report(path, w, h, store, passes_used)


def scan_image(image_path: str | os.PathLike[str]) -> ImageScanReport:
    """Scan a single image or camera photo (monochrome or 3-channel RGB color) for light-beam tiles."""
    path = Path(image_path)
    bgr = _load_bgr_image(path)
    return scan_color_array(bgr, source_label=path, max_passes=3)


class DecoderSession:
    """Stateful decoder that merges tiles across photos and applies inter-frame RS repair."""

    def __init__(self) -> None:
        self.scanned_images: list[ImageScanReport] = []
        # transfer_id -> frame_index -> tile_index -> TilePacket
        self._tiles: dict[int, dict[int, dict[int, TilePacket]]] = defaultdict(
            lambda: defaultdict(dict)
        )
        self._total_frames: dict[int, int] = {}
        # Cached reconstructed LBF2 source frames keyed by (transfer_id, frame_index)
        self._reconstructed: dict[tuple[int, int], FrameBlock] = {}
        # Inter-frame systematic RS state
        self._source_by_batch: dict[int, dict[int, FrameBlock]] = defaultdict(dict)
        self._repairs_by_stripe: dict[tuple[int, int], dict[int, RepairBlock]] = defaultdict(dict)
        self._repair_keys: set[tuple[int, int]] = set()
        self._repair_tids: set[int] = set()
        self._recovered_via_repair: dict[int, set[int]] = defaultdict(set)
        self._batch_totals_seen: dict[int, int] = {}

    @property
    def reconstructed_frame_count(self) -> int:
        return len(self._reconstructed)

    @property
    def repair_frame_count(self) -> int:
        return sum(len(m) for m in self._repairs_by_stripe.values())

    def _register_source_frame(self, fb: FrameBlock, *, via_repair: bool = False) -> bool:
        m = fb.metadata
        key = (m.transfer_id, m.frame_index)
        if key in self._reconstructed:
            return False
        self._reconstructed[key] = fb
        self._total_frames[m.transfer_id] = m.total_frames
        # Ensure transfer_id appears in self._tiles even when recovered purely via repair
        _ = self._tiles[m.transfer_id]
        self._source_by_batch[m.batch_id][m.batch_frame_index] = fb
        self._batch_totals_seen[m.batch_id] = max(
            self._batch_totals_seen.get(m.batch_id, 0), m.batch_total_frames
        )
        if via_repair:
            self._recovered_via_repair[m.batch_id].add(m.batch_frame_index)
        return True

    def _register_repair_block(self, key: tuple[int, int], rb: RepairBlock) -> None:
        self._repair_keys.add(key)
        self._repair_tids.add(key[0])
        self._repairs_by_stripe[(rb.batch_id, rb.stripe_id)][rb.repair_index] = rb
        self._batch_totals_seen[rb.batch_id] = max(
            self._batch_totals_seen.get(rb.batch_id, 0), rb.batch_total_source
        )

    def _try_solve_stripes(self, batch_id: int) -> list[FrameBlock]:
        """Attempt inter-frame Reed-Solomon recovery for any solvable stripe in `batch_id`."""
        recovered_frames: list[FrameBlock] = []
        src_map = self._source_by_batch[batch_id]

        for (bid, _stripe_id), rep_map in list(self._repairs_by_stripe.items()):
            if bid != batch_id or not rep_map:
                continue
            sample = next(iter(rep_map.values()))
            start = sample.stripe_start
            k = sample.stripe_data_count
            p = sample.stripe_parity_count
            payload_len = len(sample.payload)

            present_src = {
                offset: src_map[start + offset]
                for offset in range(k)
                if (start + offset) in src_map
            }
            if len(present_src) >= k:
                continue
            if len(present_src) + len(rep_map) < k:
                continue

            present_shards: dict[int, bytes] = {}
            valid_lengths = True
            for offset, fb in present_src.items():
                if not fb.raw_block or len(fb.raw_block) > payload_len:
                    valid_lengths = False
                    break
                present_shards[offset] = fb.raw_block.ljust(payload_len, b"\x00")
            if not valid_lengths:
                continue
            for r_idx, rb in rep_map.items():
                if len(rb.payload) == payload_len:
                    present_shards[k + r_idx] = rb.payload

            if len(present_shards) < k:
                continue

            try:
                recovered_shards = decode_shards(
                    present_shards=present_shards,
                    data_count=k,
                    parity_count=p,
                    shard_len=payload_len,
                )
            except ErasureDecodeError:
                continue

            for offset in range(k):
                if offset in present_src:
                    continue
                try:
                    fb = unpack_frame_block(recovered_shards[offset])
                except ProtocolError:
                    continue
                if self._register_source_frame(fb, via_repair=True):
                    recovered_frames.append(fb)

        return recovered_frames

    def add_report(self, report: ImageScanReport) -> list[FrameBlock]:
        """Merge a pre-scanned ImageScanReport into the session.

        Returns the list of newly reconstructed LBF2 FrameBlocks (directly decoded
        or recovered via LBR1 inter-frame Reed-Solomon repair).
        """
        self.scanned_images.append(report)
        newly_reconstructed: list[FrameBlock] = []
        touched_keys: set[tuple[int, int]] = set()
        touched_batches: set[int] = set()

        for (tid, f_idx), pkt_map in report.tiles_found.items():
            touched_keys.add((tid, f_idx))
            for tile_idx, pkt in pkt_map.items():
                self._tiles[tid][f_idx][tile_idx] = pkt
                self._total_frames[tid] = pkt.total_frames

        for key in touched_keys:
            if key in self._reconstructed or key in self._repair_keys:
                continue
            if key in report.frames_reconstructed:
                fb = report.frames_reconstructed[key]
                if self._register_source_frame(fb, via_repair=False):
                    newly_reconstructed.append(fb)
                    touched_batches.add(fb.metadata.batch_id)
                continue
            if key in report.repairs_reconstructed:
                rb = report.repairs_reconstructed[key]
                self._register_repair_block(key, rb)
                touched_batches.add(rb.batch_id)
                continue
            tid, f_idx = key
            pkt_map = self._tiles[tid][f_idx]
            if not pkt_map:
                continue
            sample = next(iter(pkt_map.values()))
            if len(pkt_map) >= sample.data_tiles:
                try:
                    obj = reconstruct_payload_from_tiles(pkt_map)
                    if isinstance(obj, RepairBlock):
                        self._register_repair_block(key, obj)
                        touched_batches.add(obj.batch_id)
                    elif self._register_source_frame(obj, via_repair=False):
                        newly_reconstructed.append(obj)
                        touched_batches.add(obj.metadata.batch_id)
                except (ErasureDecodeError, ProtocolError):
                    pass

        for bid in touched_batches:
            newly_reconstructed.extend(self._try_solve_stripes(bid))

        return newly_reconstructed

    def add_image(self, image_path: str | os.PathLike[str]) -> ImageScanReport:
        """Scan one image/photo and merge its decoded tiles into the session."""
        report = scan_image(image_path)
        self.add_report(report)
        return report

    def get_transfers(
        self,
        output_dir: str | os.PathLike[str] | None = None,
        *,
        preserve_path: bool = True,
        overwrite: bool = False,
    ) -> DecodeResult:
        """Attempt to reconstruct all accumulated transfers and optionally write files."""
        statuses: list[TransferStatus] = []
        recovered_files: list[Path] = []
        out_root = Path(output_dir).resolve() if output_dir is not None else None

        batch_totals: dict[int, int] = dict(self._batch_totals_seen)
        batch_captured: dict[int, set[int]] = defaultdict(set)
        batch_tids: dict[int, set[int]] = defaultdict(set)
        tid_complete: dict[int, bool] = {}

        for tid, frame_tile_maps in sorted(self._tiles.items()):
            if tid in self._repair_tids:
                continue
            total_frames = self._total_frames[tid]
            reconstructed: dict[int, FrameBlock] = {}
            partial: dict[int, tuple[int, int]] = {}
            sample_meta: FrameMetadata | None = None
            batch_indices_for_tid: list[int] = []

            for f_idx in range(total_frames):
                key = (tid, f_idx)
                fb = self._reconstructed.get(key)
                if fb is None:
                    pkt_map = frame_tile_maps.get(f_idx, {})
                    if not pkt_map:
                        continue
                    sample = next(iter(pkt_map.values()))
                    if len(pkt_map) >= sample.data_tiles:
                        try:
                            obj = reconstruct_payload_from_tiles(pkt_map)
                            if isinstance(obj, RepairBlock):
                                self._register_repair_block(key, obj)
                                continue
                            self._register_source_frame(obj, via_repair=False)
                            fb = obj
                        except (ErasureDecodeError, ProtocolError):
                            partial[f_idx] = (len(pkt_map), sample.data_tiles)
                            continue
                    else:
                        partial[f_idx] = (len(pkt_map), sample.data_tiles)
                        continue

                reconstructed[f_idx] = fb
                m = fb.metadata
                if sample_meta is None:
                    sample_meta = m
                batch_indices_for_tid.append(m.batch_frame_index)
                batch_totals[m.batch_id] = max(
                    batch_totals.get(m.batch_id, 0), m.batch_total_frames
                )
                batch_captured[m.batch_id].add(m.batch_frame_index)
                batch_tids[m.batch_id].add(tid)

            # Skip if this tid turned out to be purely a repair transfer
            if tid in self._repair_tids:
                continue

            decoded_indices = sorted(reconstructed.keys())
            missing_indices = [i for i in range(total_frames) if i not in reconstructed]

            status = TransferStatus(
                transfer_id=tid,
                total_frames=total_frames,
                file_name=sample_meta.file_name if sample_meta else None,
                file_path=sample_meta.file_path if sample_meta else None,
                file_size=sample_meta.file_size if sample_meta else None,
                sha256_hex=sample_meta.file_sha256.hex() if sample_meta else None,
                decoded_frames=decoded_indices,
                missing_frames=missing_indices,
                partial_frames=partial,
                complete=False,
                batch_id=sample_meta.batch_id if sample_meta else None,
                batch_total_frames=sample_meta.batch_total_frames if sample_meta else None,
                batch_frame_indices=sorted(set(batch_indices_for_tid)),
            )

            if not missing_indices:
                try:
                    raw_bytes, meta = reassemble_file(reconstructed)
                    status.complete = True
                    status.file_name = meta.file_name
                    status.file_path = meta.file_path
                    status.file_size = meta.file_size
                    status.sha256_hex = meta.file_sha256.hex()

                    if out_root is not None:
                        rel_path = sanitize_output_relpath(meta.file_path, meta.file_name)
                        if not preserve_path:
                            target = out_root / rel_path.name
                        else:
                            target = (out_root / Path(*rel_path.parts)).resolve()
                            # Enforce strict containment inside output_dir
                            if out_root not in target.parents and target != out_root:
                                target = out_root / rel_path.name
                        target.parent.mkdir(parents=True, exist_ok=True)
                        if target.exists() and not overwrite:
                            raise FileExistsError(
                                f"Output file already exists (use --overwrite): {target}"
                            )
                        target.write_bytes(raw_bytes)
                        status.output_file = target
                        recovered_files.append(target)
                except (ProtocolError, OSError) as exc:
                    status.error = str(exc)

            tid_complete[tid] = status.complete
            statuses.append(status)

        batches: list[BatchSetStatus] = []
        for bid in sorted(batch_totals.keys()):
            total = batch_totals[bid]
            cap_set = batch_captured[bid]
            captured = sorted(i for i in cap_set if 0 <= i < total)
            missing = [i for i in range(total) if i not in cap_set]
            tids = sorted(batch_tids[bid])
            rep_received = sum(
                len(rm) for (rbid, _sid), rm in self._repairs_by_stripe.items() if rbid == bid
            )
            rep_recovered = len(self._recovered_via_repair.get(bid, set()))
            batch_complete = (
                len(missing) == 0
                and bool(tids)
                and all(tid_complete.get(t, False) for t in tids)
            )
            batches.append(
                BatchSetStatus(
                    batch_id=bid,
                    total_frames=total,
                    captured_frames=captured,
                    missing_frames=missing,
                    transfer_ids=tids,
                    complete=batch_complete,
                    repair_frames_received=rep_received,
                    recovered_via_repair=rep_recovered,
                )
            )

        return DecodeResult(
            scanned_images=list(self.scanned_images),
            transfers=statuses,
            recovered_files=recovered_files,
            batches=batches,
        )
