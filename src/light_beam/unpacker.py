"""Parallel image/snapshot-ZIP unpacker ("unzip") for light-beam.

Accepts any combination of:
  - individual camera photos or encoded PNGs,
  - directories of images (optionally recursive),
  - ``.zip`` archives of captured snapshots (such as those exported by the
    light-beam mobile camera capture client).

Decodes all images in parallel, merges tiles across duplicate/retry photos,
recovers missing tiles via Reed-Solomon erasure coding, verifies SHA-256
digests, writes the reconstructed directory tree safely inside ``output_dir``,
and automatically extracts ``.lightbeam.tar.gz`` archive beams.
"""

from __future__ import annotations

import io
import os
import tarfile
import tempfile
import zipfile
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path

import cv2
import numpy as np

from .batch import ARCHIVE_SUFFIX
from .codec_registry import list_decode_providers
from .decoder import (
    IMAGE_EXTENSIONS,
    VIDEO_EXTENSIONS,
    BatchSetStatus,
    DecoderSession,
    ImageScanReport,
    TransferStatus,
    has_color_qr_chroma,
    scan_color_array,
    scan_gray_array,
    scan_image,
)
from .protocol import normalize_encoded_path, sanitize_output_relpath


@dataclass
class UnpackResult:
    """Result of unpacking images/snapshot ZIPs back into original files."""

    scanned_images: list[ImageScanReport]
    transfers: list[TransferStatus]
    recovered_files: list[Path]
    extracted_archive_files: list[Path] = field(default_factory=list)
    output_dir: Path | None = None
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

    @property
    def all_restored_files(self) -> list[Path]:
        """All user files restored (extracted bundle contents + direct per-file outputs)."""
        out: list[Path] = []
        for p in self.recovered_files:
            if p.name.endswith(ARCHIVE_SUFFIX) and self.extracted_archive_files:
                continue
            out.append(p)
        out.extend(self.extracted_archive_files)
        return out


def _safe_extract_tar_gz(
    archive_path: Path,
    dest_dir: Path,
    *,
    overwrite: bool = False,
) -> list[Path]:
    """Safely extract regular files from a .lightbeam.tar.gz bundle inside dest_dir."""
    dest_root = dest_dir.resolve()
    extracted: list[Path] = []
    with tarfile.open(archive_path, mode="r:gz") as tf:
        for member in tf.getmembers():
            if not member.isfile():
                continue
            clean_rel = normalize_encoded_path(member.name)
            if not clean_rel:
                continue
            target = (dest_root / clean_rel).resolve()
            if dest_root not in target.parents and target != dest_root:
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            if target.exists() and not overwrite:
                raise FileExistsError(
                    f"Output file already exists (use --overwrite): {target}"
                )
            src_fh = tf.extractfile(member)
            if src_fh is None:
                continue
            with src_fh:
                target.write_bytes(src_fh.read())
            extracted.append(target)
    return extracted


def _expand_inputs_with_zips(
    inputs: list[str | os.PathLike[str]],
    tmp_dir: Path,
    *,
    recursive: bool = True,
) -> tuple[list[Path], list[Path]]:
    """Collect image and video paths from files, directories, and .zip snapshot bundles."""
    images: list[Path] = []
    videos: list[Path] = []
    seen: set[Path] = set()
    zip_counter = 0

    def _add_image(p: Path) -> None:
        rp = p.resolve()
        if rp not in seen:
            seen.add(rp)
            images.append(p)

    def _add_video(p: Path) -> None:
        rp = p.resolve()
        if rp not in seen:
            seen.add(rp)
            videos.append(p)

    def _extract_zip(zp: Path) -> None:
        nonlocal zip_counter
        zip_counter += 1
        extract_root = tmp_dir / f"zip_{zip_counter:03d}"
        extract_root.mkdir(parents=True, exist_ok=True)
        with zipfile.ZipFile(zp, "r") as zf:
            for idx, info in enumerate(zf.infolist()):
                if info.is_dir():
                    continue
                ext = Path(info.filename).suffix.lower()
                if ext not in IMAGE_EXTENSIONS and ext not in VIDEO_EXTENSIONS:
                    continue
                # Extract under a safe sequential name to prevent zip-slip
                safe_out = extract_root / f"media_{idx:05d}{ext}"
                with zf.open(info, "r") as src_f:
                    safe_out.write_bytes(src_f.read())
                if ext in IMAGE_EXTENSIONS:
                    _add_image(safe_out)
                else:
                    _add_video(safe_out)

    for raw in inputs:
        p = Path(raw)
        if not p.exists():
            raise FileNotFoundError(f"Input path not found: {p}")
        if p.is_file():
            ext = p.suffix.lower()
            if ext == ".zip":
                _extract_zip(p)
            elif ext in IMAGE_EXTENSIONS:
                _add_image(p)
            elif ext in VIDEO_EXTENSIONS:
                _add_video(p)
            else:
                raise ValueError(f"Unsupported input file type: {p.name}")
        elif p.is_dir():
            iterator = sorted(p.rglob("*") if recursive else p.iterdir())
            for child in iterator:
                if not child.is_file():
                    continue
                ext = child.suffix.lower()
                if ext == ".zip":
                    _extract_zip(child)
                elif ext in IMAGE_EXTENSIONS:
                    _add_image(child)
                elif ext in VIDEO_EXTENSIONS:
                    _add_video(child)

    return images, videos


def _decode_video_into_session(
    video_path: Path,
    session: DecoderSession,
    *,
    max_workers: int,
    change_threshold: float = 4.5,
    motion_threshold: float = 5.0,
) -> None:
    """Decode crisp candidate frames from a recorded video stream in parallel.

    Skips blurred mid-transition frames, decodes crisp frames across worker threads
    with full CRC-32 + Reed-Solomon verification + cross-frame tile merging, and
    stops early as soon as the entire LBF2 set is verified complete.
    """
    max_inflight = max(2, max_workers * 2)
    inflight: list[Future[ImageScanReport]] = []
    set_complete = False
    submitted_frame_nos: set[int] = set()

    def _drain_completed(wait_one: bool = False) -> None:
        nonlocal set_complete
        if not inflight:
            return
        if wait_one and not any(f.done() for f in inflight):
            # Wait on the oldest submitted future to bound memory usage
            report = inflight.pop(0).result()
            session.add_report(report)
            if session.get_transfers(output_dir=None).is_complete:
                set_complete = True
        still_running: list[Future[ImageScanReport]] = []
        for fut in inflight:
            if fut.done():
                report = fut.result()
                session.add_report(report)
                if session.get_transfers(output_dir=None).is_complete:
                    set_complete = True
            else:
                still_running.append(fut)
        inflight[:] = still_running

    def _drain_all() -> None:
        nonlocal set_complete
        for fut in inflight:
            if set_complete:
                fut.cancel()
                continue
            report = fut.result()
            session.add_report(report)
            if session.get_transfers(output_dir=None).is_complete:
                set_complete = True
        inflight.clear()

    def _scan_pass(pool: ThreadPoolExecutor, *, require_settled: bool) -> int:
        cap = cv2.VideoCapture(str(video_path))
        if not cap.isOpened():
            raise ValueError(f"Could not open video file: {video_path}")
        prev_small: np.ndarray | None = None
        last_submitted_small: np.ndarray | None = None
        frame_no = 0
        skipped_motion = 0
        try:
            while not set_complete:
                ok, frame = cap.read()
                if not ok or frame is None:
                    break
                frame_no += 1

                gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY) if frame.ndim == 3 else frame
                small = cv2.resize(gray, (160, 90), interpolation=cv2.INTER_AREA).astype(
                    np.float32
                )
                motion = (
                    0.0 if prev_small is None else float(np.mean(np.abs(small - prev_small)))
                )
                prev_small = small

                diff_last = (
                    255.0
                    if last_submitted_small is None
                    else float(np.mean(np.abs(small - last_submitted_small)))
                )

                is_distinct = last_submitted_small is None or diff_last >= change_threshold
                if require_settled and motion > motion_threshold:
                    skipped_motion += 1
                    _drain_completed(wait_one=False)
                    continue

                if is_distinct:
                    last_submitted_small = small.copy()
                    if frame_no not in submitted_frame_nos:
                        submitted_frame_nos.add(frame_no)
                        label = f"{video_path.name}#f{frame_no:06d}"
                        if frame.ndim == 3 and has_color_qr_chroma(frame):
                            inflight.append(
                                pool.submit(scan_color_array, frame.copy(), label, max_passes=3)
                            )
                        else:
                            inflight.append(
                                pool.submit(scan_gray_array, gray, label, max_passes=3)
                            )
                        if len(inflight) >= max_inflight:
                            _drain_completed(wait_one=True)
                else:
                    _drain_completed(wait_one=False)
            _drain_all()
        finally:
            cap.release()
        return skipped_motion

    with ThreadPoolExecutor(max_workers=max_workers) as pool:
        skipped = _scan_pass(pool, require_settled=True)
        # Fallback for 1-frame-per-slide videos (e.g., high-FPS exports or timelapses)
        # where consecutive video frames always differ above motion_threshold.
        if not set_complete and skipped > 0:
            _scan_pass(pool, require_settled=False)


def finalize_session_to_dir(
    session: DecoderSession,
    output_dir: str | os.PathLike[str],
    *,
    preserve_path: bool = True,
    overwrite: bool = False,
    extract_archives: bool = True,
) -> UnpackResult:
    """Write reconstructed files from a DecoderSession and auto-extract archive bundles."""
    out_root = Path(output_dir).resolve()
    out_root.mkdir(parents=True, exist_ok=True)

    dec = session.get_transfers(
        output_dir=out_root,
        preserve_path=preserve_path,
        overwrite=overwrite,
    )

    extracted_files: list[Path] = []
    if extract_archives:
        for recovered in list(dec.recovered_files):
            if recovered.name.endswith(ARCHIVE_SUFFIX):
                extracted = _safe_extract_tar_gz(
                    recovered, out_root, overwrite=overwrite
                )
                extracted_files.extend(extracted)
                # Remove the intermediate bundle archive once unpacked cleanly
                try:
                    recovered.unlink()
                except OSError:
                    pass

    return UnpackResult(
        scanned_images=dec.scanned_images,
        transfers=dec.transfers,
        recovered_files=dec.recovered_files,
        extracted_archive_files=extracted_files,
        output_dir=out_root,
        batches=dec.batches,
    )


def _try_external_codec_unpack(
    image_paths: list[Path],
    video_paths: list[Path],
    output_dir: str | os.PathLike[str],
    *,
    preserve_path: bool,
    overwrite: bool,
    extract_archives: bool,
) -> UnpackResult | None:
    """Attempt decoding images/videos via any installed decode-capable external optical codecs."""
    providers = list_decode_providers()
    if not providers:
        return None

    out_root = Path(output_dir).resolve()
    out_root.mkdir(parents=True, exist_ok=True)

    for provider in providers:
        dec = provider.create_decoder()
        completed_file = None
        last_session_id = 1
        try:
            for ipath in image_paths:
                bgr = cv2.imread(str(ipath), cv2.IMREAD_COLOR)
                if bgr is None:
                    continue
                st = dec.push_bgr(bgr)
                if getattr(st, "session_id", 0):
                    last_session_id = int(st.session_id)
                if getattr(st, "is_complete", False):
                    completed_file = dec.take_result()
                    break

            if completed_file is None:
                for vpath in video_paths:
                    cap = cv2.VideoCapture(str(vpath))
                    if not cap.isOpened():
                        continue
                    try:
                        while True:
                            ok, frame = cap.read()
                            if not ok or frame is None:
                                break
                            st = dec.push_bgr(frame)
                            if getattr(st, "session_id", 0):
                                last_session_id = int(st.session_id)
                            if getattr(st, "is_complete", False):
                                completed_file = dec.take_result()
                                break
                    finally:
                        cap.release()
                    if completed_file is not None:
                        break
        finally:
            try:
                dec.close()
            except Exception:
                pass

        if completed_file is not None:
            rel_path = sanitize_output_relpath(
                completed_file.file_path if preserve_path else completed_file.file_name,
                completed_file.file_name,
            )
            target = (out_root / rel_path).resolve()
            if out_root not in target.parents and target != out_root:
                target = out_root / Path(completed_file.file_name).name
            target.parent.mkdir(parents=True, exist_ok=True)
            if target.exists() and not overwrite:
                raise FileExistsError(
                    f"Output file already exists (use --overwrite): {target}"
                )
            target.write_bytes(completed_file.data)

            recovered_files = [target]
            extracted_files: list[Path] = []
            if extract_archives and target.name.endswith(ARCHIVE_SUFFIX):
                extracted_files = _safe_extract_tar_gz(
                    target, out_root, overwrite=overwrite
                )
                try:
                    target.unlink()
                except OSError:
                    pass

            ts = TransferStatus(
                transfer_id=last_session_id,
                total_frames=1,
                file_name=completed_file.file_name,
                file_path=completed_file.file_path,
                file_size=len(completed_file.data),
                sha256_hex=completed_file.sha256_hex,
                decoded_frames=[0],
                missing_frames=[],
                complete=True,
                output_file=target,
            )
            return UnpackResult(
                scanned_images=[],
                transfers=[ts],
                recovered_files=recovered_files,
                extracted_archive_files=extracted_files,
                output_dir=out_root,
                batches=[],
            )
    return None


def unpack_sources(
    inputs: list[str | os.PathLike[str]],
    output_dir: str | os.PathLike[str],
    *,
    preserve_path: bool = True,
    overwrite: bool = False,
    extract_archives: bool = True,
    recursive: bool = True,
    workers: int | None = None,
) -> UnpackResult:
    """Decode images, recorded videos, directories, or snapshot-ZIPs in parallel."""
    session = DecoderSession()
    max_workers = workers if workers is not None else min(os.cpu_count() or 4, 8)
    max_workers = max(1, max_workers)

    with tempfile.TemporaryDirectory(prefix="lightbeam_unpack_") as tmp_str:
        image_paths, video_paths = _expand_inputs_with_zips(
            inputs, Path(tmp_str), recursive=recursive
        )
        if not image_paths and not video_paths:
            raise ValueError("No supported image or video files found in inputs")

        if image_paths:
            img_workers = max(1, min(max_workers, len(image_paths)))
            if img_workers == 1 or len(image_paths) == 1:
                reports = [scan_image(p) for p in image_paths]
            else:
                with ThreadPoolExecutor(max_workers=img_workers) as pool:
                    reports = list(pool.map(scan_image, image_paths))
            for report in reports:
                session.add_report(report)

        for vpath in video_paths:
            if session.get_transfers(output_dir=None).is_complete:
                break
            _decode_video_into_session(vpath, session, max_workers=max_workers)

        if not session.get_transfers(output_dir=None).transfers:
            ext_result = _try_external_codec_unpack(
                image_paths,
                video_paths,
                output_dir,
                preserve_path=preserve_path,
                overwrite=overwrite,
                extract_archives=extract_archives,
            )
            if ext_result is not None:
                return ext_result

    return finalize_session_to_dir(
        session,
        output_dir,
        preserve_path=preserve_path,
        overwrite=overwrite,
        extract_archives=extract_archives,
    )


def pack_directory_as_zip(root_dir: str | os.PathLike[str], files: list[Path]) -> bytes:
    """Bundle restored files (preserving relative paths under root_dir) into a ZIP buffer."""
    root = Path(root_dir).resolve()
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for fpath in files:
            rp = fpath.resolve()
            if not rp.is_file():
                continue
            try:
                arcname = rp.relative_to(root).as_posix()
            except ValueError:
                arcname = rp.name
            zf.write(rp, arcname=arcname)
    return buf.getvalue()
