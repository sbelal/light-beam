"""Automated camera capture client for light-beam (air-gap & server-synced modes).

Watches a live camera feed pointed at a monitor displaying light-beam frames,
detects when a new frame has finished rendering and stabilized, captures crisp
JPEG snapshots, and optionally bundles them into a portable ``.zip`` archive
and/or unpacks them directly back into the original files.
"""

from __future__ import annotations

import json
import os
import ssl
import threading
import time
import urllib.error
import urllib.request
import zipfile
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Protocol

import cv2
import numpy as np

from .decoder import DecoderSession, ImageScanReport, scan_gray_array, scan_image
from .unpacker import UnpackResult, finalize_session_to_dir, unpack_sources


class FrameSource(Protocol):
    """Minimal protocol for a camera or video frame provider."""

    def read_frame(self) -> np.ndarray | None:
        """Return the next BGR uint8 frame, or None on end-of-stream."""
        ...

    def close(self) -> None:
        """Release underlying capture resources."""
        ...


class OpenCVCameraSource:
    """FrameSource backed by a live webcam index or video file via OpenCV."""

    def __init__(
        self,
        source: int | str = 0,
        *,
        width: int = 1920,
        height: int = 1080,
        fps: float = 60.0,
    ) -> None:
        self._cap = cv2.VideoCapture(source)
        if not self._cap.isOpened():
            raise RuntimeError(f"Could not open camera/video source: {source!r}")
        if isinstance(source, int):
            self._cap.set(cv2.CAP_PROP_FRAME_WIDTH, float(width))
            self._cap.set(cv2.CAP_PROP_FRAME_HEIGHT, float(height))
            self._cap.set(cv2.CAP_PROP_FPS, float(fps))
            self._cap.set(cv2.CAP_PROP_BUFFERSIZE, 1.0)

    def read_frame(self) -> np.ndarray | None:
        ok, frame = self._cap.read()
        if not ok or frame is None:
            return None
        return frame

    def close(self) -> None:
        self._cap.release()


@dataclass
class StabilityObservation:
    """Per-frame diagnostics emitted by StabilityDetector."""

    should_capture: bool
    motion_mad: float
    diff_from_last_capture: float
    stable_run: int


class StabilityDetector:
    """Detect monitor slide transitions and trigger snapshots once settled.

    Prevents capturing mid-transition frames or taking redundant duplicates while
    the same light-beam frame remains displayed on screen.
    """

    def __init__(
        self,
        *,
        change_threshold: float = 10.0,
        stable_threshold: float = 2.8,
        stable_frames: int = 3,
        analysis_size: tuple[int, int] = (160, 90),
    ) -> None:
        self.change_threshold = change_threshold
        self.stable_threshold = stable_threshold
        self.stable_frames = max(1, stable_frames)
        self.analysis_size = analysis_size
        self._prev_small: np.ndarray | None = None
        self._last_captured: np.ndarray | None = None
        self._stable_run: int = 0

    def _to_small_gray(self, frame: np.ndarray) -> np.ndarray:
        if frame.ndim == 3:
            gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
        else:
            gray = frame
        small = cv2.resize(gray, self.analysis_size, interpolation=cv2.INTER_AREA)
        return small.astype(np.float32)

    def observe(self, frame: np.ndarray) -> StabilityObservation:
        """Feed one video frame and decide whether a new settled snapshot should be taken."""
        cur = self._to_small_gray(frame)
        if self._prev_small is None:
            self._prev_small = cur
            self._stable_run = 1
            motion = 0.0
        else:
            motion = float(np.mean(np.abs(cur - self._prev_small)))
            self._prev_small = cur
            if motion <= self.stable_threshold:
                self._stable_run += 1
            else:
                self._stable_run = 1

        if self._last_captured is None:
            diff_cap = 255.0
        else:
            diff_cap = float(np.mean(np.abs(cur - self._last_captured)))

        is_new_content = self._last_captured is None or diff_cap >= self.change_threshold
        should_cap = is_new_content and self._stable_run >= self.stable_frames
        if should_cap:
            self._last_captured = cur.copy()

        return StabilityObservation(
            should_capture=should_cap,
            motion_mad=motion,
            diff_from_last_capture=diff_cap,
            stable_run=self._stable_run,
        )


def _save_snapshot_jpeg(frame: np.ndarray, dest: Path, quality: int = 92) -> Path:
    dest.parent.mkdir(parents=True, exist_ok=True)
    ok, buf = cv2.imencode(".jpg", frame, [int(cv2.IMWRITE_JPEG_QUALITY), quality])
    if not ok:
        raise RuntimeError(f"Failed to encode snapshot JPEG for {dest}")
    dest.write_bytes(buf.tobytes())
    return dest


def bundle_snapshots_zip(snapshot_paths: list[Path], zip_path: Path) -> Path:
    """Package captured JPEG snapshots into a portable .zip ready for upload."""
    zip_path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_STORED) as zf:
        for snap in snapshot_paths:
            if snap.is_file():
                zf.write(snap, arcname=snap.name)
    return zip_path


def _http_json(
    url: str,
    payload: dict | None = None,
    timeout: float = 15.0,
) -> dict:
    headers = {"Accept": "application/json"}
    data = None
    method = "GET"
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        headers["Content-Type"] = "application/json"
        method = "POST"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    ctx = ssl._create_unverified_context() if url.lower().startswith("https://") else None
    try:
        with urllib.request.urlopen(req, timeout=timeout, context=ctx) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.URLError as exc:
        raise RuntimeError(f"Request to sender server failed ({url}): {exc}") from exc


@dataclass
class CaptureResult:
    """Summary of an automated camera capture session."""

    mode: str
    snapshot_paths: list[Path] = field(default_factory=list)
    zip_path: Path | None = None
    verified_frames: int = 0
    expected_frames: int | None = None
    unpack_result: UnpackResult | None = None


def capture_synced(
    server_url: str,
    source: FrameSource,
    output_dir: str | os.PathLike[str],
    *,
    settle_seconds: float = 0.35,
    verify: bool = True,
    max_retries: int = 3,
    jpeg_quality: int = 92,
    zip_path: str | os.PathLike[str] | None = None,
    unpack_dir: str | os.PathLike[str] | None = None,
    overwrite: bool = False,
    on_progress: Callable[[int, int, str], None] | None = None,
) -> CaptureResult:
    """Coordinate directly with a running light-beam Sender Server to capture every frame.

    Steps the sender from frame 0 through N-1, waits for the display to settle,
    captures a high-resolution snapshot from ``source``, and (when ``verify=True``)
    verifies the expected transfer/frame decoded cleanly before advancing.
    """
    base_url = server_url.rstrip("/")
    manifest = _http_json(f"{base_url}/api/manifest")
    total_frames = int(manifest["total_frames"])
    frame_meta_list = manifest.get("frames", [])

    # Pause sender's autonomous timer so the client drives frame stepping cleanly
    _http_json(f"{base_url}/api/control", {"action": "pause"})

    out_dir = Path(output_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    snapshots: list[Path] = []
    verified = 0
    pad = max(4, len(str(max(1, total_frames))))

    for idx in range(total_frames):
        _http_json(f"{base_url}/api/control", {"action": "jump", "index": idx})
        expected_tid = (
            int(frame_meta_list[idx]["transfer_id"], 16)
            if idx < len(frame_meta_list)
            else None
        )
        expected_fidx = (
            int(frame_meta_list[idx]["frame_index"])
            if idx < len(frame_meta_list)
            else None
        )
        label = (
            f"{frame_meta_list[idx]['encoded_path']} "
            f"({frame_meta_list[idx]['frame_index'] + 1}/{frame_meta_list[idx]['total_file_frames']})"
            if idx < len(frame_meta_list)
            else f"frame {idx + 1}/{total_frames}"
        )

        frame_ok = False
        for attempt in range(1, max(1, max_retries) + 1):
            if settle_seconds > 0:
                time.sleep(settle_seconds)
            frame = source.read_frame()
            if frame is None:
                raise RuntimeError(f"Camera source stopped at frame {idx + 1}/{total_frames}")

            suffix = "" if attempt == 1 else f"_retry{attempt}"
            snap_path = out_dir / f"snap_{idx + 1:0{pad}d}_of_{total_frames:0{pad}d}{suffix}.jpg"
            _save_snapshot_jpeg(frame, snap_path, quality=jpeg_quality)
            snapshots.append(snap_path)

            if not verify:
                frame_ok = True
                break

            report = scan_image(snap_path)
            if expected_tid is not None and expected_fidx is not None:
                if (expected_tid, expected_fidx) in report.frames_reconstructed or (
                    expected_tid,
                    expected_fidx,
                ) in report.repairs_reconstructed:
                    frame_ok = True
                    verified += 1
                    break
            elif report.frames_reconstructed or report.repairs_reconstructed:
                frame_ok = True
                verified += 1
                break

        if on_progress is not None:
            status_tag = "ok" if frame_ok else "unverified"
            on_progress(idx + 1, total_frames, f"{label} [{status_tag}]")

    final_zip: Path | None = None
    if zip_path is not None:
        final_zip = bundle_snapshots_zip(snapshots, Path(zip_path))

    unpack_res: UnpackResult | None = None
    if unpack_dir is not None and snapshots:
        unpack_res = unpack_sources(
            [str(p) for p in snapshots],
            output_dir=unpack_dir,
            overwrite=overwrite,
        )

    return CaptureResult(
        mode="synced",
        snapshot_paths=snapshots,
        zip_path=final_zip,
        verified_frames=verified,
        expected_frames=total_frames,
        unpack_result=unpack_res,
    )


def capture_video_stream(
    source: FrameSource,
    output_dir: str | os.PathLike[str] | None = None,
    *,
    max_candidates: int = 2000,
    timeout_seconds: float | None = None,
    change_threshold: float = 4.5,
    motion_threshold: float = 4.5,
    stable_frames: int = 2,
    detector: StabilityDetector | None = None,
    workers: int | None = None,
    max_passes: int = 2,
    stop_when_complete: bool = True,
    jpeg_quality: int = 92,
    save_snapshots: bool = True,
    zip_path: str | os.PathLike[str] | None = None,
    unpack_dir: str | os.PathLike[str] | None = None,
    overwrite: bool = False,
    on_progress: Callable[[int, int | None, str], None] | None = None,
) -> CaptureResult:
    """High-throughput decoupled video-stream capture and parallel live decoding.

    Continuously reads frames at full camera FPS without stalling on QR decoding
    or disk writes. Crisp, low-motion frames are dispatched to a worker thread pool
    for strict CRC-32 + Reed-Solomon + cross-pass tile merging + LBF2 whole-set
    verification. Skipped frames on pass 1 are automatically picked up on
    subsequent loops, and capture stops immediately once the full set is verified
    byte-for-byte with SHA-256.
    """
    out_dir = Path(output_dir) if output_dir is not None else None
    if out_dir is not None and save_snapshots:
        out_dir.mkdir(parents=True, exist_ok=True)

    max_workers = workers if workers is not None else min(os.cpu_count() or 4, 8)
    max_workers = max(1, max_workers)
    max_inflight = max(2, max_workers * 2)

    det = detector or StabilityDetector(
        change_threshold=change_threshold,
        stable_threshold=motion_threshold,
        stable_frames=stable_frames,
    )
    session = DecoderSession()
    session_lock = threading.Lock()
    snapshots: list[Path] = []
    expected_frames: int | None = None
    set_complete = False
    submitted_count = 0
    started = time.monotonic()

    inflight: list[tuple[Future[ImageScanReport], np.ndarray | None, int]] = []

    def _consume_report(
        report: ImageScanReport, raw_frame: np.ndarray | None, cand_idx: int
    ) -> None:
        nonlocal expected_frames, set_complete
        with session_lock:
            before_count = session.reconstructed_frame_count
            newly = session.add_report(report)
            after_count = session.reconstructed_frame_count
            status = session.get_transfers(output_dir=None)
            if status.batches:
                expected_frames = sum(b.total_frames for b in status.batches)

            useful = (
                (after_count > before_count)
                or bool(report.repairs_reconstructed)
                or (bool(report.tiles_found) and not report.frames_reconstructed)
            )
            if save_snapshots and out_dir is not None and raw_frame is not None and useful:
                snap_path = out_dir / f"stream_{cand_idx:05d}.jpg"
                _save_snapshot_jpeg(raw_frame, snap_path, quality=jpeg_quality)
                snapshots.append(snap_path)

            if on_progress is not None:
                if newly:
                    m = newly[0].metadata
                    via_rep = (
                        f", repaired {len(newly)} frame(s)"
                        if report.repairs_reconstructed
                        else ""
                    )
                    msg = (
                        f"{m.file_path} ({m.frame_index + 1}/{m.total_frames}) "
                        f"[set {m.batch_frame_index + 1}/{m.batch_total_frames}{via_rep}]"
                    )
                elif report.repairs_reconstructed:
                    rb = next(iter(report.repairs_reconstructed.values()))
                    msg = (
                        f"repair S{rb.stripe_id + 1} "
                        f"R{rb.repair_index + 1}/{rb.stripe_parity_count} buffered"
                    )
                elif report.frames_reconstructed:
                    m = next(iter(report.frames_reconstructed.values())).metadata
                    msg = (
                        f"{m.file_path} [set {m.batch_frame_index + 1}/{m.batch_total_frames}, "
                        "duplicate]"
                    )
                elif report.tiles_found:
                    msg = "partial tiles merged"
                else:
                    msg = "no QR detected"
                on_progress(after_count, expected_frames, msg)

            if stop_when_complete and status.is_complete:
                set_complete = True

    def _drain_inflight(block_if_full: bool) -> None:
        if not inflight:
            return
        if block_if_full and not any(f.done() for f, _, _ in inflight):
            fut, raw_f, cidx = inflight.pop(0)
            _consume_report(fut.result(), raw_f, cidx)
        remaining: list[tuple[Future[ImageScanReport], np.ndarray | None, int]] = []
        for fut, raw_f, cidx in inflight:
            if fut.done():
                _consume_report(fut.result(), raw_f, cidx)
            else:
                remaining.append((fut, raw_f, cidx))
        inflight[:] = remaining

    with ThreadPoolExecutor(max_workers=max_workers) as pool:
        while not set_complete and submitted_count < max_candidates:
            if timeout_seconds is not None and (time.monotonic() - started) >= timeout_seconds:
                break

            frame = source.read_frame()
            if frame is None:
                break

            gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY) if frame.ndim == 3 else frame
            obs = det.observe(gray)
            if obs.should_capture:
                submitted_count += 1
                label = f"stream_{submitted_count:05d}"
                saved_copy = frame.copy() if (save_snapshots and out_dir is not None) else None
                fut = pool.submit(scan_gray_array, gray.copy(), label, max_passes=max_passes)
                inflight.append((fut, saved_copy, submitted_count))
                _drain_inflight(block_if_full=len(inflight) >= max_inflight)
            else:
                _drain_inflight(block_if_full=False)

        # Drain remaining in-flight decodes
        for fut, raw_f, cidx in inflight:
            if set_complete:
                fut.cancel()
                continue
            _consume_report(fut.result(), raw_f, cidx)

    final_zip: Path | None = None
    if zip_path is not None and snapshots:
        final_zip = bundle_snapshots_zip(snapshots, Path(zip_path))

    unpack_res: UnpackResult | None = None
    if unpack_dir is not None:
        unpack_res = finalize_session_to_dir(
            session,
            unpack_dir,
            preserve_path=True,
            overwrite=overwrite,
            extract_archives=True,
        )

    return CaptureResult(
        mode="stream",
        snapshot_paths=snapshots,
        zip_path=final_zip,
        verified_frames=session.reconstructed_frame_count,
        expected_frames=expected_frames,
        unpack_result=unpack_res,
    )
