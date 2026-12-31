"""End-to-end tests for codebase beaming, automated capture client, FastAPI server, and unpacker."""

from __future__ import annotations

import io
import json
import socket
import threading
import time
import urllib.error
import urllib.request
import zipfile
from pathlib import Path

import cv2
import numpy as np
import pytest
import uvicorn

from light_beam.batch import (
    build_beam_plan,
    collect_source_files,
    export_beam_plan,
    export_beam_video,
)
from light_beam.capture import (
    StabilityDetector,
    bundle_snapshots_zip,
    capture_video_stream,
)
from light_beam.cli import main as cli_main
from light_beam.decoder import scan_image
from light_beam.server import create_app, generate_self_signed_tls
from light_beam.simulator import CameraSimConfig, simulate_camera_capture
from light_beam.unpacker import unpack_sources


def _make_sample_codebase(root: Path) -> dict[str, bytes]:
    """Create a realistic multi-file mini Python codebase + ignored junk directories."""
    files = {
        "demo_repo/README.md": b"# Demo Repo\nTransferred via light-beam.\n",
        "demo_repo/src/app.py": (
            b"from .utils import greet\n\n"
            b"def main() -> None:\n"
            b"    print(greet('optical-transfer'))\n\n"
            b"if __name__ == '__main__':\n"
            b"    main()\n"
        ),
        "demo_repo/src/utils.py": (
            b"def greet(name: str) -> str:\n"
            b"    return f'Hello, {name}!'\n"
        ),
        "demo_repo/config/settings.json": b'{"mode": "airgap", "retries": 3}\n',
    }
    for rel, data in files.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data)

    # Create ignored directories/files that must be skipped by default
    (root / "demo_repo" / ".git").mkdir(parents=True)
    (root / "demo_repo" / ".git" / "HEAD").write_text("ref: refs/heads/main\n")
    (root / "demo_repo" / "__pycache__").mkdir(parents=True)
    (root / "demo_repo" / "__pycache__" / "app.cpython-312.pyc").write_bytes(b"\x00\x01\x02")
    (root / "demo_repo" / "node_modules" / "pkg").mkdir(parents=True)
    (root / "demo_repo" / "node_modules" / "pkg" / "index.js").write_text("module.exports = 1;")
    return files


def _find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def test_collect_source_files_ignores_junk_dirs(tmp_path: Path) -> None:
    expected = _make_sample_codebase(tmp_path)
    specs = collect_source_files([tmp_path / "demo_repo"])
    found_paths = {s.encoded_path for s in specs}
    assert found_paths == set(expected.keys())


def test_codebase_per_file_and_archive_unpack_from_snapshot_zip(tmp_path: Path) -> None:
    expected = _make_sample_codebase(tmp_path)
    repo_dir = tmp_path / "demo_repo"

    # 1. Per-file mode: each file gets its own frames
    plan_pf = build_beam_plan([repo_dir], mode="per-file", profile_name="balanced")
    assert plan_pf.source_file_count == len(expected)
    assert plan_pf.total_frames >= len(expected)

    pf_pngs = export_beam_plan(plan_pf, tmp_path / "pf_pngs")
    pf_snaps: list[Path] = []
    for idx, png in enumerate(pf_pngs):
        jpg = tmp_path / "pf_photos" / f"shot_{idx:03d}.jpg"
        simulate_camera_capture(
            png,
            jpg,
            config=CameraSimConfig(perspective_strength=0.05, blur_sigma=0.9, seed=10 + idx),
        )
        pf_snaps.append(jpg)
    pf_zip = bundle_snapshots_zip(pf_snaps, tmp_path / "pf_snapshots.zip")

    # Unpack via CLI `unzip` alias directly from the snapshot ZIP
    pf_out = tmp_path / "pf_restored"
    assert cli_main(["unzip", str(pf_zip), "-o", str(pf_out)]) == 0
    for rel, content in expected.items():
        assert (pf_out / rel).read_bytes() == content

    # 2. Archive mode: packs all 4 files into a single compressed .lightbeam.tar.gz stream!
    plan_arc = build_beam_plan([repo_dir], mode="archive", profile_name="balanced")
    assert plan_arc.total_frames < plan_pf.total_frames
    assert plan_arc.total_frames == 1

    arc_pngs = export_beam_plan(plan_arc, tmp_path / "arc_pngs")
    arc_jpg = tmp_path / "arc_photo.jpg"
    simulate_camera_capture(
        arc_pngs[0],
        arc_jpg,
        config=CameraSimConfig(perspective_strength=0.055, blur_sigma=1.0, seed=77),
    )
    arc_out = tmp_path / "arc_restored"
    res = unpack_sources([arc_jpg], output_dir=arc_out)
    assert len(res.extracted_archive_files) == len(expected)
    for rel, content in expected.items():
        assert (arc_out / rel).read_bytes() == content


def test_stability_detector_transitions() -> None:
    det = StabilityDetector(change_threshold=10.0, stable_threshold=2.5, stable_frames=3)
    slide_a = np.full((180, 320, 3), 240, dtype=np.uint8)
    slide_a[20:160, 40:120] = 20
    slide_b = np.full((180, 320, 3), 240, dtype=np.uint8)
    slide_b[20:160, 180:290] = 15
    transition = ((slide_a.astype(np.float32) + slide_b.astype(np.float32)) / 2).astype(np.uint8)

    # Slide A settles on 3rd consecutive frame -> fires once, then stays quiet
    assert det.observe(slide_a).should_capture is False
    assert det.observe(slide_a).should_capture is False
    assert det.observe(slide_a).should_capture is True
    assert det.observe(slide_a).should_capture is False
    assert det.observe(slide_a).should_capture is False

    # Mid-transition frame -> does NOT capture
    assert det.observe(transition).should_capture is False

    # Slide B settles on 3rd consecutive frame -> fires once!
    assert det.observe(slide_b).should_capture is False
    assert det.observe(slide_b).should_capture is False
    assert det.observe(slide_b).should_capture is True
    assert det.observe(slide_b).should_capture is False


def test_airgap_automated_capture_and_unpack(tmp_path: Path) -> None:
    expected = _make_sample_codebase(tmp_path)
    plan = build_beam_plan([tmp_path / "demo_repo"], mode="archive", profile_name="balanced")
    # Also test a 2nd file in a multi-frame stream by using robust mode (multiple frames!)
    plan_multi = build_beam_plan(
        [tmp_path / "demo_repo"], mode="per-file", profile_name="balanced"
    )
    png_paths = export_beam_plan(plan_multi, tmp_path / "stream_pngs")

    # Build a synthetic camera video stream: each frame held steady for 4 camera frames
    # with simulated phone camera noise/perspective!
    video_frames: list[np.ndarray] = []
    for idx, png in enumerate(png_paths):
        base_photo = simulate_camera_capture(
            png,
            config=CameraSimConfig(
                output_width=1920,
                output_height=1280,
                perspective_strength=0.045,
                blur_sigma=0.85,
                noise_sigma=2.0,
                seed=200 + idx,
            ),
        )
        # Transition frame between slides
        if video_frames:
            blend = cv2.addWeighted(video_frames[-1], 0.5, base_photo, 0.5, 0)
            video_frames.append(blend)
        # Hold steady for 4 frames (micro sensor noise only)
        for _ in range(4):
            video_frames.append(base_photo.copy())

    class _ListFrameSource:
        def __init__(self, frames: list[np.ndarray]) -> None:
            self._frames = frames
            self._pos = 0

        def read_frame(self) -> np.ndarray | None:
            if self._pos >= len(self._frames):
                return None
            f = self._frames[self._pos]
            self._pos += 1
            return f

        def close(self) -> None:
            pass

    src = _ListFrameSource(video_frames)
    snaps_dir = tmp_path / "airgap_snaps"
    snaps_zip = tmp_path / "airgap.zip"
    restored_dir = tmp_path / "airgap_restored"

    res = capture_video_stream(
        source=src,
        output_dir=snaps_dir,
        detector=StabilityDetector(change_threshold=5.0, stable_threshold=2.0, stable_frames=3),
        workers=2,
        max_passes=3,
        stop_when_complete=False,  # Let stream finish all 4 files
        zip_path=snaps_zip,
        unpack_dir=restored_dir,
    )
    assert len(res.snapshot_paths) == len(png_paths)
    assert snaps_zip.is_file()
    assert res.unpack_result is not None
    for rel, content in expected.items():
        assert (restored_dir / rel).read_bytes() == content


def test_live_sender_server_stream_capture_and_web_unpacker(tmp_path: Path) -> None:
    """Full end-to-end test: live FastAPI Sender -> Air-Gap Video Stream Capture -> Web /api/unpack."""
    expected = _make_sample_codebase(tmp_path)
    plan = build_beam_plan([tmp_path / "demo_repo"], mode="per-file", profile_name="balanced")
    app = create_app(plan, interval_ms=5000, loop=True, autoplay=False)

    port = _find_free_port()
    config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error")
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()

    base_url = f"http://127.0.0.1:{port}"
    # Wait until live server accepts connections
    for _ in range(50):
        try:
            with urllib.request.urlopen(f"{base_url}/api/state", timeout=1.0) as r:
                if r.status == 200:
                    break
        except Exception:
            time.sleep(0.05)
    else:
        pytest.fail("Sender server failed to start in time")

    try:
        # Verify HTML pages and PWA assets load cleanly
        for route in ("/", "/capture", "/unpack", "/manifest.webmanifest", "/sw.js", "/icon.svg", "/wasm/spool_worker.js"):
            with urllib.request.urlopen(f"{base_url}{route}", timeout=3.0) as r:
                assert r.status == 200
                body_text = r.read().decode("utf-8")
                assert len(body_text) > 50

        # Verify removed synced/SSE endpoints are gone (404)
        for removed_route in ("/api/control", "/api/events"):
            try:
                urllib.request.urlopen(f"{base_url}{removed_route}", timeout=2.0)
                pytest.fail(f"Removed endpoint {removed_route} should not exist")
            except urllib.error.HTTPError as exc:
                assert exc.code in (404, 405)

        # Simulated phone camera capturing frames served by the live Sender Server via air-gap stream
        with urllib.request.urlopen(f"{base_url}/api/manifest", timeout=3.0) as r:
            manifest = json.loads(r.read().decode("utf-8"))
        total_frames = int(manifest["total_frames"])

        sim_frames: list[np.ndarray] = []
        for idx in range(total_frames):
            with urllib.request.urlopen(f"{base_url}/api/frame/{idx}.png", timeout=5.0) as r:
                png_bytes = r.read()
            tmp_png = tmp_path / f"displayed_{idx}.png"
            tmp_png.write_bytes(png_bytes)
            photo = simulate_camera_capture(
                tmp_png,
                config=CameraSimConfig(
                    output_width=2200,
                    output_height=1450,
                    perspective_strength=0.055,
                    blur_sigma=0.95,
                    moire_amplitude=14.0,
                    jpeg_quality=78,
                    seed=500 + idx,
                ),
            )
            for _ in range(3):
                sim_frames.append(photo.copy())

        class _LiveMonitorStream:
            def __init__(self, frames: list[np.ndarray]) -> None:
                self._frames = frames
                self._pos = 0

            def read_frame(self) -> np.ndarray | None:
                if self._pos >= len(self._frames):
                    return None
                f = self._frames[self._pos]
                self._pos += 1
                return f

            def close(self) -> None:
                pass

        snaps_dir = tmp_path / "stream_snaps"
        snaps_zip = tmp_path / "stream_snapshots.zip"
        cap_res = capture_video_stream(
            source=_LiveMonitorStream(sim_frames),
            output_dir=snaps_dir,
            detector=StabilityDetector(change_threshold=5.0, stable_threshold=2.0, stable_frames=2),
            workers=2,
            max_passes=3,
            zip_path=snaps_zip,
        )
        assert cap_res.verified_frames >= plan.source_frame_count
        assert snaps_zip.is_file()

        # Upload captured snapshot ZIP to the Web Unpacker endpoint POST /api/unpack
        boundary = "----LightBeamTestBoundary7MA4YWxkTrZu0gW"
        zip_bytes = snaps_zip.read_bytes()
        body = (
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="files"; filename="stream_snapshots.zip"\r\n'
            f"Content-Type: application/zip\r\n\r\n"
        ).encode("utf-8") + zip_bytes + f"\r\n--{boundary}--\r\n".encode("utf-8")

        req = urllib.request.Request(
            f"{base_url}/api/unpack",
            data=body,
            headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=30.0) as resp:
            assert resp.status == 200
            unpack_json = json.loads(resp.read().decode("utf-8"))

        assert unpack_json["scanned_count"] >= plan.source_frame_count
        assert len(unpack_json["restored_files"]) == len(expected)
        assert all(t["complete"] for t in unpack_json["transfers"])
        dl_url = unpack_json["download_zip_url"]
        assert dl_url

        # Download the unzipped codebase archive and verify EVERY file byte-for-byte!
        with urllib.request.urlopen(f"{base_url}{dl_url}", timeout=10.0) as resp:
            restored_zip_bytes = resp.read()

        with zipfile.ZipFile(io.BytesIO(restored_zip_bytes), "r") as zf:
            names = set(zf.namelist())
            assert names == set(expected.keys())
            for rel, content in expected.items():
                assert zf.read(rel) == content
    finally:
        server.should_exit = True
        thread.join(timeout=5.0)


def test_generate_self_signed_tls(tmp_path: Path) -> None:
    cert_path, key_path = generate_self_signed_tls(tmp_path / "tls")
    assert cert_path.is_file()
    assert key_path.is_file()
    assert b"BEGIN CERTIFICATE" in cert_path.read_bytes()
    assert b"BEGIN RSA PRIVATE KEY" in key_path.read_bytes()


def test_gitignore_excluded_automatically_in_git_repo(tmp_path: Path) -> None:
    repo = tmp_path / "my_git_repo"
    (repo / ".git" / "info").mkdir(parents=True)
    (repo / ".git" / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
    (repo / ".git" / "info" / "exclude").write_text("scratch.out\n", encoding="utf-8")
    (repo / ".gitignore").write_text(
        "\n".join(
            [
                "# Ignore logs except keep.log",
                "*.log",
                "!keep.log",
                "secrets/",
                "/root_only.txt",
                "**/generated/*.tmp",
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    files_to_create = {
        "main.py": "print('ok')\n",
        "debug.log": "ignore me\n",
        "keep.log": "keep me\n",
        "root_only.txt": "ignored at root\n",
        "scratch.out": "ignored by info/exclude\n",
        "secrets/key.pem": "top secret\n",
        "sub/root_only.txt": "kept in subdir\n",
        "sub/app.py": "x = 1\n",
        "sub/debug.log": "ignore me too\n",
        "sub/.gitignore": "*.bak\n",
        "sub/old.bak": "ignored by nested gitignore\n",
        "sub/generated/cache.tmp": "ignored by doublestar\n",
        "sub/generated/keep.py": "y = 2\n",
    }
    for rel, content in files_to_create.items():
        p = repo / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content, encoding="utf-8")

    # 1. Default collection on git repo excludes all .gitignore & info/exclude matches
    specs = collect_source_files([repo])
    found = {s.encoded_path for s in specs}
    assert found == {
        "my_git_repo/.gitignore",
        "my_git_repo/main.py",
        "my_git_repo/keep.log",
        "my_git_repo/sub/.gitignore",
        "my_git_repo/sub/root_only.txt",
        "my_git_repo/sub/app.py",
        "my_git_repo/sub/generated/keep.py",
    }

    # 2. Walking a subdirectory inside a git repo still detects parent .git and applies rules
    sub_specs = collect_source_files([repo / "sub"])
    sub_found = {s.encoded_path for s in sub_specs}
    assert sub_found == {
        "sub/.gitignore",
        "sub/root_only.txt",
        "sub/app.py",
        "sub/generated/keep.py",
    }

    # 3. Opting out via use_gitignore=False includes the ignored files
    all_specs = collect_source_files([repo], use_gitignore=False)
    all_found = {s.encoded_path for s in all_specs}
    assert "my_git_repo/debug.log" in all_found
    assert "my_git_repo/secrets/key.pem" in all_found
    assert "my_git_repo/sub/old.bak" in all_found

    # 4. Non-git directory with a .gitignore file must NOT apply .gitignore by default
    non_git = tmp_path / "plain_dir"
    non_git.mkdir()
    (non_git / ".gitignore").write_text("*.log\n", encoding="utf-8")
    (non_git / "app.log").write_text("plain dir log\n", encoding="utf-8")
    (non_git / "index.py").write_text("print(1)\n", encoding="utf-8")
    plain_found = {s.encoded_path for s in collect_source_files([non_git])}
    assert "plain_dir/app.log" in plain_found


def test_whole_set_numbering_midway_start_loop_and_missed_frame_recovery(
    tmp_path: Path,
) -> None:
    expected = _make_sample_codebase(tmp_path)
    # Add a slightly larger file so the multi-file codebase spans >= 5 total set frames
    big_rel = "demo_repo/src/bulk.py"
    big_data = "".join(
        f"VALUE_{i:03d} = '{(i * 2654435761) & 0xFFFFFFFF:08x}_payload_{i}'\n"
        for i in range(260)
    ).encode("utf-8")
    big_path = tmp_path / big_rel
    big_path.write_bytes(big_data)
    expected[big_rel] = big_data

    plan = build_beam_plan(
        [tmp_path / "demo_repo"],
        mode="per-file",
        profile_name="balanced",
        repair_ratio=0.0,
    )
    assert plan.total_frames >= 5
    png_paths = export_beam_plan(plan, tmp_path / "set_pngs")
    assert len(png_paths) == plan.total_frames

    # Every generated image must encode the same batch_id, sequential 0..M-1 index, and total M
    seen_batch_ids: set[int] = set()
    for expected_set_idx, png in enumerate(png_paths):
        rep = scan_image(png)
        assert len(rep.frames_reconstructed) == 1
        fb = next(iter(rep.frames_reconstructed.values()))
        seen_batch_ids.add(fb.metadata.batch_id)
        assert fb.metadata.batch_frame_index == expected_set_idx
        assert fb.metadata.batch_total_frames == plan.total_frames
    assert len(seen_batch_ids) == 1
    assert next(iter(seen_batch_ids)) == plan.batch_id

    # Partial unpack of only 2 frames must report incomplete set + exact missing set numbers
    partial_out = tmp_path / "partial_out"
    partial_res = unpack_sources([png_paths[0], png_paths[2]], output_dir=partial_out)
    assert len(partial_res.batches) == 1
    assert partial_res.batches[0].complete is False
    assert partial_res.batches[0].captured_frames == [0, 2]
    assert partial_res.batches[0].missing_frames == [
        i for i in range(plan.total_frames) if i not in (0, 2)
    ]
    assert cli_main(["unpack", str(png_paths[0]), "-o", str(tmp_path / "partial_cli")]) == 2

    # Simulate an air-gap camera that:
    #   1) Starts MIDWAY through playback (at frame index 2)
    #   2) Misses frame index 3 on pass 1 (dropped / unreadable)
    #   3) Loops back to 0, 1, 2 (duplicate), picks up missed 3 on pass 2, then has extra trailing frames
    rendered_frames = [cv2.imread(str(p)) for p in png_paths]
    total = len(rendered_frames)
    pass1_indices = [i for i in range(2, total) if i != 3] + [0, 1]
    pass2_indices = [2, 3, 4 % total, 0]  # client must stop right after picking up frame 3!
    playback_order = pass1_indices + pass2_indices

    video_frames: list[np.ndarray] = []
    for idx in playback_order:
        img = rendered_frames[idx]
        assert img is not None
        if video_frames:
            video_frames.append(cv2.addWeighted(video_frames[-1], 0.5, img, 0.5, 0))
        for _ in range(4):
            video_frames.append(img.copy())

    class _LoopingFrameSource:
        def __init__(self, frames: list[np.ndarray]) -> None:
            self._frames = frames
            self._pos = 0

        def read_frame(self) -> np.ndarray | None:
            if self._pos >= len(self._frames):
                return None
            f = self._frames[self._pos]
            self._pos += 1
            return f

        def close(self) -> None:
            pass

    src = _LoopingFrameSource(video_frames)
    restored_dir = tmp_path / "midway_restored"
    cap_res = capture_video_stream(
        source=src,
        output_dir=tmp_path / "midway_snaps",
        detector=StabilityDetector(change_threshold=5.0, stable_threshold=2.0, stable_frames=3),
        workers=1,
        max_passes=2,
        stop_when_complete=True,
        unpack_dir=restored_dir,
    )

    assert cap_res.expected_frames == plan.total_frames
    assert cap_res.verified_frames == plan.total_frames
    # Saved only useful unique frames (stops early once missed frame 3 is recovered on pass 2)
    assert len(cap_res.snapshot_paths) == plan.total_frames
    assert cap_res.unpack_result is not None
    assert cap_res.unpack_result.is_complete is True
    for rel, content in expected.items():
        assert (restored_dir / rel).read_bytes() == content


def test_parallel_prerender_temp_store_and_high_fps_server_api(tmp_path: Path) -> None:
    _make_sample_codebase(tmp_path)
    plan = build_beam_plan([tmp_path / "demo_repo"], mode="per-file", profile_name="balanced")
    cache_dir = plan.prerender_all(workers=2)
    try:
        st = plan.render_status()
        assert st["ready"] is True
        assert st["rendered"] == plan.total_frames
        assert st["total"] == plan.total_frames
        assert st["disk_cached"] is True
        for i in range(plan.total_frames):
            assert (cache_dir / f"frame_{i:06d}.png").is_file()

        app = create_app(plan, interval_ms=100, loop=True, autoplay=True)
        port = _find_free_port()
        server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error"))
        thread = threading.Thread(target=server.run, daemon=True)
        thread.start()
        base_url = f"http://127.0.0.1:{port}"
        for _ in range(50):
            try:
                with urllib.request.urlopen(f"{base_url}/api/render-status", timeout=1.0) as r:
                    if r.status == 200:
                        break
            except Exception:
                time.sleep(0.05)
        try:
            with urllib.request.urlopen(f"{base_url}/api/render-status", timeout=3.0) as r:
                rs = json.loads(r.read().decode("utf-8"))
                assert rs["ready"] is True
                assert rs["rendered"] == plan.total_frames

            with urllib.request.urlopen(f"{base_url}/api/manifest", timeout=3.0) as r:
                mf = json.loads(r.read().decode("utf-8"))
                assert mf["state"]["interval_ms"] == 100
                assert mf["render_status"]["ready"] is True

            with urllib.request.urlopen(f"{base_url}/", timeout=3.0) as r:
                html = r.read().decode("utf-8")
                assert "beam-canvas" in html
                assert "createImageBitmap" in html
                assert "requestAnimationFrame" in html

            with urllib.request.urlopen(f"{base_url}/api/frame/0.png", timeout=3.0) as r:
                png_bytes = r.read()
                assert png_bytes == (cache_dir / "frame_000000.png").read_bytes()
        finally:
            server.should_exit = True
            thread.join(timeout=5.0)
    finally:
        plan.close()
    assert not cache_dir.exists()


def test_capture_video_stream_skipped_frames_and_glare_erasure_recovery(tmp_path: Path) -> None:
    expected = _make_sample_codebase(tmp_path)
    big_rel = "demo_repo/src/stream_bulk.py"
    big_data = "".join(
        f"ITEM_{i:03d} = '{(i * 11400714819323198485) & 0xFFFFFFFF:08x}_stream_{i}'\n"
        for i in range(220)
    ).encode("utf-8")
    (tmp_path / big_rel).write_bytes(big_data)
    expected[big_rel] = big_data

    plan = build_beam_plan(
        [tmp_path / "demo_repo"],
        mode="per-file",
        profile_name="balanced",
        repair_ratio=0.0,
    )
    assert plan.total_frames >= 5
    png_paths = export_beam_plan(plan, tmp_path / "stream_src_pngs")
    rendered = [cv2.imread(str(p)) for p in png_paths]
    assert all(img is not None for img in rendered)

    # Obliterate 1 full QR tile on frame 0 to verify Reed-Solomon erasure recovery in stream mode
    glared_frame0 = rendered[0].copy()
    x0, y0, x1, y1 = plan.geometry.tiles[0].outer_box
    cv2.rectangle(glared_frame0, (x0, y0), (x1, y1), (255, 255, 255), thickness=-1)

    total = len(rendered)
    # Start midway at index 2, skip index 3 on pass 1, loop back with glared frame 0, pick up index 3 on pass 2
    order = [i for i in range(2, total) if i != 3] + [0, 1, 2, 3, 4 % total]
    video_frames: list[np.ndarray] = []
    for idx in order:
        img = glared_frame0 if idx == 0 else rendered[idx]
        if video_frames:
            # Torn/blended mid-transition frame (must be skipped or safely rejected)
            video_frames.append(cv2.addWeighted(video_frames[-1], 0.5, img, 0.5, 0))
        for _ in range(3):
            video_frames.append(img.copy())

    class _StreamSource:
        def __init__(self, frames: list[np.ndarray]) -> None:
            self._frames = frames
            self._pos = 0

        def read_frame(self) -> np.ndarray | None:
            if self._pos >= len(self._frames):
                return None
            f = self._frames[self._pos]
            self._pos += 1
            return f

        def close(self) -> None:
            pass

    restored_dir = tmp_path / "stream_restored"
    cap_res = capture_video_stream(
        source=_StreamSource(video_frames),
        output_dir=None,
        stable_frames=2,
        workers=4,
        max_passes=2,
        stop_when_complete=True,
        save_snapshots=False,
        unpack_dir=restored_dir,
    )
    assert cap_res.mode == "stream"
    assert cap_res.expected_frames == plan.total_frames
    assert cap_res.verified_frames == plan.total_frames
    assert cap_res.unpack_result is not None
    assert cap_res.unpack_result.is_complete is True
    for rel, content in expected.items():
        assert (restored_dir / rel).read_bytes() == content


def test_unpack_recorded_video_file_midway_loop(tmp_path: Path) -> None:
    expected = _make_sample_codebase(tmp_path)
    plan = build_beam_plan([tmp_path / "demo_repo"], mode="per-file", profile_name="balanced")
    png_paths = export_beam_plan(plan, tmp_path / "vid_pngs")
    rendered = [cv2.imread(str(p)) for p in png_paths]
    assert all(img is not None for img in rendered)

    h, w = rendered[0].shape[:2]
    video_path = tmp_path / "capture_loop.avi"
    fourcc = cv2.VideoWriter_fourcc(*"MJPG")
    writer = cv2.VideoWriter(str(video_path), fourcc, 30.0, (w, h))
    assert writer.isOpened()

    total = len(rendered)
    # Start midway (index 2), skip index 1 on pass 1, loop to pick up index 1 on pass 2
    seq = [2, 3 % total, 0, 2, 1, 0]
    prev_img = None
    for idx in seq:
        img = rendered[idx]
        if prev_img is not None:
            writer.write(cv2.addWeighted(prev_img, 0.5, img, 0.5, 0))
        for _ in range(3):
            writer.write(img)
        prev_img = img
    writer.release()

    out_dir = tmp_path / "vid_restored"
    res = unpack_sources([video_path], output_dir=out_dir, workers=4)
    assert res.is_complete is True
    assert len(res.batches) == 1
    assert res.batches[0].complete is True
    for rel, content in expected.items():
        assert (out_dir / rel).read_bytes() == content


def test_export_beam_video_cli_and_opencv_fallback_roundtrip(tmp_path: Path) -> None:
    expected = _make_sample_codebase(tmp_path)
    repo_dir = tmp_path / "demo_repo"

    # 1. CLI --video export (uses ffmpeg H.264 CRF 12 when available, else OpenCV) in dense mode
    mp4_path = tmp_path / "codebase_beam.mp4"
    assert (
        cli_main(
            [
                "encode",
                str(repo_dir),
                "--mode",
                "per-file",
                "--profile",
                "dense",
                "--video",
                str(mp4_path),
                "--fps",
                "8",
                "--loops",
                "2",
                "--render-workers",
                "2",
            ]
        )
        == 0
    )
    assert mp4_path.is_file() and mp4_path.stat().st_size > 1000

    restored_mp4 = tmp_path / "restored_from_mp4"
    assert cli_main(["unpack", str(mp4_path), "-o", str(restored_mp4)]) == 0
    for rel, content in expected.items():
        assert (restored_mp4 / rel).read_bytes() == content

    # 2. Explicit OpenCV fallback paths (multi-frame per-file .mp4 + archive .avi)
    pf_plan = build_beam_plan([repo_dir], mode="per-file", profile_name="balanced")
    ocv_mp4_path = tmp_path / "per_file_opencv.mp4"
    ocv_mp4_res = export_beam_video(
        pf_plan,
        ocv_mp4_path,
        fps=8.0,
        loops=1,
        workers=2,
        prefer_ffmpeg=False,
    )
    assert ocv_mp4_res.output_path == ocv_mp4_path
    assert ocv_mp4_res.encoder.startswith("opencv-")
    restored_ocv_mp4 = tmp_path / "restored_from_ocv_mp4"
    res_mp4 = unpack_sources([ocv_mp4_path], output_dir=restored_ocv_mp4, workers=2)
    assert res_mp4.is_complete is True
    for rel, content in expected.items():
        assert (restored_ocv_mp4 / rel).read_bytes() == content

    plan = build_beam_plan([repo_dir], mode="archive", profile_name="balanced")
    avi_path = tmp_path / "archive_beam.avi"
    vres = export_beam_video(
        plan,
        avi_path,
        fps=5.0,
        loops=2,
        workers=2,
        prefer_ffmpeg=False,
    )
    assert vres.output_path == avi_path
    assert vres.encoder == "opencv-mjpg"
    assert vres.total_unique_frames == plan.total_frames
    assert vres.loops == 2
    assert avi_path.is_file()

    restored_avi = tmp_path / "restored_from_avi"
    res = unpack_sources([avi_path], output_dir=restored_avi, workers=2)
    assert res.is_complete is True
    for rel, content in expected.items():
        assert (restored_avi / rel).read_bytes() == content


def test_interframe_systematic_repair_recovers_dropped_frames_single_pass(
    tmp_path: Path,
) -> None:
    expected = _make_sample_codebase(tmp_path)
    # Add 2 multi-frame files so we get >= 8 source frames across >= 2 stripes (stripe_size=4)
    for idx in range(2):
        rel = f"demo_repo/src/mod_{idx}.py"
        data = "".join(
            f"CONST_{idx}_{i:03d} = '{(i * (idx + 7) * 2654435761) & 0xFFFFFFFF:08x}_data'\n"
            for i in range(180)
        ).encode("utf-8")
        (tmp_path / rel).write_bytes(data)
        expected[rel] = data

    plan = build_beam_plan(
        [tmp_path / "demo_repo"],
        mode="per-file",
        profile_name="balanced",
        repair_ratio=0.5,
        stripe_size=4,
    )
    assert plan.source_frame_count >= 7
    assert plan.repair_frame_count >= 3
    assert plan.total_frames == plan.source_frame_count + plan.repair_frame_count

    png_paths = export_beam_plan(plan, tmp_path / "repair_pngs")
    source_pngs = png_paths[: plan.source_frame_count]
    repair_pngs = png_paths[plan.source_frame_count :]

    # Drop 1 source frame from Stripe 0 (index 0 — an entire file!) and 1 from Stripe 1 (index 5)
    dropped_indices = {0, 5}
    received_pngs = [
        p for i, p in enumerate(source_pngs) if i not in dropped_indices
    ] + repair_pngs

    out_dir = tmp_path / "repaired_out"
    res = unpack_sources(received_pngs, output_dir=out_dir, workers=4)
    assert res.is_complete is True
    assert len(res.batches) == 1
    assert res.batches[0].complete is True
    assert res.batches[0].recovered_via_repair == len(dropped_indices)
    assert res.batches[0].repair_frames_received >= 2
    for rel, content in expected.items():
        assert (out_dir / rel).read_bytes() == content

    # Also verify capture_video_stream completes in a SINGLE PASS with zero loops when frames drop!
    rendered = [cv2.imread(str(p)) for p in received_pngs]
    video_frames: list[np.ndarray] = []
    for img in rendered:
        assert img is not None
        if video_frames:
            video_frames.append(cv2.addWeighted(video_frames[-1], 0.5, img, 0.5, 0))
        for _ in range(3):
            video_frames.append(img.copy())

    class _SinglePassSource:
        def __init__(self, frames: list[np.ndarray]) -> None:
            self._frames = frames
            self._pos = 0

        def read_frame(self) -> np.ndarray | None:
            if self._pos >= len(self._frames):
                return None
            f = self._frames[self._pos]
            self._pos += 1
            return f

        def close(self) -> None:
            pass

    stream_out = tmp_path / "single_pass_stream_out"
    cap_res = capture_video_stream(
        source=_SinglePassSource(video_frames),
        output_dir=None,
        stable_frames=2,
        workers=4,
        stop_when_complete=True,
        save_snapshots=False,
        unpack_dir=stream_out,
    )
    assert cap_res.expected_frames == plan.source_frame_count
    assert cap_res.verified_frames == plan.source_frame_count
    assert cap_res.unpack_result is not None
    assert cap_res.unpack_result.is_complete is True
    for rel, content in expected.items():
        assert (stream_out / rel).read_bytes() == content


def test_wasm_assets_and_js_decoder_core_end_to_end(tmp_path: Path) -> None:
    import shutil
    import subprocess

    expected = _make_sample_codebase(tmp_path)
    plan = build_beam_plan(
        [tmp_path / "demo_repo"],
        mode="per-file",
        profile_name="balanced",
        repair_ratio=0.5,
        stripe_size=4,
    )
    assert plan.source_frame_count == len(expected)
    assert plan.repair_frame_count >= 1

    # 1. Verify server serves offline WASM assets & service worker caches them
    app = create_app(plan, interval_ms=200, loop=True, autoplay=False)
    port = _find_free_port()
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    base_url = f"http://127.0.0.1:{port}"
    for _ in range(50):
        try:
            with urllib.request.urlopen(f"{base_url}/api/state", timeout=1.0) as r:
                if r.status == 200:
                    break
        except Exception:
            time.sleep(0.05)
    try:
        for asset, expected_ct in (
            ("/wasm/decoder_core.js", "javascript"),
            ("/wasm/wasm_worker.js", "javascript"),
            ("/wasm/zxing_reader.js", "javascript"),
            ("/wasm/zxing_reader.wasm", "wasm"),
        ):
            with urllib.request.urlopen(f"{base_url}{asset}", timeout=5.0) as r:
                assert r.status == 200
                assert expected_ct in r.headers.get("Content-Type", "")
                assert len(r.read()) > 500
        with urllib.request.urlopen(f"{base_url}/sw.js", timeout=3.0) as r:
            sw = r.read().decode("utf-8")
            assert "/wasm/zxing_reader.wasm" in sw
            assert "/wasm/decoder_core.js" in sw
        with urllib.request.urlopen(f"{base_url}/capture", timeout=3.0) as r:
            cap_html = r.read().decode("utf-8")
            assert "/wasm/decoder_core.js" in cap_html
            assert "LightBeamLiveSession" in cap_html
    finally:
        server.should_exit = True
        thread.join(timeout=5.0)

    # 2. Run actual bundled zxing_reader.wasm + decoder_core.js in Node.js against real PNGs
    #    with BOTH an intra-frame glared tile AND a dropped source frame repaired via LBR1!
    node_bin = shutil.which("node")
    if node_bin is None:
        return

    png_paths = export_beam_plan(plan, tmp_path / "wasm_pngs")
    # Obliterate 1 full QR tile on frame 1 (intra-frame RS test inside JS!)
    glared_path = tmp_path / "wasm_glared_1.png"
    img1 = cv2.imread(str(png_paths[1]), cv2.IMREAD_COLOR)
    assert img1 is not None
    x0, y0, x1, y1 = plan.geometry.tiles[2].outer_box
    cv2.rectangle(img1, (x0, y0), (x1, y1), (255, 255, 255), thickness=-1)
    cv2.imwrite(str(glared_path), img1)

    # Drop source frame 0 completely; supply [glared frame 1, frame 2, frame 3, repair frame 0]
    js_inputs = [
        str(glared_path),
        str(png_paths[2]),
        str(png_paths[3]),
        str(png_paths[4]),  # LBR1 repair frame!
    ]
    static_dir = Path(__file__).resolve().parents[1] / "src" / "light_beam" / "static"
    verify_js = tmp_path / "verify_wasm.js"
    verify_js.write_text(
        f"""
const fs = require("fs");
const vm = require("vm");
const core = require({json.dumps(str(static_dir / "decoder_core.js"))});

// Load IIFE zxing_reader.js into global context (mirrors browser/worker)
const zxingCode = fs.readFileSync({json.dumps(str(static_dir / "zxing_reader.js"))}, "utf8");
vm.runInThisContext(zxingCode);

async function main() {{
  const wasmBin = fs.readFileSync({json.dumps(str(static_dir / "zxing_reader.wasm"))});
  await ZXingWASM.prepareZXingModule({{
    overrides: {{ wasmBinary: wasmBin }},
    fireImmediately: true,
  }});

  const session = new core.LightBeamLiveSession();
  const files = {json.dumps(js_inputs)};
  for (const fp of files) {{
    const bytes = new Uint8Array(fs.readFileSync(fp));
    const results = await ZXingWASM.readBarcodes(bytes, {{
      formats: ["QRCode"],
      tryHarder: true,
      tryRotate: true,
      tryDownscale: true,
      binarizer: "LocalAverage",
    }});
    const texts = results.map((r) => r.text).filter(Boolean);
    session.ingestQrTexts(texts);
  }}

  const summary = session.getSummary();
  if (!summary.isComplete) {{
    throw new Error("Expected complete set, got: " + JSON.stringify(summary));
  }}
  if (summary.recoveredViaRepair !== 1) {{
    throw new Error("Expected 1 frame recovered via LBR1 repair, got: " + summary.recoveredViaRepair);
  }}
  const assembled = await session.assembleFiles();
  const outMap = {{}};
  for (const f of assembled) {{
    outMap[f.path] = Buffer.from(f.data).toString("base64");
  }}
  process.stdout.write(JSON.stringify({{ summary, files: outMap }}));
}}
main().catch((err) => {{ console.error(err); process.exit(1); }});
""",
        encoding="utf-8",
    )

    proc = subprocess.run(
        [node_bin, str(verify_js)],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert proc.returncode == 0, f"Node WASM test failed:\nSTDOUT: {proc.stdout}\nSTDERR: {proc.stderr}"
    payload = json.loads(proc.stdout)
    assert payload["summary"]["isComplete"] is True
    assert payload["summary"]["recoveredViaRepair"] == 1
    import base64

    decoded_map = {k: base64.b64decode(v) for k, v in payload["files"].items()}
    assert decoded_map == expected


def test_dynamic_studio_server_load_unload_network_qr_and_video_export(
    tmp_path: Path,
) -> None:
    import urllib.error
    import zxingcpp

    expected = _make_sample_codebase(tmp_path)
    repo_dir = tmp_path / "demo_repo"

    # Start server with NO initial beam (Studio / Desktop mode)
    app = create_app(None)
    port = _find_free_port()
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    base_url = f"http://127.0.0.1:{port}"

    for _ in range(50):
        try:
            with urllib.request.urlopen(f"{base_url}/api/state", timeout=1.0) as r:
                if r.status == 200:
                    break
        except Exception:
            time.sleep(0.05)

    def _post_json(path: str, body: dict) -> tuple[int, dict]:
        req = urllib.request.Request(
            f"{base_url}{path}",
            data=json.dumps(body).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=60.0) as r:
                return r.status, json.loads(r.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read().decode("utf-8"))

    try:
        # 1. Empty state serves Unified Studio UI and valid LAN pairing QR
        with urllib.request.urlopen(f"{base_url}/", timeout=3.0) as r:
            studio_html = r.read().decode("utf-8")
            assert "LIGHT-BEAM STUDIO" in studio_html
            assert "start-beam-btn" in studio_html

        with urllib.request.urlopen(f"{base_url}/api/network-info", timeout=3.0) as r:
            net = json.loads(r.read().decode("utf-8"))
            assert net["has_beam"] is False
            assert net["capture_url"].endswith("/capture")

        with urllib.request.urlopen(f"{base_url}/api/pairing-qr.png", timeout=3.0) as r:
            qr_bytes = r.read()
            assert qr_bytes.startswith(b"\x89PNG")
            qr_arr = cv2.imdecode(np.frombuffer(qr_bytes, dtype=np.uint8), cv2.IMREAD_GRAYSCALE)
            barcodes = zxingcpp.read_barcodes(qr_arr)
            assert any(b.text == net["capture_url"] for b in barcodes)

        # 2. Invalid path returns clean 400
        bad_code, _bad_body = _post_json("/api/beam/load", {"inputs": [str(tmp_path / "missing")]})
        assert bad_code == 400

        # 3. Dynamically load project in per-file mode with parallel prerendering
        code, loaded = _post_json(
            "/api/beam/load",
            {
                "inputs": [str(repo_dir)],
                "mode": "per-file",
                "profile": "balanced",
                "interval_ms": 150,
                "autoplay": True,
                "repair_ratio": 0.25,
                "prerender": True,
                "render_workers": 2,
            },
        )
        assert code == 200
        assert loaded["state"]["has_beam"] is True
        assert loaded["state"]["interval_ms"] == 150
        first_batch_id = loaded["batch_id"]

        # Wait for background prerender to finish
        for _ in range(100):
            with urllib.request.urlopen(f"{base_url}/api/render-status", timeout=3.0) as r:
                rs = json.loads(r.read().decode("utf-8"))
                if rs["ready"]:
                    break
            time.sleep(0.05)
        assert rs["ready"] is True
        assert rs["disk_cached"] is True

        # Root now renders fullscreen player while /?studio=1 keeps Studio accessible
        with urllib.request.urlopen(f"{base_url}/", timeout=3.0) as r:
            assert "beam-canvas" in r.read().decode("utf-8")
        with urllib.request.urlopen(f"{base_url}/?studio=1", timeout=3.0) as r:
            assert "LIGHT-BEAM STUDIO" in r.read().decode("utf-8")

        # 4. Export active beam directly to .mp4 via /api/beam/export-video and verify round-trip
        mp4_out = tmp_path / "studio_export.mp4"
        exp_code, exp_res = _post_json(
            "/api/beam/export-video",
            {"output_path": str(mp4_out), "fps": 8.0, "loops": 2, "workers": 2},
        )
        assert exp_code == 200
        assert mp4_out.is_file() and exp_res["file_size"] > 1000
        restored = tmp_path / "studio_mp4_restored"
        unp = unpack_sources([mp4_out], output_dir=restored, workers=2)
        assert unp.is_complete is True
        for rel, content in expected.items():
            assert (restored / rel).read_bytes() == content

        # 5. Hot-swap to archive mode & confirm batch_id updates cleanly
        code2, loaded2 = _post_json(
            "/api/beam/load",
            {
                "inputs": [str(repo_dir)],
                "mode": "archive",
                "profile": "balanced",
                "prerender": False,
            },
        )
        assert code2 == 200
        assert loaded2["mode"] == "archive"
        assert loaded2["batch_id"] != first_batch_id

        # 6. Unload returns server cleanly to Studio mode
        u_code, u_res = _post_json("/api/beam/unload", {})
        assert u_code == 200
        assert u_res["loaded"] is False
        assert u_res["state"]["has_beam"] is False
        with urllib.request.urlopen(f"{base_url}/", timeout=3.0) as r:
            assert "LIGHT-BEAM STUDIO" in r.read().decode("utf-8")
    finally:
        server.should_exit = True
        thread.join(timeout=5.0)


def test_desktop_embedded_server_and_api_bridge(tmp_path: Path) -> None:
    from light_beam.desktop import (
        _DesktopApi,
        _DisplayWakeLock,
        _EmbeddedServer,
        _resolve_listen_port,
    )

    # 1. Free port fallback when preferred port is already occupied
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as occupied:
        occupied.bind(("127.0.0.1", 0))
        busy_port = int(occupied.getsockname()[1])
        fallback = _resolve_listen_port("127.0.0.1", busy_port)
        assert fallback != busy_port and fallback > 0

    # 2. _DesktopApi bridge + fake window + wake-lock lifecycle
    class _FakeWindow:
        def __init__(self) -> None:
            self.fs_calls = 0
            self.dialogs: list[object] = []

        def create_file_dialog(self, kind, **kwargs):
            self.dialogs.append((kind, kwargs))
            if kwargs.get("save_filename"):
                return str(tmp_path / "out.mp4")
            if kwargs.get("allow_multiple"):
                return [str(tmp_path / "a.py"), str(tmp_path / "b.py")]
            return [str(tmp_path)]

        def toggle_fullscreen(self) -> None:
            self.fs_calls += 1

    wl = _DisplayWakeLock()
    api = _DesktopApi(wake_lock=wl)
    win = _FakeWindow()
    api.attach_window(win)

    assert api.pick_folder() == str(tmp_path)
    assert api.pick_files() == [str(tmp_path / "a.py"), str(tmp_path / "b.py")]
    assert api.pick_save_video() == str(tmp_path / "out.mp4")
    assert api.toggle_fullscreen() is True
    assert api.toggle_fullscreen() is False
    assert win.fs_calls == 2
    api.set_keep_awake(True)
    api.set_keep_awake(False)
    assert wl.active is False

    # 3. Embedded background server defaults to HTTPS for LAN pairing + loopback HTTP for WebView
    import ssl

    srv = _EmbeddedServer(host="127.0.0.1", port=_find_free_port())
    assert srv.use_https is True
    assert srv.scheme == "https"
    assert srv.local_url.startswith("http://127.0.0.1:")
    assert srv.lan_url.startswith("https://")
    srv.start(timeout_seconds=10.0)
    try:
        # Native WebView loads loopback HTTP with zero TLS interstitial
        with urllib.request.urlopen(srv.local_url, timeout=3.0) as r:
            assert r.status == 200
            assert "LIGHT-BEAM STUDIO" in r.read().decode("utf-8")
        # Pairing info advertises the HTTPS LAN URL so phone browsers allow camera access
        with urllib.request.urlopen(f"{srv.local_url}api/network-info", timeout=3.0) as r:
            info = json.loads(r.read().decode("utf-8"))
            assert info["scheme"] == "https"
            assert info["port"] == srv.port
            assert info["capture_url"].startswith("https://")
            assert info["has_beam"] is False
        # Primary LAN HTTPS listener serves the exact same app over TLS
        tls_ctx = ssl._create_unverified_context()
        with urllib.request.urlopen(
            f"https://127.0.0.1:{srv.port}/api/state", timeout=3.0, context=tls_ctx
        ) as r:
            assert r.status == 200
            assert json.loads(r.read().decode("utf-8"))["has_beam"] is False
    finally:
        srv.stop()


def test_capture_page_template_js_syntax_and_alignment_coach(tmp_path: Path) -> None:
    """Verify decoupled multi-worker capture UI template, JS syntax, and alignment coach logic."""
    import re
    import shutil
    import subprocess

    from light_beam.web_ui import (
        get_static_dir,
        render_capture_html,
        render_pwa_sw_js,
        render_sender_html,
        render_studio_html,
        render_unpack_html,
    )

    cap_html = render_capture_html()
    assert "__BASE_CSS__" not in cap_html
    assert "__DEFAULT_SENDER_ORIGIN__" not in cap_html
    assert "runSyncedBeam" not in cap_html
    assert "settle-ms" not in cap_html
    assert "sender-url" not in cap_html
    assert "computeAlignmentFeedback" in cap_html
    assert "initWorkerPool" in cap_html
    assert "startRawVideoRecording" in cap_html
    assert "maybeAutoFocusOnBoundaries" in cap_html
    assert "triggerFocusAt" in cap_html
    assert "shareOrExportFiles" in cap_html
    assert "syncVideoViewportAspect" in cap_html
    assert "enterCompletionView" in cap_html
    assert 'id="hero-start-btn"' in cap_html
    assert 'id="align-border"' in cap_html
    assert 'id="center-coach"' in cap_html
    assert 'id="gear-btn"' in cap_html
    assert 'id="adv-drawer"' in cap_html
    assert 'id="completion-view"' in cap_html
    assert 'id="camera-viewport"' in cap_html
    assert "max: 30" not in cap_html
    assert "/wasm/spool_worker.js" in cap_html
    assert "createImageBitmap" in cap_html
    assert "opfsFile" in cap_html
    assert "drainingSpool" in cap_html
    sw_js = render_pwa_sw_js()
    assert "light-beam-pwa-v13" in sw_js
    assert "/wasm/spool_worker.js" in sw_js

    # Verify camera-viewport edges are never obstructed by top-hud, bottom-bar, or gear-btn
    cv_match = re.search(r'<div class="camera-viewport"[^>]*>(.*?)</div>\s*<!-- Bottom Controls', cap_html, flags=re.S)
    assert cv_match is not None
    cv_inner = cv_match.group(1)
    assert 'id="top-hud"' not in cv_inner
    assert 'id="bottom-bar"' not in cv_inner
    assert 'id="gear-btn"' not in cv_inner

    # Verify sender and studio expose high-throughput 30fps (33ms) playback speed & color profiles
    assert 'value="33"' in render_sender_html()
    studio_html = render_studio_html()
    assert 'value="33"' in studio_html
    assert 'value="color"' in studio_html
    assert 'value="color-robust"' in studio_html

    node = shutil.which("node")
    if not node:
        pytest.skip("node not installed")

    # 1. Syntax-check spool_worker.js, wasm_worker.js, decoder_core.js, and every inline <script> block in web_ui
    static_dir = get_static_dir()
    for js_file in (static_dir / "spool_worker.js", static_dir / "wasm_worker.js", static_dir / "decoder_core.js"):
        proc = subprocess.run([node, "--check", str(js_file)], capture_output=True, text=True)
        assert proc.returncode == 0, f"{js_file.name} syntax error:\n{proc.stderr}"

    pages = {
        "capture": render_capture_html(),
        "sender": render_sender_html(),
        "studio": render_studio_html(),
        "unpack": render_unpack_html(),
    }
    for name, page_html in pages.items():
        scripts = re.findall(r"<script(?![^>]*\bsrc=)[^>]*>(.*?)</script>", page_html, flags=re.S)
        assert scripts, f"No inline script found in {name}"
        for idx, body in enumerate(scripts):
            tmp_js = tmp_path / f"{name}_{idx}.js"
            tmp_js.write_text(body, encoding="utf-8")
            proc = subprocess.run([node, "--check", str(tmp_js)], capture_output=True, text=True)
            assert proc.returncode == 0, f"{name} script #{idx} syntax error:\n{proc.stderr}"

    # 2. Extract and unit-test computeAlignmentFeedback() directly in Node
    m = re.search(
        r"function computeAlignmentFeedback\(.*?\n\}\n",
        cap_html,
        flags=re.S,
    )
    assert m is not None, "computeAlignmentFeedback function not found in capture_page.html"
    harness = tmp_path / "test_align.js"
    harness.write_text(
        m.group(0)
        + """
const assert = require("assert");

// Wall / carpet (0 tiles, no contrast)
let r = computeAlignmentFeedback([], 1920, 1080, 0, false);
assert.strictEqual(r.level, "err");
assert.strictEqual(r.aligned, false);
assert.strictEqual(r.focusPoint, null);
assert(r.text.toLowerCase().includes("qr not found"), r.text);

// Unreadable blurry monitor (0 tiles, high contrast)
r = computeAlignmentFeedback([], 1920, 1080, 0, true);
assert.strictEqual(r.level, "warn");
assert.strictEqual(r.focusPoint.x, 0.5);
assert(r.text.toLowerCase().includes("qr not readable"), r.text);

// Too far away (small tiles, only 4 readable)
const tinyBoxes = [
  { minX: 800, minY: 400, maxX: 920, maxY: 520, w: 120, h: 120 },
  { minX: 950, minY: 400, maxX: 1070, maxY: 520, w: 120, h: 120 },
];
r = computeAlignmentFeedback(tinyBoxes, 1920, 1080, 4, true);
assert.strictEqual(r.aligned, false);
assert(r.focusPoint && r.focusPoint.x > 0.45 && r.focusPoint.x < 0.52);
assert(r.text.toLowerCase().includes("place camera closer"), r.text);

// Cut off on left edge
const leftClip = [
  { minX: 10, minY: 200, maxX: 400, maxY: 590, w: 390, h: 390 },
  { minX: 430, minY: 200, maxX: 820, maxY: 590, w: 390, h: 390 },
];
r = computeAlignmentFeedback(leftClip, 1920, 1080, 4, true);
assert.strictEqual(r.aligned, false);
assert(r.focusPoint && r.focusPoint.x < 0.3);
assert(r.text.toLowerCase().includes("move camera to the left"), r.text);

// Well-framed 8-tile 1080p capture
const idealBoxes = [
  { minX: 100, minY: 120, maxX: 480, maxY: 500, w: 380, h: 380 },
  { minX: 520, minY: 120, maxX: 900, maxY: 500, w: 380, h: 380 },
  { minX: 940, minY: 120, maxX: 1320, maxY: 500, w: 380, h: 380 },
  { minX: 1360, minY: 120, maxX: 1740, maxY: 500, w: 380, h: 380 },
  { minX: 100, minY: 540, maxX: 480, maxY: 920, w: 380, h: 380 },
  { minX: 520, minY: 540, maxX: 900, maxY: 920, w: 380, h: 380 },
  { minX: 940, minY: 540, maxX: 1320, maxY: 920, w: 380, h: 380 },
  { minX: 1360, minY: 540, maxX: 1740, maxY: 920, w: 380, h: 380 },
];
r = computeAlignmentFeedback(idealBoxes, 1920, 1080, 8, true);
assert.strictEqual(r.level, "ok");
assert.strictEqual(r.aligned, true);
assert(r.focusPoint && Math.abs(r.focusPoint.x - 0.479) < 0.02 && Math.abs(r.focusPoint.y - 0.481) < 0.02);
assert(r.text.toLowerCase().includes("aligned") && r.text.includes("8/8"), r.text);
console.log("ALIGNMENT_COACH_OK");
""",
        encoding="utf-8",
    )
    proc = subprocess.run([node, str(harness)], capture_output=True, text=True)
    assert proc.returncode == 0, f"Alignment coach test failed:\n{proc.stderr}\n{proc.stdout}"
    assert "ALIGNMENT_COACH_OK" in proc.stdout


def test_center_face_focus_anchor_geometry_and_color_rendering(tmp_path: Path) -> None:
    """Verify stationary center face focus anchor never overlaps any QR quiet zone and renders in color."""
    from PIL import Image

    from light_beam.profiles import PROFILES, compute_canvas_geometry

    for width, height in ((1920, 1080), (1280, 720)):
        for prof in PROFILES.values():
            geom = compute_canvas_geometry(prof, width=width, height=height)
            assert geom.focus_anchor_box is not None
            fx0, fy0, fx1, fy1 = geom.focus_anchor_box
            assert fx1 > fx0 and fy1 > fy0
            # Verify strictly zero overlap with any QR tile's outer_box (including full 4-module quiet zone)
            for t in geom.tiles:
                tx0, ty0, tx1, ty1 = t.outer_box
                disjoint = (fx1 <= tx0) or (fx0 >= tx1) or (fy1 <= ty0) or (fy0 >= ty1)
                assert disjoint, f"{prof.name} {width}x{height} anchor {geom.focus_anchor_box} overlaps tile {t.tile_index}"

    # Verify rendered PNG embeds natural-color face pixels in center and decodes 100% cleanly
    sample = tmp_path / "hello.py"
    sample.write_text("print('center-face-autofocus')\n", encoding="utf-8")
    plan = build_beam_plan([sample], mode="per-file", profile_name="balanced")
    png_path = tmp_path / "frame0.png"
    png_path.write_bytes(plan.render_frame_png(0))

    with Image.open(png_path) as im:
        assert im.size == (1920, 1080)
        assert im.mode == "P"
        rgb = np.asarray(im.convert("RGB"))

    fx0, fy0, fx1, fy1 = plan.geometry.focus_anchor_box  # type: ignore[misc]
    crop = rgb[fy0:fy1, fx0:fx1]
    # Natural-color portrait has non-grayscale chroma (R != B) inside the center anchor box
    chroma = np.abs(crop[:, :, 0].astype(np.int16) - crop[:, :, 2].astype(np.int16))
    assert int(np.sum(chroma > 15)) > 500

    # And the QR tiles decode cleanly end-to-end
    res = unpack_sources([png_path], output_dir=tmp_path / "out")
    assert res.is_complete is True
    assert (tmp_path / "out" / "hello.py").read_text(encoding="utf-8") == "print('center-face-autofocus')\n"


def test_color_rgb3_multiplexing_crosstalk_camera_video_and_wasm_roundtrip(tmp_path: Path) -> None:
    """Verify 3-channel RGB color mode (color & color-robust) across camera crosstalk, video, and WASM."""
    import shutil
    import subprocess

    # Build a ~9 KB file that requires multiple frames in mono balanced, ~3x fewer in color!
    payload_text = "".join(
        f"def func_{i:03d}(x: int) -> int:\n    return (x * {i + 7}) ^ 0x{(i * 2654435761) & 0xFFFF:04X}\n\n"
        for i in range(140)
    ).encode("utf-8")
    src_file = tmp_path / "module.py"
    src_file.write_bytes(payload_text)

    mono_plan = build_beam_plan([src_file], mode="per-file", profile_name="balanced", repair_ratio=0.0)
    color_plan = build_beam_plan([src_file], mode="per-file", profile_name="color", repair_ratio=0.0)
    color_rob_plan = build_beam_plan([src_file], mode="per-file", profile_name="color-robust", repair_ratio=0.0)

    # Verify ~3x density improvement on color profile and intact non-overlapping swatches
    assert color_plan.source_frame_count < mono_plan.source_frame_count
    assert len(color_plan.geometry.color_swatch_boxes) == 10
    for sx0, sy0, sx1, sy1 in color_plan.geometry.color_swatch_boxes:
        for t in color_plan.geometry.tiles:
            tx0, ty0, tx1, ty1 = t.outer_box
            assert (sx1 <= tx0) or (sx0 >= tx1) or (sy1 <= ty0) or (sy0 >= ty1)

    # 1. Direct PNG + Handheld Camera Simulation with 22% Bayer Crosstalk & Warm AWB Tint
    for pname, plan in (("color-robust", color_rob_plan), ("color", color_plan)):
        pngs = export_beam_plan(plan, tmp_path / f"{pname}_pngs")
        # Direct PNG decode
        res_direct = unpack_sources(pngs, output_dir=tmp_path / f"{pname}_direct")
        assert res_direct.is_complete is True
        assert (tmp_path / f"{pname}_direct" / "module.py").read_bytes() == payload_text

        # Realistic smartphone photo with strong Bayer crosstalk + Night-Light AWB + perspective + blur + JPEG
        shots = []
        for idx, png in enumerate(pngs):
            shot = tmp_path / f"{pname}_shots" / f"shot_{idx:03d}.jpg"
            simulate_camera_capture(
                png,
                shot,
                config=CameraSimConfig(
                    output_width=2400,
                    output_height=1600,
                    perspective_strength=0.045,
                    rotation_deg=2.0,
                    blur_sigma=0.8,
                    moire_amplitude=10.0,
                    noise_sigma=4.0,
                    color_crosstalk=0.22,
                    wb_gains=(1.12, 1.00, 0.72),
                    jpeg_quality=84,
                    seed=700 + idx,
                ),
            )
            shots.append(shot)

        res_cam = unpack_sources(shots, output_dir=tmp_path / f"{pname}_cam")
        assert res_cam.is_complete is True, f"{pname} camera crosstalk decode failed"
        assert (tmp_path / f"{pname}_cam" / "module.py").read_bytes() == payload_text

    # 2. Optical video export + unpack (tests 4:2:0 yuv420p chroma subsampling on color-robust!)
    vid_path = tmp_path / "color_beam.mp4"
    export_beam_video(color_rob_plan, vid_path, fps=6.0, loops=1, workers=2)
    res_vid = unpack_sources([vid_path], output_dir=tmp_path / "color_vid_out", workers=2)
    assert res_vid.is_complete is True
    assert (tmp_path / "color_vid_out" / "module.py").read_bytes() == payload_text

    # 3. Verify browser WASM worker unmixRgbChannels + LightBeamLiveSession decodes 24-tile color PNG in Node
    node = shutil.which("node")
    if node:
        from PIL import Image

        from light_beam.web_ui import get_static_dir

        color_pngs = sorted((tmp_path / "color_pngs").glob("*.png"))
        rgba_paths = []
        for idx, p in enumerate(color_pngs):
            with Image.open(p) as im:
                rgb = np.asarray(im.convert("RGB"), dtype=np.float32) / 255.0
            # Apply realistic phone ISP sRGB gamma + 20% linear Bayer crosstalk + glare + dark room bezel + YUV 4:2:0
            lin = np.power(np.clip(rgb, 0.0, 1.0), 2.2)
            mix_mat = np.array(
                [[0.92, 0.20, 0.08], [0.18, 0.90, 0.20], [0.07, 0.20, 0.88]],
                dtype=np.float32,
            )
            mixed = (lin @ mix_mat.T) * np.array([1.12, 1.0, 0.72], dtype=np.float32) * 1.10 + 0.08
            srgb = np.power(np.clip(mixed, 0.0, 1.0), 1.0 / 2.2) * 255.0
            bgr = srgb[:, :, ::-1].astype(np.uint8)
            canvas = np.full((1080, 1920, 3), 18, dtype=np.uint8)
            tw, th = int(1920 * 0.78), int(1080 * 0.78)
            x0, y0 = (1920 - tw) // 2, (1080 - th) // 2
            canvas[y0 : y0 + th, x0 : x0 + tw] = cv2.resize(bgr, (tw, th), interpolation=cv2.INTER_AREA)
            canvas = cv2.GaussianBlur(canvas, (0, 0), 0.85)
            yuv = cv2.cvtColor(canvas, cv2.COLOR_BGR2YUV_I420)
            rgba = cv2.cvtColor(cv2.cvtColor(yuv, cv2.COLOR_YUV2BGR_I420), cv2.COLOR_BGR2RGBA)
            raw_path = tmp_path / f"frame_{idx}.rgba"
            raw_path.write_bytes(rgba.tobytes())
            rgba_paths.append(str(raw_path))

        static_dir = str(get_static_dir())
        harness = tmp_path / "test_wasm_color.js"
        harness.write_text(
            f"""
const fs = require("fs");
const path = require("path");
const vm = require("vm");
const assert = require("assert");

const staticDir = {json.dumps(static_dir)};
const rgbaFiles = {json.dumps(rgba_paths)};
const expectedBytes = fs.readFileSync({json.dumps(str(src_file))});

vm.runInThisContext(fs.readFileSync(path.join(staticDir, "zxing_reader.js"), "utf8"));
const Core = require(path.join(staticDir, "decoder_core.js"));

// Polyfill minimal ImageData for Node
globalThis.ImageData = class ImageData {{
  constructor(data, width, height) {{ this.data = data; this.width = width; this.height = height; }}
}};

// Load helper functions from wasm_worker.js cleanly
const workerSrc = fs.readFileSync(path.join(staticDir, "wasm_worker.js"), "utf8");
const sandbox = {{ self: {{}}, Uint8ClampedArray, Int16Array, Float32Array, Number, Math, ImageData: globalThis.ImageData }};
vm.runInNewContext(workerSrc, sandbox);

(async () => {{
  const wasmBinary = fs.readFileSync(path.join(staticDir, "zxing_reader.wasm"));
  await ZXingWASM.prepareZXingModule({{ overrides: {{ wasmBinary }}, fireImmediately: true }});

  const session = new Core.LightBeamLiveSession();
  const opts = {{
    formats: ["QRCode"],
    tryHarder: false,
    tryRotate: false,
    tryDownscale: false,
    tryInvert: false,
    maxNumberOfSymbols: 8,
    binarizer: "LocalAverage",
  }};

  for (const fp of rgbaFiles) {{
    const raw = new Uint8ClampedArray(fs.readFileSync(fp));
    assert.strictEqual(sandbox.detectColorQrFrame(raw, 1920, 1080), true);
    // Verify warm-tinted monochrome frame with colorful border does NOT falsely trigger 3-channel color decode
    const monoWarm = new Uint8ClampedArray(320 * 180 * 4);
    for (let i = 0; i < monoWarm.length; i += 4) {{
      const isDesk = i < monoWarm.length * 0.25;
      monoWarm[i] = isDesk ? 190 : 230;
      monoWarm[i + 1] = isDesk ? 110 : 230;
      monoWarm[i + 2] = isDesk ? 55 : 230;
      monoWarm[i + 3] = 255;
    }}
    assert.strictEqual(sandbox.detectColorQrFrame(monoWarm, 320, 180), false);
    const channels = sandbox.unmixRgbChannels(raw, 1920, 1080);
    const texts = [];
    for (const ch of channels) {{
      const found = await ZXingWASM.readBarcodes(ch, opts);
      for (const r of found) if (r && r.text) texts.push(r.text);
    }}
    assert(texts.length >= 21, `Expected >=21 color tiles, got ${{texts.length}}`);
    session.ingestQrTexts(texts);
  }}

  const sum = session.getSummary();
  assert.strictEqual(sum.isComplete, true);
  const files = await session.assembleFiles();
  assert.strictEqual(files.length, 1);
  assert.strictEqual(Buffer.compare(Buffer.from(files[0].data), expectedBytes), 0);
  console.log("WASM_COLOR_RGB3_OK");
}})().catch((e) => {{ console.error(e); process.exit(1); }});
""",
            encoding="utf-8",
        )
        proc = subprocess.run([node, str(harness)], capture_output=True, text=True, timeout=60)
        assert proc.returncode == 0, f"WASM color test failed:\n{proc.stderr}\n{proc.stdout}"
        assert "WASM_COLOR_RGB3_OK" in proc.stdout


def test_spool_worker_node_helpers(tmp_path: Path) -> None:
    """Verify spool_worker.js motion-diff and QR visual-contrast helpers in Node."""
    import shutil
    import subprocess

    from light_beam.web_ui import get_static_dir

    node = shutil.which("node")
    if not node:
        pytest.skip("node not installed")

    static_dir = str(get_static_dir())
    harness = tmp_path / "test_spool_worker.js"
    harness.write_text(
        f"""
const fs = require("fs");
const path = require("path");
const vm = require("vm");
const assert = require("assert");

const src = fs.readFileSync(path.join({json.dumps(static_dir)}, "spool_worker.js"), "utf8");
const posted = [];
const sandbox = {{
  self: {{
    postMessage: (m) => posted.push(m),
    navigator: {{}},
  }},
  performance: {{ now: () => 1000 }},
  Uint8Array,
  Uint16Array,
  Math,
  Promise,
  String,
  Error,
}};
vm.runInNewContext(src, sandbox);

// Verify meanAbsDiff and hasQrVisualSignature
const a = new Uint8Array(160 * 90).fill(20);
const b = new Uint8Array(160 * 90).fill(40);
assert.strictEqual(sandbox.meanAbsDiff(a, b), 20);
assert.strictEqual(sandbox.hasQrVisualSignature(a), false);

// High-contrast checkerboard pattern mimics QR modules
const qr = new Uint8Array(160 * 90);
for (let y = 0; y < 90; y++) {{
  for (let x = 0; x < 160; x++) {{
    qr[y * 160 + x] = (((x >> 2) + (y >> 2)) & 1) ? 245 : 10;
  }}
}}
assert.strictEqual(sandbox.hasQrVisualSignature(qr), true);
console.log("SPOOL_WORKER_OK");
""",
        encoding="utf-8",
    )
    proc = subprocess.run([node, str(harness)], capture_output=True, text=True, timeout=30)
    assert proc.returncode == 0, f"spool_worker test failed:\n{proc.stderr}\n{proc.stdout}"
    assert "SPOOL_WORKER_OK" in proc.stdout


def test_cli_version_flags() -> None:
    """Verify both `light-beam -v` and `light-beam --version` report the current release."""
    import contextlib
    import io

    from light_beam import __version__

    for flag in ("-v", "--version"):
        buf_out = io.StringIO()
        buf_err = io.StringIO()
        exited_code = None
        with contextlib.redirect_stdout(buf_out), contextlib.redirect_stderr(buf_err):
            try:
                cli_main([flag])
            except SystemExit as exc:
                exited_code = exc.code
        assert exited_code == 0
        combined = (buf_out.getvalue() + buf_err.getvalue()).strip()
        assert combined == f"light-beam {__version__}"


def test_uninstall_discovery_dry_run_temp_only_and_full_isolated(tmp_path: Path) -> None:
    """Verify cross-platform uninstall cleans temp dirs & binaries in isolation without touching host."""
    import platform

    from light_beam.uninstall import (
        discover_uninstall_targets,
        perform_uninstall,
    )

    fake_temp = tmp_path / "sys_temp"
    fake_temp.mkdir()
    frames_dir = fake_temp / "lightbeam_frames_abc123"
    frames_dir.mkdir()
    (frames_dir / "frame_000000.png").write_bytes(b"PNGDATA" * 100)
    tls_dir = fake_temp / "lightbeam_desktop_tls_xyz"
    tls_dir.mkdir()
    (tls_dir / "cert.pem").write_text("CERT", encoding="utf-8")
    inst_dir = fake_temp / "light-beam-install-999"
    inst_dir.mkdir()
    (inst_dir / "light-beam.exe").write_bytes(b"INSTALLER")
    unrelated = fake_temp / "other_app_temp"
    unrelated.mkdir()
    (unrelated / "keep.txt").write_text("do not delete", encoding="utf-8")

    fake_install = tmp_path / "localappdata" / "light-beam"
    fake_install.mkdir(parents=True)
    exe_name = "light-beam.exe" if platform.system().lower() == "windows" else "light-beam"
    fake_bin = fake_install / exe_name
    fake_bin.write_bytes(b"FAKE_BINARY" * 200)

    # 1. Dry-run discovers everything and deletes nothing
    plan_full = discover_uninstall_targets(
        temp_root=fake_temp,
        install_dir=fake_install,
        include_system_install=False,
        temp_only=False,
        check_pip=False,
        check_windows_path=False,
    )
    assert len(plan_full.temp_paths) == 3
    assert fake_bin in plan_full.binary_paths
    assert fake_install in plan_full.data_dirs
    assert unrelated not in plan_full.temp_paths
    assert plan_full.estimated_bytes > 0

    dry_rep = perform_uninstall(
        plan_full,
        dry_run=True,
        temp_only=False,
        uninstall_pip=False,
        modify_windows_path=False,
    )
    assert dry_rep.dry_run is True
    assert frames_dir.is_dir() and fake_bin.is_file()

    # 2. Temp-only cleanup removes lightbeam_* temp dirs while keeping binary & unrelated dirs
    plan_temp = discover_uninstall_targets(
        temp_root=fake_temp,
        install_dir=fake_install,
        include_system_install=False,
        temp_only=True,
        check_pip=False,
        check_windows_path=False,
    )
    assert len(plan_temp.temp_paths) == 3
    assert plan_temp.binary_paths == []
    rep_temp = perform_uninstall(
        plan_temp,
        dry_run=False,
        temp_only=True,
        uninstall_pip=False,
        modify_windows_path=False,
    )
    assert not frames_dir.exists()
    assert not tls_dir.exists()
    assert not inst_dir.exists()
    assert unrelated.is_dir() and (unrelated / "keep.txt").is_file()
    assert fake_bin.is_file()
    assert len(rep_temp.removed_temp_paths) == 3

    # 3. Full isolated uninstall removes the binary & install directory too
    plan_bin = discover_uninstall_targets(
        temp_root=fake_temp,
        install_dir=fake_install,
        include_system_install=False,
        temp_only=False,
        check_pip=False,
        check_windows_path=False,
    )
    rep_full = perform_uninstall(
        plan_bin,
        dry_run=False,
        temp_only=False,
        uninstall_pip=False,
        modify_windows_path=False,
    )
    assert not fake_bin.exists()
    assert not fake_install.exists()
    assert unrelated.is_dir()
    assert rep_full.errors == []


def test_cli_uninstall_dry_run_command(capsys: pytest.CaptureFixture[str]) -> None:
    """CLI `light-beam uninstall --dry-run` exits 0 without deleting anything."""
    rc = cli_main(["uninstall", "--dry-run"])
    assert rc == 0
    out = capsys.readouterr().out
    assert "System temp folder:" in out
    assert ("Dry run complete" in out) or ("No light-beam" in out)


def test_studio_temp_folder_visibility_and_capture_clear_cache_ui(tmp_path: Path) -> None:
    """Verify /api/network-info exposes temp folder & version, Studio displays it, and /capture has Clear Cache."""
    import re
    import shutil
    import subprocess

    from fastapi.testclient import TestClient

    from light_beam import __version__
    from light_beam.web_ui import render_capture_html, render_studio_html

    sample = tmp_path / "hello.txt"
    sample.write_text("temp folder inspection test\n", encoding="utf-8")
    plan = build_beam_plan([sample], mode="per-file", profile_name="balanced")
    plan.prerender_all(workers=1)
    try:
        app = create_app(plan, interval_ms=100, loop=True, autoplay=False)
        client = TestClient(app)

        net = client.get("/api/network-info").json()
        assert net["version"] == __version__
        assert net["temp_root"]
        assert net["active_temp_dir"] == plan.temp_dir_path
        assert Path(net["active_temp_dir"]).is_dir()

        rs = client.get("/api/render-status").json()
        assert rs["temp_dir"] == plan.temp_dir_path

        studio_html = render_studio_html()
        assert "temp-dir-path" in studio_html
        assert "copy-temp-btn" in studio_html
        assert "open-temp-btn" in studio_html
        assert "version-badge" in studio_html
        assert "light-beam uninstall --temp-only" in studio_html

        cap_html = render_capture_html()
        assert "hero-clear-cache-btn" in cap_html
        assert "clearCacheAndTempFiles" in cap_html
        assert "Reset Session &amp; Clear Cache" in cap_html

        # Validate inline JS syntax of both Studio and Capture pages with node --check
        node = shutil.which("node")
        if node:
            for label, html_doc in (("studio", studio_html), ("capture", cap_html)):
                scripts = re.findall(r"<script(?![^>]*\bsrc=)[^>]*>(.*?)</script>", html_doc, re.S)
                assert scripts, f"No inline scripts found in {label}"
                js_file = tmp_path / f"{label}_inline.js"
                js_file.write_text("\n".join(scripts), encoding="utf-8")
                chk = subprocess.run([node, "--check", str(js_file)], capture_output=True, text=True, timeout=15)
                assert chk.returncode == 0, f"{label} inline JS syntax error:\n{chk.stderr}"
    finally:
        plan.close()



