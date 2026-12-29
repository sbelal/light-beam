"""1080p image encoder for light-beam.

Converts any file into one or more camera-scannable PNG images (strictly <= 1080p)
containing a grid of Base45 Alphanumeric QR tiles, Reed-Solomon erasure parity
tiles, corner registration fiducials, and human-readable frame metadata.
"""

from __future__ import annotations

import html
import os
import re
from dataclasses import dataclass
from pathlib import Path

import qrcode
from PIL import Image, ImageDraw, ImageFont
from qrcode.util import MODE_ALPHA_NUM, QRData

from .base45 import b45encode
from .profiles import (
    DEFAULT_PROFILE,
    MAX_IMAGE_HEIGHT,
    MAX_IMAGE_WIDTH,
    CanvasGeometry,
    Profile,
    compute_canvas_geometry,
    get_profile,
)
from .protocol import (
    COMPRESSION_ZLIB,
    RepairBlock,
    TilePacket,
    build_frame_packets,
    normalize_encoded_path,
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


def _load_font(size: int, bold: bool = False) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    candidates = _FONT_CANDIDATES_BOLD if bold else _FONT_CANDIDATES_REGULAR
    for path in candidates:
        if os.path.exists(path):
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
    draw.rectangle((x0, y0, x1 - 1, y1 - 1), fill=(0, 0, 0))
    # Inner white square (4x4 units)
    draw.rectangle(
        (x0 + unit, y0 + unit, x1 - unit - 1, y1 - unit - 1),
        fill=(255, 255, 255),
    )
    # Center black square (2x2 units)
    draw.rectangle(
        (x0 + 2 * unit, y0 + 2 * unit, x1 - 2 * unit - 1, y1 - 2 * unit - 1),
        fill=(0, 0, 0),
    )


def _render_qr_tile(packet: TilePacket, profile: Profile, box_size: int) -> Image.Image:
    """Render a single TilePacket as a crisp RGB QR code with quiet zone."""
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
    return qr.make_image(fill_color="black", back_color="white").convert("RGB")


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
    """Render one complete <=1080p frame image containing all QR tiles and metadata."""
    canvas = Image.new("RGB", (geometry.width, geometry.height), (255, 255, 255))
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
    draw.text((text_left, header_y), header_left, fill=(15, 23, 42), font=font_title)
    right_bbox = draw.textbbox((0, 0), header_right, font=font_title)
    right_w = right_bbox[2] - right_bbox[0]
    draw.text(
        (max(text_left, text_right - right_w), header_y),
        header_right,
        fill=(15, 23, 42),
        font=font_title,
    )

    # Subtle header/footer separator lines (kept well inside fiducial span)
    sep_top_y = tl_box[3] + max(4, int(round(6 * scale)))
    sep_bot_y = bl_box[1] - max(4, int(round(6 * scale)))
    draw.line([(text_left, sep_top_y), (text_right, sep_top_y)], fill=(210, 214, 220), width=1)
    draw.line([(text_left, sep_bot_y), (text_right, sep_bot_y)], fill=(210, 214, 220), width=1)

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
    draw.text((text_left, footer_y), footer_left, fill=(55, 65, 81), font=font_meta)
    f_bbox = draw.textbbox((0, 0), footer_right, font=font_meta)
    f_right_w = f_bbox[2] - f_bbox[0]
    draw.text(
        (max(text_left, text_right - f_right_w), footer_y),
        footer_right,
        fill=(55, 65, 81),
        font=font_meta,
    )

    # 3. Paste each QR tile into its exact grid position
    for pkt, tile_geom in zip(tile_packets, geometry.tiles):
        qr_img = _render_qr_tile(pkt, profile, tile_geom.box_size)
        expected_w = tile_geom.outer_box[2] - tile_geom.outer_box[0]
        expected_h = tile_geom.outer_box[3] - tile_geom.outer_box[1]
        if qr_img.size != (expected_w, expected_h):
            raise RuntimeError(
                f"Rendered QR size {qr_img.size} != expected {(expected_w, expected_h)}"
            )
        canvas.paste(qr_img, (tile_geom.outer_box[0], tile_geom.outer_box[1]))

    return canvas


def render_repair_frame_image(
    tile_packets: list[TilePacket],
    repair: RepairBlock,
    profile: Profile,
    geometry: CanvasGeometry,
    *,
    global_index: int,
    total_beam_frames: int,
) -> Image.Image:
    """Render one <=1080p LBR1 inter-frame Reed-Solomon repair image."""
    canvas = Image.new("RGB", (geometry.width, geometry.height), (255, 255, 255))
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
    draw.text((text_left, header_y), header_left, fill=(15, 23, 42), font=font_title)
    right_bbox = draw.textbbox((0, 0), header_right, font=font_title)
    right_w = right_bbox[2] - right_bbox[0]
    draw.text(
        (max(text_left, text_right - right_w), header_y),
        header_right,
        fill=(15, 23, 42),
        font=font_title,
    )

    sep_top_y = tl_box[3] + max(4, int(round(6 * scale)))
    sep_bot_y = bl_box[1] - max(4, int(round(6 * scale)))
    draw.line([(text_left, sep_top_y), (text_right, sep_top_y)], fill=(210, 214, 220), width=1)
    draw.line([(text_left, sep_bot_y), (text_right, sep_bot_y)], fill=(210, 214, 220), width=1)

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
    draw.text((text_left, footer_y), footer_left, fill=(55, 65, 81), font=font_meta)
    f_bbox = draw.textbbox((0, 0), footer_right, font=font_meta)
    f_right_w = f_bbox[2] - f_bbox[0]
    draw.text(
        (max(text_left, text_right - f_right_w), footer_y),
        footer_right,
        fill=(55, 65, 81),
        font=font_meta,
    )

    for pkt, tile_geom in zip(tile_packets, geometry.tiles):
        qr_img = _render_qr_tile(pkt, profile, tile_geom.box_size)
        canvas.paste(qr_img, (tile_geom.outer_box[0], tile_geom.outer_box[1]))

    return canvas


def _write_slideshow_viewer(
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


@dataclass(frozen=True)
class EncodeResult:
    """Summary of an encode operation."""

    source_file: Path
    file_name: str
    encoded_path: str
    file_size: int
    sha256_hex: str
    transfer_id: int
    profile_name: str
    image_size: tuple[int, int]
    box_size: int
    total_frames: int
    image_paths: list[Path]
    viewer_path: Path | None


def encode_file(
    input_file: str | os.PathLike[str],
    output_dir: str | os.PathLike[str],
    *,
    encoded_path: str | None = None,
    base_dir: str | os.PathLike[str] | None = None,
    profile_name: str = DEFAULT_PROFILE,
    width: int = MAX_IMAGE_WIDTH,
    height: int = MAX_IMAGE_HEIGHT,
    compress: bool = True,
    transfer_id: int | None = None,
    generate_viewer: bool = True,
) -> EncodeResult:
    """Encode a file into one or more <=1080p PNG images in `output_dir`."""
    src = Path(input_file)
    if not src.is_file():
        raise FileNotFoundError(f"Input file not found: {src}")

    profile = get_profile(profile_name)
    geometry = compute_canvas_geometry(profile, width=width, height=height)

    file_name = src.name
    if encoded_path is not None:
        logical_path = normalize_encoded_path(encoded_path)
    elif base_dir is not None:
        rel = os.path.relpath(src.resolve(), Path(base_dir).resolve())
        logical_path = normalize_encoded_path(rel)
    else:
        try:
            rel = str(src.resolve().relative_to(Path.cwd().resolve()))
            logical_path = normalize_encoded_path(rel)
        except ValueError:
            logical_path = normalize_encoded_path(str(src))

    if not logical_path:
        logical_path = file_name

    raw_bytes = src.read_bytes()
    frame_tiles_list, tid, sha256, comp_flag = build_frame_packets(
        raw_bytes=raw_bytes,
        file_name=file_name,
        file_path=logical_path,
        data_tiles=profile.data_tiles,
        parity_tiles=profile.parity_tiles,
        max_tile_bytes=profile.max_tile_bytes,
        transfer_id=transfer_id,
        compress=compress,
    )

    out_dir = Path(output_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    total_frames = len(frame_tiles_list)
    pad = max(3, len(str(total_frames)))
    stem = _safe_filename_stem(file_name)

    image_paths: list[Path] = []
    for frame_idx, tile_packets in enumerate(frame_tiles_list):
        img = render_frame_image(
            tile_packets=tile_packets,
            profile=profile,
            geometry=geometry,
            file_name=file_name,
            file_path=logical_path,
            file_size=len(raw_bytes),
            file_sha256=sha256,
            compression=comp_flag,
            batch_id=tid,
            batch_frame_index=frame_idx,
            batch_total_frames=total_frames,
        )
        out_name = f"{stem}_frame_{frame_idx + 1:0{pad}d}_of_{total_frames:0{pad}d}.png"
        out_path = out_dir / out_name
        img.save(out_path, format="PNG", optimize=True)
        image_paths.append(out_path)

    viewer_path: Path | None = None
    if generate_viewer:
        viewer_path = _write_slideshow_viewer(
            out_dir,
            image_paths,
            file_name=file_name,
            file_path=logical_path,
            transfer_id=tid,
        )

    return EncodeResult(
        source_file=src,
        file_name=file_name,
        encoded_path=logical_path,
        file_size=len(raw_bytes),
        sha256_hex=sha256.hex(),
        transfer_id=tid,
        profile_name=profile.name,
        image_size=(geometry.width, geometry.height),
        box_size=geometry.box_size,
        total_frames=total_frames,
        image_paths=image_paths,
        viewer_path=viewer_path,
    )
