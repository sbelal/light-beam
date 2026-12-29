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
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path

from .batch import ARCHIVE_SUFFIX
from .decoder import (
    IMAGE_EXTENSIONS,
    BatchSetStatus,
    DecoderSession,
    ImageScanReport,
    TransferStatus,
    scan_image,
)
from .protocol import normalize_encoded_path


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
) -> list[Path]:
    """Collect image paths from files, directories, and .zip snapshot bundles."""
    images: list[Path] = []
    seen: set[Path] = set()
    zip_counter = 0

    def _add_image(p: Path) -> None:
        rp = p.resolve()
        if rp not in seen:
            seen.add(rp)
            images.append(p)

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
                if ext not in IMAGE_EXTENSIONS:
                    continue
                # Extract under a safe sequential name to prevent zip-slip
                safe_out = extract_root / f"img_{idx:05d}{ext}"
                with zf.open(info, "r") as src_f:
                    safe_out.write_bytes(src_f.read())
                _add_image(safe_out)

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

    return images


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
    """Decode images/directories/snapshot-ZIPs in parallel and reconstruct all files."""
    out_root = Path(output_dir).resolve()
    out_root.mkdir(parents=True, exist_ok=True)

    with tempfile.TemporaryDirectory(prefix="lightbeam_unpack_") as tmp_str:
        image_paths = _expand_inputs_with_zips(
            inputs, Path(tmp_str), recursive=recursive
        )
        if not image_paths:
            raise ValueError("No supported image files found in inputs")

        max_workers = workers if workers is not None else min(os.cpu_count() or 4, 8)
        max_workers = max(1, min(max_workers, len(image_paths)))

        if max_workers == 1 or len(image_paths) == 1:
            reports = [scan_image(p) for p in image_paths]
        else:
            with ThreadPoolExecutor(max_workers=max_workers) as pool:
                reports = list(pool.map(scan_image, image_paths))

    session = DecoderSession()
    for report in reports:
        session.add_report(report)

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
