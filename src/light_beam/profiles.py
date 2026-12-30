"""Density profiles and 1080p image geometry for light-beam.

All generated frames are strictly <= 1920x1080 (Full HD 1080p). Each profile
balances screen pixel size per QR module (critical for smartphone camera
photography of LCD/OLED monitors) against per-frame data capacity.
"""

from __future__ import annotations

from dataclasses import dataclass

import qrcode

from .base45 import max_bytes_for_chars

MAX_IMAGE_WIDTH = 1920
MAX_IMAGE_HEIGHT = 1080

# Layout constants for the canonical 1920x1080 canvas.
OUTER_MARGIN = 16
FIDUCIAL_SIZE = 48
HEADER_HEIGHT = 56
FOOTER_HEIGHT = 40
GRID_PADDING_X = 20
CENTER_ANCHOR_GAP = 168


@dataclass(frozen=True)
class Profile:
    """Encoding profile defining QR grid geometry, ECC, and erasure parity."""

    name: str
    description: str
    cols: int
    rows: int
    qr_version: int
    error_correction: int
    ecc_label: str
    quiet_modules: int
    parity_tiles: int
    alphanum_capacity: int

    @property
    def total_tiles(self) -> int:
        return self.cols * self.rows

    @property
    def data_tiles(self) -> int:
        return self.total_tiles - self.parity_tiles

    @property
    def qr_modules(self) -> int:
        return 17 + 4 * self.qr_version

    @property
    def max_tile_bytes(self) -> int:
        return max_bytes_for_chars(self.alphanum_capacity)


PROFILES: dict[str, Profile] = {
    "robust": Profile(
        name="robust",
        description="Maximum phone-camera reliability (8 px/module, ECC Q 25%, tolerates 2 lost tiles/frame)",
        cols=4,
        rows=2,
        qr_version=7,
        error_correction=qrcode.constants.ERROR_CORRECT_Q,
        ecc_label="Q",
        quiet_modules=4,
        parity_tiles=2,
        alphanum_capacity=125,
    ),
    "balanced": Profile(
        name="balanced",
        description="Recommended balance of speed and camera reliability (6 px/module, ECC M 15%, tolerates 1 lost tile/frame)",
        cols=4,
        rows=2,
        qr_version=10,
        error_correction=qrcode.constants.ERROR_CORRECT_M,
        ecc_label="M",
        quiet_modules=4,
        parity_tiles=1,
        alphanum_capacity=311,
    ),
    "dense": Profile(
        name="dense",
        description="Higher throughput for sharp close-up photos (5 px/module, ECC M 15%, tolerates 1 lost tile/frame)",
        cols=4,
        rows=2,
        qr_version=14,
        error_correction=qrcode.constants.ERROR_CORRECT_M,
        ecc_label="M",
        quiet_modules=4,
        parity_tiles=1,
        alphanum_capacity=528,
    ),
}

DEFAULT_PROFILE = "balanced"


def get_profile(name: str) -> Profile:
    """Look up a density profile by name."""
    key = name.strip().lower()
    if key not in PROFILES:
        valid = ", ".join(PROFILES.keys())
        raise ValueError(f"Unknown profile {name!r}. Valid profiles: {valid}")
    return PROFILES[key]


@dataclass(frozen=True)
class TileGeometry:
    """Pixel coordinates of a single tile on the rendered canvas."""

    tile_index: int
    row: int
    col: int
    # Bounding box of the QR symbol INCLUDING quiet zone: (x0, y0, x1, y1)
    outer_box: tuple[int, int, int, int]
    # Bounding box of the dark QR symbol EXCLUDING quiet zone: (x0, y0, x1, y1)
    inner_box: tuple[int, int, int, int]
    box_size: int


@dataclass(frozen=True)
class CanvasGeometry:
    """Full layout geometry of a rendered 1080p (or smaller) light-beam canvas."""

    width: int
    height: int
    fiducial_centers: tuple[
        tuple[float, float],
        tuple[float, float],
        tuple[float, float],
        tuple[float, float],
    ]  # TL, TR, BR, BL
    fiducial_boxes: tuple[
        tuple[int, int, int, int],
        tuple[int, int, int, int],
        tuple[int, int, int, int],
        tuple[int, int, int, int],
    ]
    tiles: tuple[TileGeometry, ...]
    box_size: int
    # Optional centered focus-anchor portrait box (x0, y0, x1, y1) strictly outside all QR quiet zones
    focus_anchor_box: tuple[int, int, int, int] | None = None


def compute_canvas_geometry(
    profile: Profile,
    width: int = MAX_IMAGE_WIDTH,
    height: int = MAX_IMAGE_HEIGHT,
    *,
    focus_anchor: bool = True,
) -> CanvasGeometry:
    """Compute exact fiducial, QR tile, and center focus-anchor coordinates for a canvas size."""
    if not (640 <= width <= MAX_IMAGE_WIDTH):
        raise ValueError(f"width must be between 640 and {MAX_IMAGE_WIDTH}, got {width}")
    if not (360 <= height <= MAX_IMAGE_HEIGHT):
        raise ValueError(f"height must be between 360 and {MAX_IMAGE_HEIGHT}, got {height}")

    scale = min(width / MAX_IMAGE_WIDTH, height / MAX_IMAGE_HEIGHT)
    margin = max(8, int(round(OUTER_MARGIN * scale)))
    fid_size = max(24, int(round(FIDUCIAL_SIZE * scale)))
    # Ensure fid_size is divisible by 6 for crisp 1:1:2:1:1 concentric rings
    fid_size = max(24, (fid_size // 6) * 6)
    header_h = max(32, int(round(HEADER_HEIGHT * scale)))
    footer_h = max(24, int(round(FOOTER_HEIGHT * scale)))
    grid_pad_x = max(12, int(round(GRID_PADDING_X * scale)))
    use_center_anchor = focus_anchor and profile.cols >= 2 and (profile.cols % 2 == 0)
    center_gap = max(64, int(round(CENTER_ANCHOR_GAP * scale))) if use_center_anchor else 0

    tl_box = (margin, margin, margin + fid_size, margin + fid_size)
    tr_box = (width - margin - fid_size, margin, width - margin, margin + fid_size)
    br_box = (
        width - margin - fid_size,
        height - margin - fid_size,
        width - margin,
        height - margin,
    )
    bl_box = (margin, height - margin - fid_size, margin + fid_size, height - margin)
    fid_boxes = (tl_box, tr_box, br_box, bl_box)
    fid_centers = tuple(
        ((b[0] + b[2]) / 2.0, (b[1] + b[3]) / 2.0) for b in fid_boxes
    )

    grid_x0 = grid_pad_x
    grid_x1 = width - grid_pad_x
    grid_y0 = margin + header_h + max(4, int(round(8 * scale)))
    grid_y1 = height - margin - footer_h - max(4, int(round(8 * scale)))

    avail_w = (grid_x1 - grid_x0) - center_gap
    cell_w = avail_w // profile.cols
    cell_h = (grid_y1 - grid_y0) // profile.rows
    total_modules = profile.qr_modules + 2 * profile.quiet_modules
    box_size = min(cell_w, cell_h) // total_modules
    if box_size < 2:
        raise ValueError(
            f"Canvas {width}x{height} is too small for profile {profile.name!r} "
            f"(computed {box_size} px/module; need >= 2)"
        )

    outer_px = total_modules * box_size
    quiet_px = profile.quiet_modules * box_size
    half_cols = profile.cols // 2
    # Center the combined left+gap+right grid horizontally inside [grid_x0, grid_x1]
    total_grid_w = profile.cols * cell_w + center_gap
    start_x = grid_x0 + ((grid_x1 - grid_x0) - total_grid_w) // 2

    tiles: list[TileGeometry] = []
    idx = 0
    for row in range(profile.rows):
        for col in range(profile.cols):
            gap_shift = center_gap if (use_center_anchor and col >= half_cols) else 0
            cx0 = start_x + col * cell_w + gap_shift + (cell_w - outer_px) // 2
            cy0 = grid_y0 + row * cell_h + (cell_h - outer_px) // 2
            outer_box = (cx0, cy0, cx0 + outer_px, cy0 + outer_px)
            inner_box = (
                cx0 + quiet_px,
                cy0 + quiet_px,
                cx0 + outer_px - quiet_px,
                cy0 + outer_px - quiet_px,
            )
            tiles.append(
                TileGeometry(
                    tile_index=idx,
                    row=row,
                    col=col,
                    outer_box=outer_box,
                    inner_box=inner_box,
                    box_size=box_size,
                )
            )
            idx += 1

    focus_anchor_box: tuple[int, int, int, int] | None = None
    if use_center_anchor:
        left_inner_tile = tiles[half_cols - 1]
        right_inner_tile = tiles[half_cols]
        gap_x0 = left_inner_tile.outer_box[2]
        gap_x1 = right_inner_tile.outer_box[0]
        pad_px = max(4, int(round(6 * scale)))
        max_fw = (gap_x1 - gap_x0) - 2 * pad_px
        max_fh = (grid_y1 - grid_y0) - 2 * pad_px
        if max_fw >= 48 and max_fh >= 60:
            # 4:5 studio portrait aspect ratio centered vertically in the QR grid
            fw = min(max_fw, int(round(max_fh * 0.8)))
            fh = min(max_fh, int(round(fw * 1.25)))
            fx0 = (gap_x0 + gap_x1 - fw) // 2
            fy0 = (grid_y0 + grid_y1 - fh) // 2
            focus_anchor_box = (fx0, fy0, fx0 + fw, fy0 + fh)

    return CanvasGeometry(
        width=width,
        height=height,
        fiducial_centers=fid_centers,  # type: ignore[arg-type]
        fiducial_boxes=fid_boxes,
        tiles=tuple(tiles),
        box_size=box_size,
        focus_anchor_box=focus_anchor_box,
    )
