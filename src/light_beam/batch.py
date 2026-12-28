"""Multi-file codebase discovery, beam planning, and lazy 1080p frame rendering.

Supports beaming either:
  - ``per-file`` mode: each file is encoded into its own series of <=1080p frames
    carrying that file's exact name, relative path, series number, and SHA-256.
  - ``archive`` mode: packs an entire directory/codebase into a deterministic
    compressed ``.lightbeam.tar.gz`` bundle for maximum optical throughput, which
    the unpacker automatically extracts back into the original directory tree.
"""

from __future__ import annotations

import fnmatch
import io
import os
import tarfile
from collections import OrderedDict
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable

from .encoder import encode_file, render_frame_image
from .profiles import (
    DEFAULT_PROFILE,
    MAX_IMAGE_HEIGHT,
    MAX_IMAGE_WIDTH,
    CanvasGeometry,
    Profile,
    compute_canvas_geometry,
    get_profile,
)
from .protocol import TilePacket, build_frame_packets, normalize_encoded_path

ARCHIVE_SUFFIX = ".lightbeam.tar.gz"

DEFAULT_IGNORE_DIRS: frozenset[str] = frozenset(
    {
        ".git",
        ".hg",
        ".svn",
        "__pycache__",
        ".pytest_cache",
        ".mypy_cache",
        ".ruff_cache",
        ".tox",
        ".nox",
        ".venv",
        "venv",
        "env",
        "node_modules",
        "dist",
        "build",
        ".next",
        ".nuxt",
        "target",
        ".idea",
        ".vscode",
    }
)

DEFAULT_IGNORE_FILES: tuple[str, ...] = (
    "*.pyc",
    "*.pyo",
    "*.pyd",
    ".DS_Store",
    "Thumbs.db",
    "*.egg-info",
)


@dataclass(frozen=True)
class SourceFileSpec:
    """A source file selected for beaming along with its encoded relative path."""

    disk_path: Path
    file_name: str
    encoded_path: str
    size: int


def _matches_any(value: str, patterns: Iterable[str]) -> bool:
    return any(fnmatch.fnmatch(value, pat) for pat in patterns)


def collect_source_files(
    inputs: list[str | os.PathLike[str]],
    *,
    base_dir: str | os.PathLike[str] | None = None,
    include_globs: list[str] | None = None,
    exclude_globs: list[str] | None = None,
    use_default_ignores: bool = True,
) -> list[SourceFileSpec]:
    """Recursively collect files from file/directory paths with clean POSIX relative paths."""
    resolved_base = Path(base_dir).resolve() if base_dir is not None else None
    excludes = list(exclude_globs or [])
    includes = list(include_globs or [])
    specs: list[SourceFileSpec] = []
    seen_disk: set[Path] = set()

    for raw_in in inputs:
        p = Path(raw_in)
        if not p.exists():
            raise FileNotFoundError(f"Input path not found: {p}")

        if p.is_file():
            rp = p.resolve()
            if rp in seen_disk:
                continue
            seen_disk.add(rp)
            if resolved_base is not None:
                try:
                    rel = str(rp.relative_to(resolved_base))
                except ValueError:
                    rel = rp.name
            else:
                try:
                    rel = str(rp.relative_to(Path.cwd().resolve()))
                except ValueError:
                    rel = rp.name
            enc_path = normalize_encoded_path(rel) or rp.name
            specs.append(
                SourceFileSpec(
                    disk_path=rp,
                    file_name=rp.name,
                    encoded_path=enc_path,
                    size=rp.stat().st_size,
                )
            )
            continue

        # Directory walk
        root = p.resolve()
        anchor = resolved_base if resolved_base is not None else root.parent
        for dirpath, dirnames, filenames in os.walk(root):
            cur = Path(dirpath)
            # Prune ignored directories in-place (sorted for deterministic frame order)
            kept_dirs: list[str] = []
            for d in sorted(dirnames):
                if use_default_ignores and (
                    d in DEFAULT_IGNORE_DIRS or d.endswith(".egg-info")
                ):
                    continue
                if excludes and _matches_any(d, excludes):
                    continue
                kept_dirs.append(d)
            dirnames[:] = kept_dirs

            for fname in sorted(filenames):
                if use_default_ignores and _matches_any(fname, DEFAULT_IGNORE_FILES):
                    continue
                fpath = (cur / fname).resolve()
                if not fpath.is_file() or fpath in seen_disk:
                    continue
                try:
                    rel = str(fpath.relative_to(anchor))
                except ValueError:
                    rel = str(fpath.relative_to(root))
                enc_path = normalize_encoded_path(rel) or fname

                if excludes and (
                    _matches_any(fname, excludes) or _matches_any(enc_path, excludes)
                ):
                    continue
                if includes and not (
                    _matches_any(fname, includes) or _matches_any(enc_path, includes)
                ):
                    continue

                seen_disk.add(fpath)
                specs.append(
                    SourceFileSpec(
                        disk_path=fpath,
                        file_name=fname,
                        encoded_path=enc_path,
                        size=fpath.stat().st_size,
                    )
                )

    return specs


def build_archive_bytes(specs: list[SourceFileSpec]) -> bytes:
    """Pack a list of source files into a deterministic gzipped tar archive."""
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz", compresslevel=9) as tf:
        for spec in specs:
            data = spec.disk_path.read_bytes()
            info = tarfile.TarInfo(name=spec.encoded_path)
            info.size = len(data)
            info.mtime = 0
            info.mode = 0o644
            tf.addfile(info, io.BytesIO(data))
    return buf.getvalue()


@dataclass(frozen=True)
class PlannedFile:
    """Metadata for a single encoded file inside a BeamPlan."""

    file_index: int
    file_name: str
    encoded_path: str
    file_size: int
    sha256_hex: str
    transfer_id: int
    start_global_frame: int
    frame_count: int
    compression: int


@dataclass(frozen=True)
class PlannedFrame:
    """Reference to one global frame inside a BeamPlan."""

    global_index: int
    file_index: int
    file_name: str
    encoded_path: str
    file_size: int
    file_sha256: bytes
    transfer_id: int
    frame_index: int
    total_file_frames: int
    compression: int
    tile_packets: tuple[TilePacket, ...]


class BeamPlan:
    """Ordered multi-file optical transmission plan with lazy cached PNG rendering."""

    def __init__(
        self,
        *,
        profile: Profile,
        geometry: CanvasGeometry,
        mode: str,
        files: list[PlannedFile],
        frames: list[PlannedFrame],
        source_file_count: int,
        cache_size: int = 32,
    ) -> None:
        self.profile = profile
        self.geometry = geometry
        self.mode = mode
        self.files = files
        self.frames = frames
        self.source_file_count = source_file_count
        self._cache_size = max(1, cache_size)
        self._png_cache: OrderedDict[int, bytes] = OrderedDict()

    @property
    def total_frames(self) -> int:
        return len(self.frames)

    @property
    def total_bytes(self) -> int:
        return sum(f.file_size for f in self.files)

    def render_frame_png(self, global_index: int) -> bytes:
        """Render (or fetch from LRU cache) the <=1080p PNG bytes for `global_index`."""
        if not (0 <= global_index < len(self.frames)):
            raise IndexError(
                f"global_index {global_index} out of range [0, {len(self.frames)})"
            )
        cached = self._png_cache.get(global_index)
        if cached is not None:
            self._png_cache.move_to_end(global_index)
            return cached

        pf = self.frames[global_index]
        img = render_frame_image(
            tile_packets=list(pf.tile_packets),
            profile=self.profile,
            geometry=self.geometry,
            file_name=pf.file_name,
            file_path=pf.encoded_path,
            file_size=pf.file_size,
            file_sha256=pf.file_sha256,
            compression=pf.compression,
        )
        buf = io.BytesIO()
        img.save(buf, format="PNG", optimize=False)
        png_bytes = buf.getvalue()

        self._png_cache[global_index] = png_bytes
        while len(self._png_cache) > self._cache_size:
            self._png_cache.popitem(last=False)
        return png_bytes

    def to_manifest_dict(self) -> dict:
        """Return a JSON-serializable summary of this beam plan."""
        return {
            "mode": self.mode,
            "profile": self.profile.name,
            "width": self.geometry.width,
            "height": self.geometry.height,
            "box_size": self.geometry.box_size,
            "source_file_count": self.source_file_count,
            "encoded_file_count": len(self.files),
            "total_frames": self.total_frames,
            "total_bytes": self.total_bytes,
            "files": [
                {
                    "file_index": f.file_index,
                    "file_name": f.file_name,
                    "encoded_path": f.encoded_path,
                    "file_size": f.file_size,
                    "sha256": f.sha256_hex,
                    "transfer_id": f"{f.transfer_id:08X}",
                    "start_frame": f.start_global_frame,
                    "frame_count": f.frame_count,
                }
                for f in self.files
            ],
            "frames": [
                {
                    "global_index": fr.global_index,
                    "file_index": fr.file_index,
                    "file_name": fr.file_name,
                    "encoded_path": fr.encoded_path,
                    "frame_index": fr.frame_index,
                    "total_file_frames": fr.total_file_frames,
                    "transfer_id": f"{fr.transfer_id:08X}",
                }
                for fr in self.frames
            ],
        }


def build_beam_plan(
    inputs: list[str | os.PathLike[str]],
    *,
    mode: str = "per-file",
    profile_name: str = DEFAULT_PROFILE,
    width: int = MAX_IMAGE_WIDTH,
    height: int = MAX_IMAGE_HEIGHT,
    base_dir: str | os.PathLike[str] | None = None,
    include_globs: list[str] | None = None,
    exclude_globs: list[str] | None = None,
    use_default_ignores: bool = True,
    compress: bool = True,
    archive_name: str | None = None,
) -> BeamPlan:
    """Create a BeamPlan from one or more files or codebase directories."""
    if mode not in ("per-file", "archive"):
        raise ValueError(f"Unsupported mode {mode!r}; expected 'per-file' or 'archive'")

    specs = collect_source_files(
        inputs,
        base_dir=base_dir,
        include_globs=include_globs,
        exclude_globs=exclude_globs,
        use_default_ignores=use_default_ignores,
    )
    if not specs:
        raise ValueError("No files found to encode in the given input path(s)")

    profile = get_profile(profile_name)
    geometry = compute_canvas_geometry(profile, width=width, height=height)

    planned_files: list[PlannedFile] = []
    planned_frames: list[PlannedFrame] = []

    if mode == "archive":
        raw_archive = build_archive_bytes(specs)
        stem = archive_name
        if not stem:
            first_in = Path(inputs[0]).resolve()
            stem = first_in.name or "codebase"
        if not stem.endswith(ARCHIVE_SUFFIX):
            arc_filename = f"{stem}{ARCHIVE_SUFFIX}"
        else:
            arc_filename = stem

        frame_tiles, tid, sha256, comp_flag = build_frame_packets(
            raw_bytes=raw_archive,
            file_name=arc_filename,
            file_path=arc_filename,
            data_tiles=profile.data_tiles,
            parity_tiles=profile.parity_tiles,
            max_tile_bytes=profile.max_tile_bytes,
            compress=False,  # Already gzip-compressed
        )
        planned_files.append(
            PlannedFile(
                file_index=0,
                file_name=arc_filename,
                encoded_path=arc_filename,
                file_size=len(raw_archive),
                sha256_hex=sha256.hex(),
                transfer_id=tid,
                start_global_frame=0,
                frame_count=len(frame_tiles),
                compression=comp_flag,
            )
        )
        for f_idx, tiles in enumerate(frame_tiles):
            planned_frames.append(
                PlannedFrame(
                    global_index=len(planned_frames),
                    file_index=0,
                    file_name=arc_filename,
                    encoded_path=arc_filename,
                    file_size=len(raw_archive),
                    file_sha256=sha256,
                    transfer_id=tid,
                    frame_index=f_idx,
                    total_file_frames=len(frame_tiles),
                    compression=comp_flag,
                    tile_packets=tuple(tiles),
                )
            )
    else:
        for file_idx, spec in enumerate(specs):
            raw_bytes = spec.disk_path.read_bytes()
            frame_tiles, tid, sha256, comp_flag = build_frame_packets(
                raw_bytes=raw_bytes,
                file_name=spec.file_name,
                file_path=spec.encoded_path,
                data_tiles=profile.data_tiles,
                parity_tiles=profile.parity_tiles,
                max_tile_bytes=profile.max_tile_bytes,
                compress=compress,
            )
            start_g = len(planned_frames)
            planned_files.append(
                PlannedFile(
                    file_index=file_idx,
                    file_name=spec.file_name,
                    encoded_path=spec.encoded_path,
                    file_size=len(raw_bytes),
                    sha256_hex=sha256.hex(),
                    transfer_id=tid,
                    start_global_frame=start_g,
                    frame_count=len(frame_tiles),
                    compression=comp_flag,
                )
            )
            for f_idx, tiles in enumerate(frame_tiles):
                planned_frames.append(
                    PlannedFrame(
                        global_index=len(planned_frames),
                        file_index=file_idx,
                        file_name=spec.file_name,
                        encoded_path=spec.encoded_path,
                        file_size=len(raw_bytes),
                        file_sha256=sha256,
                        transfer_id=tid,
                        frame_index=f_idx,
                        total_file_frames=len(frame_tiles),
                        compression=comp_flag,
                        tile_packets=tuple(tiles),
                    )
                )

    return BeamPlan(
        profile=profile,
        geometry=geometry,
        mode=mode,
        files=planned_files,
        frames=planned_frames,
        source_file_count=len(specs),
    )


def export_beam_plan(
    plan: BeamPlan,
    output_dir: str | os.PathLike[str],
) -> list[Path]:
    """Write every frame of a BeamPlan to disk as numbered <=1080p PNG files."""
    out_dir = Path(output_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    pad = max(4, len(str(plan.total_frames)))
    written: list[Path] = []
    for idx in range(plan.total_frames):
        fr = plan.frames[idx]
        fname = f"beam_{idx + 1:0{pad}d}_of_{plan.total_frames:0{pad}d}_{fr.transfer_id:08X}_f{fr.frame_index + 1}.png"
        out_path = out_dir / fname
        out_path.write_bytes(plan.render_frame_png(idx))
        written.append(out_path)
    return written
