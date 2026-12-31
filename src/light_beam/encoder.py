"""1080p image encoder for light-beam.

Converts any file into one or more camera-scannable PNG images (strictly <= 1080p)
containing a grid of Base45 Alphanumeric QR tiles, Reed-Solomon erasure parity
tiles, corner registration fiducials, and human-readable frame metadata.
"""

from __future__ import annotations

from functools import lru_cache
import html
import re
import sys
from pathlib import Path

import numpy as np
import qrcode
import zxingcpp
from PIL import Image, ImageDraw, ImageFont
from qrcode.util import MODE_ALPHA_NUM, QRData

from .base45 import b45encode
from .profiles import MAX_IMAGE_HEIGHT, MAX_IMAGE_WIDTH, CanvasGeometry, Profile
from .protocol import (
    COMPRESSION_ZLIB,
    RepairBlock,
    TilePacket,
    pack_tile,
)

_FONT_CANDIDATES_BOLD = (
    "/usr/share/fonts/truetype/dejavu/DejaVuSansMono-Bold.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    "/System/Library/Fonts/Menlo.ttc",
    "C:/Windows/Fonts/consolab.ttf",
)

_FONT_CANDIDATES_REGULAR = (
    "/usr/share/fonts/truetype/dejavu/DejaVuSansMono.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    "/System/Library/Fonts/Menlo.ttc",
    "C:/Windows/Fonts/consola.ttf",
)


@lru_cache(maxsize=16)
def _load_font(size: int, bold: bool = False) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    candidates = _FONT_CANDIDATES_BOLD if bold else _FONT_CANDIDATES_REGULAR
    for path in candidates:
        if Path(path).exists():
            try:
                return ImageFont.truetype(path, size=size)
            except OSError:
                continue
    return ImageFont.load_default()


def _truncate_middle(text: str, max_chars: int) -> str:
    if len(text) <= max_chars:
        return text
    if max_chars <= 5:
        return text[:max_chars]
    half = (max_chars - 3) // 2
    return f"{text[:half]}...{text[-(max_chars - 3 - half):]}"


def _safe_filename_stem(name: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "_", name).strip("._-")
    return cleaned or "file"


def _draw_fiducial(draw: ImageDraw.ImageDraw, box: tuple[int, int, int, int]) -> None:
    """Draw a concentric 6-unit bullseye fiducial marker (black/white/black)."""
    x0, y0, x1, y1 = box
    size = x1 - x0
    unit = max(1, size // 6)
    # Outer black square (6x6 units)
    draw.rectangle((x0, y0, x1 - 1, y1 - 1), fill=0)
    # Inner white square (4x4 units)
    draw.rectangle(
        (x0 + unit, y0 + unit, x1 - unit - 1, y1 - unit - 1),
        fill=255,
    )
    # Center black square (2x2 units)
    draw.rectangle(
        (x0 + 2 * unit, y0 + 2 * unit, x1 - 2 * unit - 1, y1 - 2 * unit - 1),
        fill=0,
    )


_HAS_ZXING_WRITER = hasattr(zxingcpp, "create_barcode") and hasattr(
    zxingcpp, "write_barcode_to_image"
)


def _render_qr_tile_array(
    packet: TilePacket, profile: Profile, box_size: int
) -> np.ndarray | None:
    """Fast C++ QR tile rasterizer via zxing-cpp (releases GIL, ~28x faster than pure Python)."""
    if not _HAS_ZXING_WRITER:
        return None
    raw = pack_tile(packet)
    b45_str = b45encode(raw)
    try:
        bc = zxingcpp.create_barcode(
            b45_str,
            zxingcpp.BarcodeFormat.QRCode,
            ec_level=profile.ecc_label,
            version=profile.qr_version,
        )
        img_buf = zxingcpp.write_barcode_to_image(
            bc,
            scale=box_size,
            add_quiet_zones=False,
        )
        arr = np.asarray(img_buf)
        expected_px = (4 * profile.qr_version + 17) * box_size
        if arr.ndim == 2 and arr.shape == (expected_px, expected_px):
            return arr
    except Exception:
        pass
    return None


def _render_qr_tile(packet: TilePacket, profile: Profile, box_size: int) -> Image.Image:
    """Render a single TilePacket as a crisp grayscale QR code with quiet zone."""
    fast_arr = _render_qr_tile_array(packet, profile, box_size)
    if fast_arr is not None:
        qpx = profile.quiet_modules * box_size
        padded = np.pad(fast_arr, qpx, mode="constant", constant_values=255)
        return Image.fromarray(padded, mode="L")

    raw = pack_tile(packet)
    b45_str = b45encode(raw)
    qr = qrcode.QRCode(
        version=profile.qr_version,
        error_correction=profile.error_correction,
        box_size=box_size,
        border=profile.quiet_modules,
    )
    qr.add_data(QRData(b45_str.encode("ascii"), mode=MODE_ALPHA_NUM, check_data=False))
    qr.make(fit=False)
    return qr.make_image(fill_color="black", back_color="white").convert("L")


def _get_focus_face_path() -> Path | None:
    """Resolve bundled focus_face.png in both editable installs and PyInstaller --onefile runs."""
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        candidate = Path(meipass) / "light_beam" / "static" / "focus_face.png"
        if candidate.is_file():
            return candidate
    local = Path(__file__).resolve().parent / "static" / "focus_face.png"
    return local if local.is_file() else None


@lru_cache(maxsize=8)
def _load_focus_face_palette(target_w: int, target_h: int) -> tuple[list[int], np.ndarray] | None:
    """Load, resize, and quantize the center human-face autofocus anchor into a 256-color palette.

    Indices 0..15 store exact 16-level grayscale (0 = pure black for QR modules,
    15 = pure white for quiet zones/background). Indices 16..255 store 240 natural
    skin/facial RGB tones so smartphone hardware Face-Detect Autofocus (FDAF) locks
    instantly onto the non-flickering center portrait while PNG save stays ~4ms/frame.
    """
    face_path = _get_focus_face_path()
    if face_path is None:
        return None
    try:
        face_rgb = Image.open(face_path).convert("RGB")
    except OSError:
        return None

    resized = face_rgb.resize((target_w, target_h), Image.Resampling.LANCZOS)
    quantized = resized.quantize(
        colors=240,
        method=Image.Quantize.MEDIANCUT,
        dither=Image.Dither.FLOYDSTEINBERG,
    )
    q_pal = quantized.getpalette() or []
    if len(q_pal) < 240 * 3:
        q_pal = q_pal + [255] * (240 * 3 - len(q_pal))

    palette: list[int] = []
    for i in range(16):
        g = int(round(i * 255 / 15))
        palette.extend((g, g, g))
    palette.extend(q_pal[: 240 * 3])

    # Shift face indices by +16; snap pure-white background pixels directly to index 15
    rgb_arr = np.asarray(resized, dtype=np.uint8)
    white_bg = (rgb_arr[:, :, 0] >= 248) & (rgb_arr[:, :, 1] >= 248) & (rgb_arr[:, :, 2] >= 248)
    idx_arr = np.asarray(quantized, dtype=np.uint8).copy()
    idx_arr = np.clip(idx_arr.astype(np.uint16) + 16, 16, 255).astype(np.uint8)
    idx_arr[white_bg] = 15
    return palette, idx_arr


def _apply_focus_anchor(canvas_l: Image.Image, geometry: CanvasGeometry) -> Image.Image:
    """Composite the stationary color face focus anchor into a fast 256-color P-mode canvas."""
    box = geometry.focus_anchor_box
    if box is None:
        return canvas_l
    fx0, fy0, fx1, fy1 = box
    fw, fh = fx1 - fx0, fy1 - fy0
    if fw <= 0 or fh <= 0:
        return canvas_l
    loaded = _load_focus_face_palette(fw, fh)
    if loaded is None:
        return canvas_l
    palette, face_idx = loaded
    arr = (np.asarray(canvas_l, dtype=np.uint8) >> 4).copy()
    arr[fy0:fy1, fx0:fx1] = face_idx
    out = Image.fromarray(arr, mode="P")
    out.putpalette(palette)
    return out


# 8 pure RGB3 QR palette entries indexed by 3-bit mask: (r_bit << 2) | (g_bit << 1) | b_bit
_RGB3_PALETTE_8 = (
    0, 0, 0,        # 0: Black   (R=0, G=0, B=0)
    0, 0, 255,      # 1: Blue    (R=0, G=0, B=1)
    0, 255, 0,      # 2: Green   (R=0, G=1, B=0)
    0, 255, 255,    # 3: Cyan    (R=0, G=1, B=1)
    255, 0, 0,      # 4: Red     (R=1, G=0, B=0)
    255, 0, 255,    # 5: Magenta (R=1, G=0, B=1)
    255, 255, 0,    # 6: Yellow  (R=1, G=1, B=0)
    255, 255, 255,  # 7: White   (R=1, G=1, B=1)
)
# Swatch order per calibration bar: White, Black, Red, Green, Blue
_COLOR_SWATCH_INDICES = (7, 0, 4, 2, 1)


@lru_cache(maxsize=8)
def _load_color_qr_face_palette(target_w: int, target_h: int) -> tuple[list[int], np.ndarray | None]:
    """Build a 256-color palette for 3-channel RGB QR frames + optional center face portrait.

    Layout:
      0..7    : 8 pure RGB3 multiplexed QR colors (0=black, 7=white)
      8..21   : 14 grayscale steps for crisp header/footer text & borders
      22..255 : 234 quantized natural RGB tones for the stationary center human face
    """
    palette: list[int] = list(_RGB3_PALETTE_8)
    for i in range(14):
        g = int(round((i + 1) * 255 / 15))
        palette.extend((g, g, g))

    face_path = _get_focus_face_path()
    if face_path is None or target_w <= 0 or target_h <= 0:
        palette.extend([255] * (234 * 3))
        return palette, None

    try:
        face_rgb = Image.open(face_path).convert("RGB")
    except OSError:
        palette.extend([255] * (234 * 3))
        return palette, None

    resized = face_rgb.resize((target_w, target_h), Image.Resampling.LANCZOS)
    quantized = resized.quantize(
        colors=234,
        method=Image.Quantize.MEDIANCUT,
        dither=Image.Dither.FLOYDSTEINBERG,
    )
    q_pal = quantized.getpalette() or []
    if len(q_pal) < 234 * 3:
        q_pal = q_pal + [255] * (234 * 3 - len(q_pal))
    palette.extend(q_pal[: 234 * 3])

    rgb_arr = np.asarray(resized, dtype=np.uint8)
    white_bg = (rgb_arr[:, :, 0] >= 248) & (rgb_arr[:, :, 1] >= 248) & (rgb_arr[:, :, 2] >= 248)
    idx_arr = np.asarray(quantized, dtype=np.uint8).copy()
    idx_arr = np.clip(idx_arr.astype(np.uint16) + 22, 22, 255).astype(np.uint8)
    idx_arr[white_bg] = 7  # Pure white in RGB3 palette
    return palette, idx_arr


def _render_qr_tile_binary_matrix(
    packet: TilePacket, profile: Profile, box_size: int
) -> np.ndarray:
    """Return a uint8 2D matrix (0=dark, 255=light) of the QR symbol WITHOUT quiet zone."""
    fast_arr = _render_qr_tile_array(packet, profile, box_size)
    if fast_arr is not None:
        return fast_arr
    qr_img = _render_qr_tile(packet, profile, box_size)
    qpx = profile.quiet_modules * box_size
    arr = np.asarray(qr_img, dtype=np.uint8)
    return arr[qpx:-qpx, qpx:-qpx] if qpx > 0 else arr


def _compose_color_frame(
    canvas_l: Image.Image,
    tile_packets: list[TilePacket],
    profile: Profile,
    geometry: CanvasGeometry,
) -> Image.Image:
    """Composite 3-channel RGB multiplexed QR tiles, calibration swatches, and face anchor."""
    box = geometry.focus_anchor_box
    fw, fh = (box[2] - box[0], box[3] - box[1]) if box is not None else (0, 0)
    palette, face_idx = _load_color_qr_face_palette(fw, fh)

    # Map grayscale header/footer/fiducials (0..255) onto RGB3 palette:
    # 0 -> index 0 (black), 255 -> index 7 (white), intermediate grays -> indices 8..21
    g_arr = np.asarray(canvas_l, dtype=np.uint8)
    q = g_arr >> 4  # 0..15
    lut = np.array([0, 8, 9, 10, 11, 12, 13, 14, 15, 16, 17, 18, 19, 20, 21, 7], dtype=np.uint8)
    arr = lut[q].copy()

    # Combine 3 independent QR tiles (R, G, B) at each physical grid position
    qpx_base = profile.quiet_modules
    for pos, tile_geom in enumerate(geometry.tiles):
        r_pkt = tile_packets[pos * 3]
        g_pkt = tile_packets[pos * 3 + 1]
        b_pkt = tile_packets[pos * 3 + 2]
        r_mat = _render_qr_tile_binary_matrix(r_pkt, profile, tile_geom.box_size)
        g_mat = _render_qr_tile_binary_matrix(g_pkt, profile, tile_geom.box_size)
        b_mat = _render_qr_tile_binary_matrix(b_pkt, profile, tile_geom.box_size)
        code = (
            ((r_mat > 127).astype(np.uint8) << 2)
            | ((g_mat > 127).astype(np.uint8) << 1)
            | (b_mat > 127).astype(np.uint8)
        )
        qpx = qpx_base * tile_geom.box_size
        x0 = tile_geom.outer_box[0] + qpx
        y0 = tile_geom.outer_box[1] + qpx
        arr[y0 : y0 + code.shape[0], x0 : x0 + code.shape[1]] = code

    # Paint stationary calibration color swatches (White, Black, Red, Green, Blue)
    for idx, (sx0, sy0, sx1, sy1) in enumerate(geometry.color_swatch_boxes):
        color_idx = _COLOR_SWATCH_INDICES[idx % 5]
        # Subtle 1px dark border around White swatch so it stays clearly localized
        if color_idx == 7 and (sx1 - sx0) >= 6 and (sy1 - sy0) >= 6:
            arr[sy0:sy1, sx0:sx1] = 18  # Light gray outline
            arr[sy0 + 1 : sy1 - 1, sx0 + 1 : sx1 - 1] = 7
        else:
            arr[sy0:sy1, sx0:sx1] = color_idx

    # Composite stationary human face focus anchor
    if box is not None and face_idx is not None:
        fx0, fy0, fx1, fy1 = box
        arr[fy0:fy1, fx0:fx1] = face_idx

    out = Image.fromarray(arr, mode="P")
    out.putpalette(palette)
    return out


def _paste_qr_tiles(
    canvas: Image.Image,
    tile_packets: list[TilePacket],
    profile: Profile,
    geometry: CanvasGeometry,
) -> None:
    """Paste all QR tiles directly onto the white grayscale canvas."""
    for pkt, tile_geom in zip(tile_packets, geometry.tiles):
        expected_w = tile_geom.outer_box[2] - tile_geom.outer_box[0]
        expected_h = tile_geom.outer_box[3] - tile_geom.outer_box[1]
        fast_arr = _render_qr_tile_array(pkt, profile, tile_geom.box_size)
        if fast_arr is not None:
            qpx = profile.quiet_modules * tile_geom.box_size
            canvas.paste(
                Image.fromarray(fast_arr, mode="L"),
                (tile_geom.outer_box[0] + qpx, tile_geom.outer_box[1] + qpx),
            )
            continue

        qr_img = _render_qr_tile(pkt, profile, tile_geom.box_size)
        if qr_img.size != (expected_w, expected_h):
            raise RuntimeError(
                f"Rendered QR size {qr_img.size} != expected {(expected_w, expected_h)}"
            )
        canvas.paste(qr_img, (tile_geom.outer_box[0], tile_geom.outer_box[1]))


def render_frame_image(
    tile_packets: list[TilePacket],
    profile: Profile,
    geometry: CanvasGeometry,
    *,
    file_name: str,
    file_path: str,
    file_size: int,
    file_sha256: bytes,
    compression: int,
    batch_id: int | None = None,
    batch_frame_index: int | None = None,
    batch_total_frames: int | None = None,
) -> Image.Image:
    """Render one complete <=1080p grayscale frame image containing all QR tiles and metadata."""
    canvas = Image.new("L", (geometry.width, geometry.height), 255)
    draw = ImageDraw.Draw(canvas)

    # 1. Corner fiducial markers for camera perspective registration
    for box in geometry.fiducial_boxes:
        _draw_fiducial(draw, box)

    # 2. Human-readable header & footer
    scale = min(geometry.width / MAX_IMAGE_WIDTH, geometry.height / MAX_IMAGE_HEIGHT)
    font_title = _load_font(max(13, int(round(22 * scale))), bold=True)
    font_meta = _load_font(max(11, int(round(17 * scale))), bold=False)

    sample = tile_packets[0]
    frame_num = sample.frame_index + 1
    total_frames = sample.total_frames
    set_num = (batch_frame_index + 1) if batch_frame_index is not None else frame_num
    set_total = batch_total_frames if batch_total_frames is not None else total_frames
    pad = max(3, len(str(set_total)))

    tl_box, tr_box, _br_box, bl_box = geometry.fiducial_boxes
    text_left = tl_box[2] + max(14, int(round(20 * scale)))
    text_right = tr_box[0] - max(14, int(round(20 * scale)))

    # Header text
    header_y = tl_box[1] + max(6, int(round(11 * scale)))
    if set_total > total_frames:
        header_left = f"LIGHT-BEAM  |  {_truncate_middle(file_path, 42)}"
        header_right = (
            f"SET {set_num:0{pad}d}/{set_total:0{pad}d}"
            f"  |  FILE {frame_num}/{total_frames}"
            f"  |  ID {sample.transfer_id:08X}"
            f"  |  SHA {file_sha256.hex()[:8]}"
        )
    else:
        header_left = f"LIGHT-BEAM  |  {_truncate_middle(file_path, 52)}"
        header_right = (
            f"FRAME {frame_num:0{pad}d} / {total_frames:0{pad}d}"
            f"  |  ID {sample.transfer_id:08X}"
            f"  |  SHA256 {file_sha256.hex()[:8]}"
        )
    draw.text((text_left, header_y), header_left, fill=24, font=font_title)
    right_bbox = draw.textbbox((0, 0), header_right, font=font_title)
    right_w = right_bbox[2] - right_bbox[0]
    draw.text(
        (max(text_left, text_right - right_w), header_y),
        header_right,
        fill=24,
        font=font_title,
    )

    # Subtle header/footer separator lines (kept well inside fiducial span)
    sep_top_y = tl_box[3] + max(4, int(round(6 * scale)))
    sep_bot_y = bl_box[1] - max(4, int(round(6 * scale)))
    draw.line([(text_left, sep_top_y), (text_right, sep_top_y)], fill=214, width=1)
    draw.line([(text_left, sep_bot_y), (text_right, sep_bot_y)], fill=214, width=1)

    # Footer text
    footer_y = bl_box[1] + max(8, int(round(13 * scale)))
    comp_name = "zlib" if compression == COMPRESSION_ZLIB else "raw"
    set_id_part = f"  |  SET {batch_id:08X}" if (batch_id is not None and set_total > total_frames) else ""
    footer_left = (
        f"FILE: {_truncate_middle(file_name, 32)}  |  "
        f"SIZE: {file_size:,} B  |  ENC: {comp_name}{set_id_part}"
    )
    footer_right = (
        f"PROFILE: {profile.name} ({profile.cols}x{profile.rows}, v{profile.qr_version}, "
        f"ECC {profile.ecc_label}, {profile.data_tiles}+{profile.parity_tiles} RS, "
        f"{geometry.box_size}px/mod)  |  {geometry.width}x{geometry.height}"
    )
    draw.text((text_left, footer_y), footer_left, fill=64, font=font_meta)
    f_bbox = draw.textbbox((0, 0), footer_right, font=font_meta)
    f_right_w = f_bbox[2] - f_bbox[0]
    draw.text(
        (max(text_left, text_right - f_right_w), footer_y),
        footer_right,
        fill=64,
        font=font_meta,
    )

    # 3. Paste each QR tile into its exact grid position and embed stationary center focus anchor
    if profile.is_color:
        return _compose_color_frame(canvas, tile_packets, profile, geometry)
    _paste_qr_tiles(canvas, tile_packets, profile, geometry)
    return _apply_focus_anchor(canvas, geometry)


def render_repair_frame_image(
    tile_packets: list[TilePacket],
    repair: RepairBlock,
    profile: Profile,
    geometry: CanvasGeometry,
    *,
    global_index: int,
    total_beam_frames: int,
) -> Image.Image:
    """Render one <=1080p grayscale LBR1 inter-frame Reed-Solomon repair image."""
    canvas = Image.new("L", (geometry.width, geometry.height), 255)
    draw = ImageDraw.Draw(canvas)

    for box in geometry.fiducial_boxes:
        _draw_fiducial(draw, box)

    scale = min(geometry.width / MAX_IMAGE_WIDTH, geometry.height / MAX_IMAGE_HEIGHT)
    font_title = _load_font(max(13, int(round(22 * scale))), bold=True)
    font_meta = _load_font(max(11, int(round(17 * scale))), bold=False)

    tl_box, tr_box, _br_box, bl_box = geometry.fiducial_boxes
    text_left = tl_box[2] + max(14, int(round(20 * scale)))
    text_right = tr_box[0] - max(14, int(round(20 * scale)))

    pad = max(3, len(str(total_beam_frames)))
    stripe_end = repair.stripe_start + repair.stripe_data_count
    header_y = tl_box[1] + max(6, int(round(11 * scale)))
    header_left = (
        f"LIGHT-BEAM  |  REPAIR S{repair.stripe_id + 1} "
        f"R{repair.repair_index + 1}/{repair.stripe_parity_count} "
        f"(COVERS #{repair.stripe_start + 1}..#{stripe_end})"
    )
    header_right = (
        f"BEAM {global_index + 1:0{pad}d}/{total_beam_frames:0{pad}d}"
        f"  |  SET {repair.batch_id:08X}"
        f"  |  SRC {repair.batch_total_source}"
    )
    draw.text((text_left, header_y), header_left, fill=24, font=font_title)
    right_bbox = draw.textbbox((0, 0), header_right, font=font_title)
    right_w = right_bbox[2] - right_bbox[0]
    draw.text(
        (max(text_left, text_right - right_w), header_y),
        header_right,
        fill=24,
        font=font_title,
    )

    sep_top_y = tl_box[3] + max(4, int(round(6 * scale)))
    sep_bot_y = bl_box[1] - max(4, int(round(6 * scale)))
    draw.line([(text_left, sep_top_y), (text_right, sep_top_y)], fill=214, width=1)
    draw.line([(text_left, sep_bot_y), (text_right, sep_bot_y)], fill=214, width=1)

    footer_y = bl_box[1] + max(8, int(round(13 * scale)))
    footer_left = (
        f"INTER-FRAME RS PARITY: K={repair.stripe_data_count} + P={repair.stripe_parity_count}  |  "
        f"PAYLOAD: {len(repair.payload):,} B"
    )
    footer_right = (
        f"PROFILE: {profile.name} ({profile.cols}x{profile.rows}, v{profile.qr_version}, "
        f"ECC {profile.ecc_label}, {profile.data_tiles}+{profile.parity_tiles} RS, "
        f"{geometry.box_size}px/mod)  |  {geometry.width}x{geometry.height}"
    )
    draw.text((text_left, footer_y), footer_left, fill=64, font=font_meta)
    f_bbox = draw.textbbox((0, 0), footer_right, font=font_meta)
    f_right_w = f_bbox[2] - f_bbox[0]
    draw.text(
        (max(text_left, text_right - f_right_w), footer_y),
        footer_right,
        fill=64,
        font=font_meta,
    )

    if profile.is_color:
        return _compose_color_frame(canvas, tile_packets, profile, geometry)
    _paste_qr_tiles(canvas, tile_packets, profile, geometry)
    return _apply_focus_anchor(canvas, geometry)


def write_slideshow_viewer(
    output_dir: Path,
    image_paths: list[Path],
    *,
    file_name: str,
    file_path: str,
    transfer_id: int,
) -> Path:
    """Create a self-contained HTML fullscreen slideshow viewer for monitor display."""
    viewer_path = output_dir / f"{_safe_filename_stem(file_name)}_viewer.html"
    rel_names = [p.name for p in image_paths]
    frames_js = ", ".join(f'"{html.escape(name)}"' for name in rel_names)
    title = html.escape(f"light-beam: {file_path}")

    doc = f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1" />
<title>{title}</title>
<style>
  * {{ box-sizing: border-box; margin: 0; padding: 0; }}
  html, body {{
    width: 100%; height: 100%; background: #0f172a; color: #f8fafc;
    font-family: system-ui, -apple-system, Segoe UI, sans-serif;
    display: flex; flex-direction: column; overflow: hidden;
  }}
  #stage {{
    flex: 1; display: flex; align-items: center; justify-content: center;
    padding: 8px; min-height: 0;
  }}
  #frame-img {{
    max-width: 100%; max-height: 100%; object-fit: contain;
    image-rendering: pixelated; background: #fff;
    box-shadow: 0 10px 35px rgba(0,0,0,0.45);
  }}
  #controls {{
    display: flex; align-items: center; justify-content: space-between;
    padding: 10px 18px; background: #1e293b; border-top: 1px solid #334155;
    gap: 12px; font-size: 14px;
  }}
  .btns {{ display: flex; gap: 8px; align-items: center; }}
  button {{
    background: #334155; color: #f8fafc; border: 1px solid #475569;
    padding: 6px 14px; border-radius: 6px; cursor: pointer; font-size: 14px;
  }}
  button:hover {{ background: #475569; }}
  button:disabled {{ opacity: 0.4; cursor: default; }}
  .hint {{ color: #94a3b8; font-size: 12px; }}
  body.fullscreen #controls {{ display: none; }}
  body.fullscreen #stage {{ padding: 0; background: #000; }}
</style>
</head>
<body>
  <div id="stage">
    <img id="frame-img" alt="light-beam frame" />
  </div>
  <div id="controls">
    <div>
      <strong>{html.escape(file_path)}</strong>
      <span class="hint"> (ID {transfer_id:08X})</span>
    </div>
    <div class="btns">
      <button id="prev-btn">&larr; Prev</button>
      <span id="counter">1 / {len(image_paths)}</span>
      <button id="next-btn">Next &rarr;</button>
      <button id="fs-btn">Fullscreen (F)</button>
    </div>
    <div class="hint">Arrow keys / Space to step &middot; F for fullscreen &middot; Tip: keep brightness steady and avoid direct glare</div>
  </div>
<script>
  const frames = [{frames_js}];
  let idx = 0;
  const img = document.getElementById("frame-img");
  const counter = document.getElementById("counter");
  const prevBtn = document.getElementById("prev-btn");
  const nextBtn = document.getElementById("next-btn");
  const fsBtn = document.getElementById("fs-btn");

  function render() {{
    img.src = frames[idx];
    counter.textContent = `Frame ${{idx + 1}} / ${{frames.length}}`;
    prevBtn.disabled = idx === 0;
    nextBtn.disabled = idx === frames.length - 1;
  }}
  function step(delta) {{
    idx = Math.max(0, Math.min(frames.length - 1, idx + delta));
    render();
  }}
  function toggleFs() {{
    if (!document.fullscreenElement) {{
      document.documentElement.requestFullscreen().catch(() => {{}});
    }} else {{
      document.exitFullscreen().catch(() => {{}});
    }}
  }}
  prevBtn.onclick = () => step(-1);
  nextBtn.onclick = () => step(1);
  fsBtn.onclick = toggleFs;
  document.addEventListener("fullscreenchange", () => {{
    document.body.classList.toggle("fullscreen", !!document.fullscreenElement);
  }});
  document.addEventListener("keydown", (e) => {{
    if (e.key === "ArrowRight" || e.key === " " || e.key === "PageDown") {{
      e.preventDefault(); step(1);
    }} else if (e.key === "ArrowLeft" || e.key === "PageUp") {{
      e.preventDefault(); step(-1);
    }} else if (e.key === "Home") {{
      idx = 0; render();
    }} else if (e.key === "End") {{
      idx = frames.length - 1; render();
    }} else if (e.key === "f" || e.key === "F") {{
      toggleFs();
    }}
  }});
  render();
</script>
</body>
</html>
"""
    viewer_path.write_text(doc, encoding="utf-8")
    return viewer_path
