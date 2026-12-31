"""Command-line interface for light-beam."""

from __future__ import annotations

import argparse
import importlib.util
import multiprocessing
import sys
import tempfile
from pathlib import Path

from ._version import __version__
from .batch import BeamPlan, build_beam_plan, export_beam_plan, export_beam_video
from .capture import (
    OpenCVCameraSource,
    capture_video_stream,
)
from .codec_registry import list_external_profiles
from .decoder import scan_image
from .profiles import DEFAULT_PROFILE, MAX_IMAGE_HEIGHT, MAX_IMAGE_WIDTH, PROFILES
from .protocol import DEFAULT_REPAIR_RATIO, DEFAULT_STRIPE_SIZE
from .simulator import CameraSimConfig, simulate_camera_capture
from .uninstall import discover_uninstall_targets, format_bytes, perform_uninstall
from .unpacker import unpack_sources


def _add_beam_filter_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--mode",
        choices=["per-file", "archive"],
        default="per-file",
        help=(
            "Multi-file encoding mode (default: per-file). "
            "'per-file' encodes each file with its own metadata & frames; "
            "'archive' packs a codebase into a compressed .lightbeam.tar.gz bundle "
            "for maximum optical speed and auto-extracts on unpack."
        ),
    )
    parser.add_argument(
        "--base-dir",
        default=None,
        help="Compute embedded relative paths relative to this directory.",
    )
    parser.add_argument(
        "--include",
        action="append",
        default=None,
        help="Glob pattern(s) of files to include (may be repeated, e.g. --include '*.py').",
    )
    parser.add_argument(
        "--exclude",
        action="append",
        default=None,
        help="Glob pattern(s) of files/dirs to exclude (may be repeated).",
    )
    parser.add_argument(
        "--no-default-ignore",
        action="store_true",
        help="Include default-ignored folders (.git, node_modules, __pycache__, .venv) and .gitignore matches.",
    )
    parser.add_argument(
        "--no-gitignore",
        action="store_true",
        help="Do not exclude files matched by .gitignore when a Git repository is detected.",
    )
    available_profiles = list(PROFILES.keys()) + [
        str(p["name"])
        for p in list_external_profiles()
        if str(p.get("name", "")) not in PROFILES
    ]
    parser.add_argument(
        "--profile",
        choices=available_profiles,
        default=DEFAULT_PROFILE,
        help=(
            f"Density/reliability profile (default: {DEFAULT_PROFILE}). "
            "robust=8px/mod + 2 parity tiles, balanced=7px/mod + 1 parity tile, "
            "dense=5px/mod + 1 parity tile."
        ),
    )
    parser.add_argument(
        "--width",
        type=int,
        default=MAX_IMAGE_WIDTH,
        help=f"Output image width in pixels, <= {MAX_IMAGE_WIDTH} (default: {MAX_IMAGE_WIDTH}).",
    )
    parser.add_argument(
        "--height",
        type=int,
        default=MAX_IMAGE_HEIGHT,
        help=f"Output image height in pixels, <= {MAX_IMAGE_HEIGHT} (default: {MAX_IMAGE_HEIGHT}).",
    )
    parser.add_argument(
        "--no-compress",
        action="store_true",
        help="Disable zlib compression of file contents (per-file mode).",
    )
    parser.add_argument(
        "--repair-ratio",
        type=float,
        default=DEFAULT_REPAIR_RATIO,
        help=(
            f"Inter-frame RS repair parity ratio appended after source frames "
            f"(default: {DEFAULT_REPAIR_RATIO}; set 0 to disable)."
        ),
    )
    parser.add_argument(
        "--stripe-size",
        type=int,
        default=DEFAULT_STRIPE_SIZE,
        help=(
            f"Source frames per inter-frame RS repair stripe, 2..192 "
            f"(default: {DEFAULT_STRIPE_SIZE})."
        ),
    )


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="light-beam",
        description=(
            "Transfer files or entire codebases optically via <=1080p monitor images, "
            "automated camera snapshot capture, and parallel image-to-file unpacking."
        ),
    )
    parser.add_argument(
        "-v",
        "--version",
        action="version",
        version=f"light-beam {__version__}",
        help="Show the installed light-beam release version and exit.",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    # encode (single file OR directory/codebase)
    p_enc = subparsers.add_parser(
        "encode",
        help="Encode a file or directory/codebase into <=1080p PNG image(s).",
    )
    p_enc.add_argument(
        "inputs",
        nargs="+",
        help="Path(s) to file(s) and/or codebase directory/directories to encode.",
    )
    p_enc.add_argument(
        "-o",
        "--output-dir",
        default="light_beam_out",
        help="Directory where generated PNG images will be written (default: light_beam_out).",
    )
    p_enc.add_argument(
        "--path",
        dest="encoded_path",
        default=None,
        help="Override the embedded logical file path (when encoding a single file).",
    )
    p_enc.add_argument(
        "--no-viewer",
        action="store_true",
        help="Do not generate the HTML fullscreen slideshow viewer alongside PNG frames.",
    )
    p_enc.add_argument(
        "--video",
        dest="video_path",
        default=None,
        help="Export a playable optical video file (e.g. beam.mp4 or beam.avi) instead of loose PNGs.",
    )
    p_enc.add_argument(
        "--fps",
        type=float,
        default=5.0,
        help="Frames (slides) per second when exporting with --video (default: 5.0; range: 0.1-60.0).",
    )
    p_enc.add_argument(
        "--loops",
        type=int,
        default=2,
        help="Number of full playback loops to include in --video output (default: 2).",
    )
    p_enc.add_argument(
        "--render-workers",
        type=int,
        default=None,
        help="Parallel worker count for rendering frames during --video export (default: auto).",
    )
    _add_beam_filter_args(p_enc)

    # serve (Sender & Studio Server: optional initial beam + synced control API + /capture + /unpack)
    p_srv = subparsers.add_parser(
        "serve",
        help="Start the Sender & Web Studio Server (pass file/dir paths to beam immediately, or omit for Studio / Unpack / Capture).",
    )
    p_srv.add_argument(
        "inputs",
        nargs="*",
        help="Optional file(s) and/or directory/directories to beam immediately.",
    )
    p_srv.add_argument("--host", default="0.0.0.0", help="Bind host (default: 0.0.0.0).")
    p_srv.add_argument("--port", type=int, default=8765, help="Bind port (default: 8765).")
    p_srv.add_argument(
        "--interval",
        type=float,
        default=0.2,
        help="Auto-advance interval in seconds when playing (default: 0.2s / 5 fps; min: 0.05s).",
    )
    p_srv.add_argument(
        "--autoplay",
        action="store_true",
        help="Start auto-advancing frames immediately once pre-rendering finishes.",
    )
    p_srv.add_argument(
        "--no-loop",
        action="store_true",
        help="Stop at the last frame instead of looping.",
    )
    p_srv.add_argument(
        "--https",
        action="store_true",
        help="Serve over self-signed HTTPS (enabled by default for mobile camera pairing).",
    )
    p_srv.add_argument(
        "--http",
        "--no-https",
        dest="plain_http",
        action="store_true",
        help="Serve over plain HTTP instead of the default self-signed HTTPS.",
    )
    p_srv.add_argument(
        "--no-prerender",
        action="store_true",
        help="Disable upfront parallel PNG pre-rendering into a temp store (render frames lazily instead).",
    )
    p_srv.add_argument(
        "--render-workers",
        type=int,
        default=None,
        help="Parallel worker count for upfront PNG pre-rendering (default: auto).",
    )
    _add_beam_filter_args(p_srv)

    # app / gui (Cross-platform Desktop App embedding the live server + native WebView)
    p_app = subparsers.add_parser(
        "app",
        aliases=["gui"],
        help="Launch the native cross-platform Desktop App (embeds the live server and renders QR frames directly).",
    )
    p_app.add_argument(
        "inputs",
        nargs="*",
        help="Optional initial file(s) or directory/directories to load immediately.",
    )
    p_app.add_argument("--host", default="0.0.0.0", help="Bind host (default: 0.0.0.0).")
    p_app.add_argument("--port", type=int, default=8765, help="Preferred bind port (default: 8765).")
    p_app.add_argument(
        "--interval",
        type=float,
        default=0.2,
        help="Auto-advance interval in seconds when playing (default: 0.2s / 5 fps; min: 0.05s).",
    )
    p_app.add_argument(
        "--autoplay",
        action="store_true",
        help="Start auto-advancing frames immediately if initial inputs are provided.",
    )
    p_app.add_argument(
        "--no-loop",
        action="store_true",
        help="Stop at the last frame instead of looping.",
    )
    p_app.add_argument(
        "--https",
        action="store_true",
        help="Serve LAN pairing over self-signed HTTPS (enabled by default for mobile camera access).",
    )
    p_app.add_argument(
        "--http",
        "--no-https",
        dest="plain_http",
        action="store_true",
        help="Serve over plain HTTP instead of the default self-signed HTTPS.",
    )
    p_app.add_argument(
        "--no-prerender",
        action="store_true",
        help="Disable upfront parallel PNG pre-rendering when initial inputs are given.",
    )
    p_app.add_argument(
        "--render-workers",
        type=int,
        default=None,
        help="Parallel worker count for upfront PNG pre-rendering (default: auto).",
    )
    p_app.add_argument(
        "--hide-console",
        action="store_true",
        help=argparse.SUPPRESS,
    )
    _add_beam_filter_args(p_app)

    # capture (Automated high-throughput air-gap webcam client)
    p_cap = subparsers.add_parser(
        "capture",
        help="Automated camera capture client (watches monitor and decodes QR frames in parallel).",
    )
    p_cap.add_argument(
        "--camera",
        default="0",
        help="OpenCV camera index (e.g. 0) or video file path (default: 0).",
    )
    p_cap.add_argument(
        "-o",
        "--output-dir",
        default="light_beam_snapshots",
        help="Directory to save captured JPEG snapshots (default: light_beam_snapshots).",
    )
    p_cap.add_argument(
        "--zip",
        dest="zip_path",
        default=None,
        help="Also bundle all captured snapshots into a portable .zip file.",
    )
    p_cap.add_argument(
        "--unpack-dir",
        default=None,
        help="Automatically unpack captured snapshots back into files in this directory when finished.",
    )
    p_cap.add_argument(
        "--max-snapshots",
        type=int,
        default=2000,
        help="Maximum candidate frames in video-stream mode (default: 2000).",
    )
    p_cap.add_argument(
        "--workers",
        type=int,
        default=None,
        help="Parallel QR decoder threads for video-stream capture (default: auto).",
    )
    p_cap.add_argument(
        "--stable-frames",
        type=int,
        default=2,
        help="Consecutive low-motion video frames required before decoding a slide (default: 2).",
    )
    p_cap.add_argument(
        "--no-save-snapshots",
        action="store_true",
        help="Decode video stream directly in memory without saving JPEGs (ideal with --unpack-dir).",
    )
    p_cap.add_argument(
        "--timeout",
        type=float,
        default=None,
        help="Optional timeout in seconds for capture.",
    )
    p_cap.add_argument(
        "--overwrite",
        action="store_true",
        help="Overwrite existing files when --unpack-dir is set.",
    )

    # unpack / unzip (parallel multi-file image, video & snapshot-ZIP decoder)
    p_unp = subparsers.add_parser(
        "unpack",
        aliases=["unzip"],
        help="Unzip camera photos, recorded videos (.mp4/.mov/.webm/.avi), folders, or snapshot .zip archives back into the original files.",
    )
    p_unp.add_argument(
        "inputs",
        nargs="+",
        help="Image file(s), recorded video(s), directories of photos/videos, and/or snapshot .zip archive(s).",
    )
    p_unp.add_argument(
        "-o",
        "--output-dir",
        default="light_beam_restored",
        help="Directory where reconstructed file tree will be written (default: light_beam_restored).",
    )
    p_unp.add_argument(
        "--flat",
        action="store_true",
        help="Ignore embedded directory paths and write reconstructed files directly into output-dir.",
    )
    p_unp.add_argument(
        "--overwrite",
        action="store_true",
        help="Overwrite existing files in output-dir.",
    )
    p_unp.add_argument(
        "--no-extract-archive",
        action="store_true",
        help="Keep .lightbeam.tar.gz bundle files instead of auto-extracting them.",
    )
    p_unp.add_argument(
        "--workers",
        type=int,
        default=None,
        help="Number of parallel decoding threads (default: auto).",
    )

    # inspect
    p_ins = subparsers.add_parser(
        "inspect",
        help="Inspect one or more images/photos and report embedded filename, path, series number, and tile health.",
    )
    p_ins.add_argument("inputs", nargs="+", help="Image file(s) to inspect.")

    # simulate-camera
    p_sim = subparsers.add_parser(
        "simulate-camera",
        help="Simulate taking a handheld smartphone photo of a monitor displaying an encoded image.",
    )
    p_sim.add_argument("input_image", help="Path to an encoded PNG frame.")
    p_sim.add_argument("output_photo", help="Path to write the simulated JPEG camera photo.")
    p_sim.add_argument("--tilt", type=float, default=0.055, help="Perspective strength (default: 0.055).")
    p_sim.add_argument("--blur", type=float, default=1.0, help="Gaussian blur sigma (default: 1.0).")
    p_sim.add_argument("--moire", type=float, default=14.0, help="LCD moiré amplitude (default: 14.0).")
    p_sim.add_argument("--jpeg-quality", type=int, default=78, help="JPEG quality 1-100 (default: 78).")
    p_sim.add_argument("--seed", type=int, default=42, help="Random seed (default: 42).")

    # uninstall (full cross-platform removal of light-beam binary, PATH, and temp files)
    p_uninst = subparsers.add_parser(
        "uninstall",
        help="Completely remove light-beam, PATH entries, and all temporary frames/videos/files from this machine.",
    )
    p_uninst.add_argument(
        "-y",
        "--yes",
        action="store_true",
        help="Skip confirmation prompt and remove all light-beam files immediately.",
    )
    p_uninst.add_argument(
        "--dry-run",
        action="store_true",
        help="Show all binaries, directories, PATH entries, and temp files that would be removed without deleting them.",
    )
    p_uninst.add_argument(
        "--temp-only",
        action="store_true",
        help="Remove only temporary cached frames, videos, TLS certs, and unpack jobs while keeping light-beam installed.",
    )

    return parser


def _build_plan_from_args(
    args: argparse.Namespace, *, encoded_path: str | None = None
) -> BeamPlan:
    return build_beam_plan(
        args.inputs,
        mode=args.mode,
        profile_name=args.profile,
        width=args.width,
        height=args.height,
        base_dir=args.base_dir,
        encoded_path=encoded_path,
        include_globs=args.include,
        exclude_globs=args.exclude,
        use_default_ignores=not args.no_default_ignore,
        use_gitignore=False if args.no_gitignore else None,
        compress=not args.no_compress,
        repair_ratio=args.repair_ratio,
        stripe_size=args.stripe_size,
    )


def _cmd_encode(args: argparse.Namespace) -> int:
    plan = _build_plan_from_args(args, encoded_path=args.encoded_path)

    if args.video_path:
        vres = export_beam_video(
            plan,
            args.video_path,
            fps=args.fps,
            loops=args.loops,
            workers=args.render_workers,
        )
        print(f"Video:        {vres.output_path}")
        print(f"Encoder:      {vres.encoder}")
        print(f"Mode:         {plan.mode}")
        print(f"Set ID:       {plan.batch_id:08X}")
        print(f"Source files: {plan.source_file_count}")
        print(f"Total bytes:  {plan.total_bytes:,}")
        print(
            f"Profile:      {plan.profile.name} "
            f"({vres.width}x{vres.height}, {plan.geometry.box_size} px/module)"
        )
        print(
            f"Slides:       {vres.total_unique_frames} unique frame(s) x {vres.loops} loop(s) "
            f"@ {vres.fps:.2f} fps ({vres.duration_seconds:.1f}s)"
        )
        return 0

    written = export_beam_plan(
        plan,
        args.output_dir,
        generate_viewer=not args.no_viewer,
    )
    print(f"Mode:         {plan.mode}")
    print(f"Set ID:       {plan.batch_id:08X}")
    print(f"Source files: {plan.source_file_count}")
    print(f"Total bytes:  {plan.total_bytes:,}")
    print(
        f"Profile:      {plan.profile.name} "
        f"({plan.geometry.width}x{plan.geometry.height}, {plan.geometry.box_size} px/module)"
    )
    print(
        f"Total frames: {len(written)} ({plan.source_frame_count} source + "
        f"{plan.repair_frame_count} repair) written to {args.output_dir}"
    )
    for f in plan.files:
        end_frame = f.start_global_frame + f.frame_count
        print(
            f"  - {f.encoded_path} ({f.file_size:,} B, {f.frame_count} frame(s), "
            f"set #{f.start_global_frame + 1}..{end_frame}/{plan.source_frame_count}, ID {f.transfer_id:08X})"
        )
    return 0


def _run_uvicorn(app, host: str, port: int, use_https: bool) -> int:
    import uvicorn

    from .server import _detect_lan_ip, generate_self_signed_tls

    scheme = "https" if use_https else "http"
    lan_ip = _detect_lan_ip()
    print(f"light-beam server listening on {scheme}://{host}:{port}")
    print(f"  Local URL:   {scheme}://localhost:{port}/")
    print(f"  Capture UI:  {scheme}://localhost:{port}/capture")
    print(f"  Unzip UI:    {scheme}://localhost:{port}/unpack")
    if lan_ip:
        print(f"  LAN Capture: {scheme}://{lan_ip}:{port}/capture")

    ssl_kwargs: dict = {}
    tmp_ctx = None
    if use_https:
        tmp_ctx = tempfile.TemporaryDirectory(prefix="lightbeam_tls_")
        cert_path, key_path = generate_self_signed_tls(Path(tmp_ctx.name))
        ssl_kwargs["ssl_certfile"] = str(cert_path)
        ssl_kwargs["ssl_keyfile"] = str(key_path)

    try:
        uvicorn.run(app, host=host, port=port, log_level="info", **ssl_kwargs)
    finally:
        if tmp_ctx is not None:
            tmp_ctx.cleanup()
    return 0


def _cmd_serve(args: argparse.Namespace) -> int:
    from .server import create_app

    plan: BeamPlan | None = None
    source_inputs: list[str] = []
    if args.inputs:
        source_inputs = [str(p) for p in args.inputs]
        plan = _build_plan_from_args(args)
        print(
            f"Prepared beam plan: {plan.source_file_count} file(s), "
            f"{plan.source_frame_count} source + {plan.repair_frame_count} repair = "
            f"{plan.total_frames} frame(s) (set {plan.batch_id:08X}, {plan.mode} mode, "
            f"profile={plan.profile.name}, {plan.geometry.width}x{plan.geometry.height})"
        )
        if not args.no_prerender:
            cache_dir = plan.start_background_prerender(workers=args.render_workers)
            print(f"Pre-rendering {plan.total_frames} PNG frame(s) in parallel into temp store: {cache_dir}")

    app = create_app(
        plan,
        interval_ms=int(round(args.interval * 1000)),
        loop=not args.no_loop,
        autoplay=args.autoplay,
        source_inputs=source_inputs,
    )
    try:
        return _run_uvicorn(app, args.host, args.port, use_https=not args.plain_http)
    finally:
        if plan is not None:
            plan.close()


def _cmd_app(args: argparse.Namespace) -> int:
    from .desktop import launch_desktop_app

    plan = None
    source_inputs: list[str] = []
    if args.inputs:
        source_inputs = [str(p) for p in args.inputs]
        plan = _build_plan_from_args(args)
        if not args.no_prerender:
            plan.start_background_prerender(workers=args.render_workers)

    return launch_desktop_app(
        plan,
        host=args.host,
        port=args.port,
        interval_ms=int(round(args.interval * 1000)),
        loop=not args.no_loop,
        autoplay=args.autoplay,
        use_https=not args.plain_http,
        source_inputs=source_inputs,
        hide_console=args.hide_console,
    )


def _cmd_capture(args: argparse.Namespace) -> int:
    cam_src: int | str = int(args.camera) if args.camera.isdigit() else args.camera
    source = OpenCVCameraSource(cam_src)
    try:
        print("Starting high-throughput video-stream capture (Ctrl+C to stop)...")
        res = capture_video_stream(
            source=source,
            output_dir=None if args.no_save_snapshots else args.output_dir,
            max_candidates=args.max_snapshots,
            timeout_seconds=args.timeout,
            stable_frames=args.stable_frames,
            workers=args.workers,
            save_snapshots=not args.no_save_snapshots,
            zip_path=args.zip_path,
            unpack_dir=args.unpack_dir,
            overwrite=args.overwrite,
            on_progress=lambda done, tot, msg: print(
                f"  [{done}/{tot if tot is not None else '?'}] {msg}"
            ),
        )
    except KeyboardInterrupt:
        print("\nCapture interrupted by user.")
        return 0
    finally:
        source.close()

    print(f"\nCaptured {len(res.snapshot_paths)} snapshot(s) in {args.output_dir}")
    if res.zip_path:
        print(f"Snapshot ZIP: {res.zip_path}")
    if res.unpack_result:
        restored = res.unpack_result.all_restored_files
        print(f"Unpacked {len(restored)} file(s) into {args.unpack_dir}")
    return 0


def _cmd_unpack(args: argparse.Namespace) -> int:
    result = unpack_sources(
        inputs=args.inputs,
        output_dir=args.output_dir,
        preserve_path=not args.flat,
        overwrite=args.overwrite,
        extract_archives=not args.no_extract_archive,
        workers=args.workers,
    )
    print(f"Scanned {len(result.scanned_images)} image(s).")
    if not result.transfers:
        print("No valid light-beam QR tiles were detected.", file=sys.stderr)
        return 1

    all_ok = True
    for batch in result.batches:
        rep_note = (
            f" ({batch.recovered_via_repair} recovered via {batch.repair_frames_received} repair frame(s))"
            if batch.repair_frames_received > 0
            else ""
        )
        if batch.complete:
            print(
                f"Set {batch.batch_id:08X}: {len(batch.captured_frames)} / {batch.total_frames} "
                f"image(s) decoded{rep_note} [COMPLETE]"
            )
        else:
            all_ok = False
            missing_set = [m + 1 for m in batch.missing_frames]
            print(
                f"Set {batch.batch_id:08X}: {len(batch.captured_frames)} / {batch.total_frames} "
                f"image(s) decoded{rep_note} [INCOMPLETE — missing set image(s): {missing_set}]"
            )

    for tr in result.transfers:
        print(f"\nTransfer ID: {tr.transfer_id:08X}")
        if tr.file_path:
            print(f"  File path:  {tr.file_path}")
        if tr.file_size is not None:
            print(f"  File size:  {tr.file_size:,} bytes")
        if tr.sha256_hex:
            print(f"  SHA-256:    {tr.sha256_hex}")
        print(f"  Frames:     {len(tr.decoded_frames)} / {tr.total_frames} decoded")
        if tr.complete:
            print("  Status:     COMPLETE")
        elif tr.error:
            all_ok = False
            print(f"  Status:     ERROR: {tr.error}", file=sys.stderr)
        else:
            all_ok = False
            print(f"  Status:     INCOMPLETE (missing frame(s): {[m + 1 for m in tr.missing_frames]})")
            for f_idx, (got, need) in sorted(tr.partial_frames.items()):
                print(
                    f"    - Frame {f_idx + 1}: {got}/{need} tiles decoded "
                    "(take another photo of this frame to fill remaining tiles)"
                )

    restored = result.all_restored_files
    if restored:
        print(f"\nRestored {len(restored)} file(s) into {result.output_dir}:")
        for p in restored:
            rel = p.relative_to(result.output_dir) if result.output_dir else p
            print(f"  - {rel}")

    return 0 if all_ok else 2


def _cmd_inspect(args: argparse.Namespace) -> int:
    any_found = False
    for img_arg in args.inputs:
        report = scan_image(Path(img_arg))
        print(
            f"Image: {report.image_path} "
            f"({report.image_size[0]}x{report.image_size[1]}, passes={','.join(report.passes_used)})"
        )
        if not report.tiles_found:
            print("  No light-beam tiles detected.")
            continue
        any_found = True
        for (tid, f_idx), pkt_map in sorted(report.tiles_found.items()):
            sample = next(iter(pkt_map.values()))
            print(
                f"  Transfer {tid:08X} | Series {f_idx + 1}/{sample.total_frames} | "
                f"Tiles decoded: {len(pkt_map)}/{sample.total_tiles} (need >= {sample.data_tiles})"
            )
            fb = report.frames_reconstructed.get((tid, f_idx))
            rb = report.repairs_reconstructed.get((tid, f_idx))
            if fb is not None:
                m = fb.metadata
                print(f"    Set:        {m.batch_frame_index + 1}/{m.batch_total_frames} (Set ID {m.batch_id:08X})")
                print(f"    File name:  {m.file_name}")
                print(f"    File path:  {m.file_path}")
                print(f"    File size:  {m.file_size:,} bytes")
                print(f"    SHA-256:    {m.file_sha256.hex()}")
                print(f"    Chunk:      offset {m.chunk_offset}, length {m.chunk_len} B")
            elif rb is not None:
                print(
                    f"    Repair:     Stripe {rb.stripe_id + 1} "
                    f"R{rb.repair_index + 1}/{rb.stripe_parity_count} "
                    f"(Set ID {rb.batch_id:08X}, covers #{rb.stripe_start + 1}..#{rb.stripe_start + rb.stripe_data_count} "
                    f"of {rb.batch_total_source})"
                )
                print(f"    Payload:    {len(rb.payload):,} bytes")
            else:
                print("    Frame not yet recoverable from this photo alone.")
    return 0 if any_found else 1


def _cmd_simulate(args: argparse.Namespace) -> int:
    cfg = CameraSimConfig(
        perspective_strength=args.tilt,
        blur_sigma=args.blur,
        moire_amplitude=args.moire,
        jpeg_quality=args.jpeg_quality,
        seed=args.seed,
    )
    simulate_camera_capture(args.input_image, args.output_photo, config=cfg)
    print(f"Wrote simulated camera photo: {args.output_photo}")
    return 0


def _cmd_uninstall(args: argparse.Namespace) -> int:
    plan = discover_uninstall_targets(temp_only=bool(args.temp_only))
    mode_label = "temp cleanup" if args.temp_only else "full uninstall"
    print(f"light-beam {__version__} — {mode_label}")
    print(f"System temp folder: {Path(tempfile.gettempdir()).resolve()}")

    if not plan.has_anything:
        print("No light-beam binaries, directories, PATH entries, or temporary files were found.")
        return 0

    print("\nDiscovered light-beam traces to remove:")
    if plan.binary_paths:
        print("  Binaries:")
        for bp in plan.binary_paths:
            print(f"    - {bp}")
    if plan.data_dirs:
        print("  Install / data directories:")
        for dd in plan.data_dirs:
            print(f"    - {dd}")
    if plan.windows_path_entries:
        print("  Windows User PATH entries:")
        for entry in plan.windows_path_entries:
            print(f"    - {entry}")
    if plan.temp_paths:
        print(f"  Temporary files / folders ({len(plan.temp_paths)}):")
        for tp in plan.temp_paths:
            print(f"    - {tp}")
    if plan.pip_installed:
        print(f"  Python package: light-beam (via {sys.executable} -m pip uninstall -y light-beam)")
    print(f"\nEstimated disk space to reclaim: {format_bytes(plan.estimated_bytes)}")

    if args.dry_run:
        print("\nDry run complete — no files or settings were modified.")
        return 0

    if not args.yes:
        try:
            answer = input("\nProceed with removal? [y/N]: ").strip().lower()
        except (EOFError, KeyboardInterrupt):
            print("\nUninstall cancelled.")
            return 1
        if answer not in ("y", "yes"):
            print("Uninstall cancelled.")
            return 1

    report = perform_uninstall(plan, dry_run=False, temp_only=bool(args.temp_only))
    print("\nRemoval summary:")
    print(f"  Temp paths removed:      {len(report.removed_temp_paths)}")
    if not args.temp_only:
        print(f"  Binaries removed:        {len(report.removed_binaries)}")
        print(f"  Directories removed:     {len(report.removed_data_dirs)}")
        if report.removed_path_entries:
            print(f"  User PATH cleaned:       {', '.join(report.removed_path_entries)}")
        if report.pip_uninstalled:
            print("  Python package removed:  light-beam")
        if report.deferred_windows_paths:
            print("  Scheduled for immediate post-exit removal on Windows:")
            for dp in report.deferred_windows_paths:
                print(f"    - {dp}")
    print(f"  Disk space reclaimed:    ~{format_bytes(report.freed_bytes)}")

    if report.errors:
        print("\nWarnings / errors:", file=sys.stderr)
        for err in report.errors:
            print(f"  - {err}", file=sys.stderr)
        return 1

    print("\nlight-beam cleanup complete.")
    return 0


def main(argv: list[str] | None = None) -> int:
    multiprocessing.freeze_support()
    # Dual-mode launch: double-clicking the standalone executable (no CLI args) opens
    # the native Desktop App automatically when pywebview is installed.
    if argv is None and len(sys.argv) <= 1:
        if importlib.util.find_spec("webview") is not None:
            argv = ["app", "--hide-console"]
    parser = _build_parser()
    args = parser.parse_args(argv)
    try:
        if args.command == "encode":
            return _cmd_encode(args)
        if args.command == "serve":
            return _cmd_serve(args)
        if args.command in ("app", "gui"):
            return _cmd_app(args)
        if args.command == "capture":
            return _cmd_capture(args)
        if args.command in ("unpack", "unzip"):
            return _cmd_unpack(args)
        if args.command == "inspect":
            return _cmd_inspect(args)
        if args.command == "simulate-camera":
            return _cmd_simulate(args)
        if args.command == "uninstall":
            return _cmd_uninstall(args)
    except Exception as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
