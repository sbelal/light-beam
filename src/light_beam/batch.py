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
import hashlib
import io
import math
import os
import re
import shutil
import struct
import subprocess
import tarfile
import tempfile
import threading
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Iterable

import cv2

from .codec_registry import OpticalCodecEncoder, get_external_profile

from .encoder import (
    render_frame_image,
    render_repair_frame_image,
    write_slideshow_viewer,
)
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
    DEFAULT_REPAIR_RATIO,
    DEFAULT_STRIPE_SIZE,
    PreparedFileFrames,
    RepairBlock,
    TilePacket,
    build_interframe_repair_frames,
    normalize_encoded_path,
    pack_prepared_file_frames_with_blocks,
    prepare_file_frames,
)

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


@dataclass(frozen=True)
class _GitIgnoreRule:
    """A single compiled .gitignore rule scoped to `base_dir`."""

    base_dir: Path
    negated: bool
    dir_only: bool
    regex: re.Pattern[str]


def _strip_unescaped_trailing_spaces(line: str) -> str:
    end = len(line)
    while end > 0 and line[end - 1] in (" ", "\t"):
        # Count preceding backslashes
        bs = 0
        pos = end - 2
        while pos >= 0 and line[pos] == "\\":
            bs += 1
            pos -= 1
        if bs % 2 == 1:
            break
        end -= 1
    return line[:end]


def _gitignore_glob_to_regex(pattern: str) -> str:
    """Convert a normalized gitignore glob (no leading/trailing '/') into regex."""
    out: list[str] = []
    i = 0
    n = len(pattern)
    while i < n:
        ch = pattern[i]
        if ch == "\\" and i + 1 < n:
            out.append(re.escape(pattern[i + 1]))
            i += 2
            continue
        if ch == "*":
            if i + 1 < n and pattern[i + 1] == "*":
                # Handle **/, /**/, /** and standalone **
                if i + 2 < n and pattern[i + 2] == "/":
                    out.append("(?:.*/)?")
                    i += 3
                    continue
                if i > 0 and pattern[i - 1] == "/" and i + 2 == n:
                    # Previous '/' already emitted; match anything under this dir
                    out.append(".*")
                    i += 2
                    continue
                out.append(".*")
                i += 2
                continue
            out.append("[^/]*")
            i += 1
            continue
        if ch == "/":
            # Handle /**/ as zero or more intermediate directories
            if pattern[i : i + 4] == "/**/":
                out.append("(?:/.*)?/")
                i += 4
                continue
            out.append("/")
            i += 1
            continue
        if ch == "?":
            out.append("[^/]")
            i += 1
            continue
        if ch == "[":
            j = i + 1
            if j < n and pattern[j] in ("!", "^"):
                j += 1
            if j < n and pattern[j] == "]":
                j += 1
            while j < n and pattern[j] != "]":
                if pattern[j] == "\\" and j + 1 < n:
                    j += 2
                else:
                    j += 1
            if j >= n:
                out.append(re.escape("["))
                i += 1
            else:
                body = pattern[i + 1 : j]
                if body.startswith("!"):
                    body = "^" + body[1:]
                out.append(f"[{body}]")
                i = j + 1
            continue
        out.append(re.escape(ch))
        i += 1
    return "".join(out)


def _parse_gitignore_file(ignore_file: Path, base_dir: Path) -> list[_GitIgnoreRule]:
    """Parse a .gitignore or .git/info/exclude file into ordered rules."""
    try:
        text = ignore_file.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []

    rules: list[_GitIgnoreRule] = []
    for raw in text.splitlines():
        line = _strip_unescaped_trailing_spaces(raw)
        if not line:
            continue
        if line.startswith("#"):
            continue

        negated = False
        if line.startswith("!"):
            negated = True
            line = line[1:]
            if not line:
                continue

        dir_only = False
        if line.endswith("/") and not line.endswith("\\/"):
            dir_only = True
            line = line.rstrip("/")
            if not line:
                continue

        # Leading slash anchors the pattern; any remaining internal slash also anchors it
        anchored = False
        if line.startswith("/"):
            anchored = True
            line = line[1:]
            if not line:
                continue
        elif "/" in line:
            anchored = True

        body_rx = _gitignore_glob_to_regex(line)
        full_rx = f"^{body_rx}$" if anchored else f"^(?:.*/)?{body_rx}$"
        try:
            compiled = re.compile(full_rx)
        except re.error:
            continue
        rules.append(
            _GitIgnoreRule(
                base_dir=base_dir,
                negated=negated,
                dir_only=dir_only,
                regex=compiled,
            )
        )
    return rules


def _find_git_root(path: Path) -> Path | None:
    """Return the enclosing Git repository root if `path` is inside one, else None."""
    cur = path.resolve()
    if cur.is_file():
        cur = cur.parent
    for candidate in (cur, *cur.parents):
        if (candidate / ".git").exists():
            return candidate
    return None


class _GitIgnoreStack:
    """Hierarchical .gitignore rule evaluator scoped per directory."""

    def __init__(self, git_root: Path | None, walk_root: Path) -> None:
        self._rules_by_dir: dict[Path, list[_GitIgnoreRule]] = {}
        self._ordered_dirs: list[Path] = []
        self._active_git_roots: set[Path] = set()

        if git_root is not None:
            self._register_git_root(git_root, up_to=walk_root)

    def _add_dir_rules(self, base_dir: Path, rules: list[_GitIgnoreRule]) -> None:
        if not rules:
            return
        if base_dir not in self._rules_by_dir:
            self._rules_by_dir[base_dir] = []
            self._ordered_dirs.append(base_dir)
        self._rules_by_dir[base_dir].extend(rules)

    def _register_git_root(self, git_root: Path, up_to: Path | None = None) -> None:
        resolved_root = git_root.resolve()
        if resolved_root in self._active_git_roots:
            return
        self._active_git_roots.add(resolved_root)

        # Load .git/info/exclude when .git is a directory
        exclude_file = resolved_root / ".git" / "info" / "exclude"
        if exclude_file.is_file():
            self._add_dir_rules(
                resolved_root, _parse_gitignore_file(exclude_file, resolved_root)
            )

        # Load .gitignore files from git_root down to up_to (exclusive of up_to; enter_dir loads up_to)
        chain: list[Path] = [resolved_root]
        if up_to is not None:
            resolved_up = up_to.resolve()
            if resolved_up != resolved_root:
                try:
                    rel_parts = resolved_up.relative_to(resolved_root).parts
                except ValueError:
                    rel_parts = ()
                cur = resolved_root
                for part in rel_parts[:-1]:
                    cur = cur / part
                    chain.append(cur)

        for d in chain:
            gi = d / ".gitignore"
            if gi.is_file():
                self._add_dir_rules(d, _parse_gitignore_file(gi, d))

    def _in_any_git_repo(self, directory: Path) -> bool:
        for gr in self._active_git_roots:
            if directory == gr or gr in directory.parents:
                return True
        return False

    def enter_dir(self, directory: Path) -> None:
        """Load rules for `directory` if it starts or resides inside a Git repository."""
        resolved = directory.resolve()
        if (resolved / ".git").exists() and resolved not in self._active_git_roots:
            self._register_git_root(resolved, up_to=None)
            return
        if self._in_any_git_repo(resolved) and resolved not in self._rules_by_dir:
            gi = resolved / ".gitignore"
            if gi.is_file():
                self._add_dir_rules(resolved, _parse_gitignore_file(gi, resolved))

    def is_ignored(self, target: Path, *, is_dir: bool) -> bool:
        if not self._ordered_dirs:
            return False
        resolved = target.resolve()
        ignored = False
        for base_dir in self._ordered_dirs:
            try:
                rel = resolved.relative_to(base_dir).as_posix()
            except ValueError:
                continue
            for rule in self._rules_by_dir[base_dir]:
                if rule.dir_only and not is_dir:
                    continue
                if rule.regex.match(rel):
                    ignored = not rule.negated
        return ignored


def collect_source_files(
    inputs: list[str | os.PathLike[str]],
    *,
    base_dir: str | os.PathLike[str] | None = None,
    encoded_path: str | None = None,
    include_globs: list[str] | None = None,
    exclude_globs: list[str] | None = None,
    use_default_ignores: bool = True,
    use_gitignore: bool | None = None,
) -> list[SourceFileSpec]:
    """Recursively collect files from file/directory paths with clean POSIX relative paths.

    When ``use_gitignore`` is enabled (default: follows ``use_default_ignores``) and a
    Git repository is detected for a walked directory, files and folders matched by
    ``.gitignore`` (and ``.git/info/exclude``) are excluded automatically.
    """
    resolved_base = Path(base_dir).resolve() if base_dir is not None else None
    excludes = list(exclude_globs or [])
    includes = list(include_globs or [])
    apply_gitignore = use_default_ignores if use_gitignore is None else use_gitignore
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
            if encoded_path is not None and len(inputs) == 1:
                rel = encoded_path
            elif resolved_base is not None:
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
        git_root = _find_git_root(root) if apply_gitignore else None
        gitignore = _GitIgnoreStack(git_root, root) if apply_gitignore else None

        for dirpath, dirnames, filenames in os.walk(root):
            cur = Path(dirpath)
            if gitignore is not None:
                gitignore.enter_dir(cur)

            # Prune ignored directories in-place (sorted for deterministic frame order)
            kept_dirs: list[str] = []
            for d in sorted(dirnames):
                if use_default_ignores and (
                    d in DEFAULT_IGNORE_DIRS or d.endswith(".egg-info")
                ):
                    continue
                if excludes and _matches_any(d, excludes):
                    continue
                if gitignore is not None and gitignore.is_ignored(cur / d, is_dir=True):
                    continue
                kept_dirs.append(d)
            dirnames[:] = kept_dirs

            for fname in sorted(filenames):
                if use_default_ignores and _matches_any(fname, DEFAULT_IGNORE_FILES):
                    continue
                fpath = (cur / fname).resolve()
                if not fpath.is_file() or fpath in seen_disk:
                    continue
                if gitignore is not None and gitignore.is_ignored(fpath, is_dir=False):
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
    """Reference to one global frame (LBF2 source or LBR1 inter-frame repair) inside a BeamPlan."""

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
    batch_id: int = 0
    batch_total_frames: int = 1
    is_repair: bool = False
    repair_block: RepairBlock | None = None


def _render_single_frame_worker(
    args: tuple[
        int,
        tuple[TilePacket, ...],
        Profile,
        CanvasGeometry,
        str,
        str,
        int,
        bytes,
        int,
        int,
        int,
        int,
        RepairBlock | None,
        str,
    ],
) -> int:
    """Top-level picklable worker rendering one frame PNG atomically into a temp store."""
    (
        global_index,
        tile_packets,
        profile,
        geometry,
        file_name,
        file_path,
        file_size,
        file_sha256,
        compression,
        batch_id,
        batch_total_source,
        total_beam_frames,
        repair_block,
        cache_dir_str,
    ) = args
    cache_dir = Path(cache_dir_str)
    final_path = cache_dir / f"frame_{global_index:06d}.png"
    if final_path.is_file():
        return global_index
    if repair_block is not None:
        img = render_repair_frame_image(
            tile_packets=list(tile_packets),
            repair=repair_block,
            profile=profile,
            geometry=geometry,
            global_index=global_index,
            total_beam_frames=total_beam_frames,
        )
    else:
        img = render_frame_image(
            tile_packets=list(tile_packets),
            profile=profile,
            geometry=geometry,
            file_name=file_name,
            file_path=file_path,
            file_size=file_size,
            file_sha256=file_sha256,
            compression=compression,
            batch_id=batch_id,
            batch_frame_index=global_index,
            batch_total_frames=batch_total_source,
        )
    tmp_path = cache_dir / f"frame_{global_index:06d}.png.tmp.{os.getpid()}.{threading.get_ident()}"
    img.save(tmp_path, format="PNG", compress_level=1)
    os.replace(tmp_path, final_path)
    return global_index


class BeamPlan:
    """Ordered multi-file optical transmission plan with parallel temp-store pre-rendering."""

    def __init__(
        self,
        *,
        profile: Profile,
        geometry: CanvasGeometry,
        mode: str,
        files: list[PlannedFile],
        frames: list[PlannedFrame],
        source_file_count: int,
        batch_id: int = 0,
        source_frame_count: int | None = None,
        repair_frame_count: int = 0,
        cache_size: int = 32,
        external_encoder: OpticalCodecEncoder | None = None,
    ) -> None:
        self.profile = profile
        self.geometry = geometry
        self.mode = mode
        self.files = files
        self.frames = frames
        self.source_file_count = source_file_count
        self.batch_id = batch_id
        self.source_frame_count = (
            len(frames) - repair_frame_count
            if source_frame_count is None
            else source_frame_count
        )
        self.repair_frame_count = repair_frame_count
        self._cache_size = max(1, cache_size)
        self._png_cache: OrderedDict[int, bytes] = OrderedDict()
        self._lock = threading.Lock()
        self._disk_cache_dir: Path | None = None
        self._temp_dir: tempfile.TemporaryDirectory[str] | None = None
        self._prerender_thread: threading.Thread | None = None
        self._prerender_stop = threading.Event()
        self._prerender_active = False
        self._rendered_indices: set[int] = set()
        self._prerender_error: str | None = None
        self._external_encoder = external_encoder
        self._external_frames_emitted = 0
        self._external_lock = threading.Lock()

    @property
    def total_frames(self) -> int:
        return len(self.frames)

    @property
    def total_bytes(self) -> int:
        return sum(f.file_size for f in self.files)

    @property
    def temp_dir_path(self) -> str | None:
        """Return the active disk-cache temp directory path, or None if not attached."""
        return str(self._disk_cache_dir) if self._disk_cache_dir is not None else None

    def frame_cache_path(self, global_index: int) -> Path | None:
        """Return the temp-store PNG path for `global_index` when disk caching is enabled."""
        if self._disk_cache_dir is None:
            return None
        return self._disk_cache_dir / f"frame_{global_index:06d}.png"

    def attach_disk_cache(self, cache_dir: str | os.PathLike[str] | None = None) -> Path:
        """Attach a temp directory (or caller-provided dir) to store pre-rendered PNGs."""
        with self._lock:
            if self._disk_cache_dir is not None:
                return self._disk_cache_dir
            if cache_dir is None:
                self._temp_dir = tempfile.TemporaryDirectory(prefix="lightbeam_frames_")
                self._disk_cache_dir = Path(self._temp_dir.name)
            else:
                target = Path(cache_dir)
                target.mkdir(parents=True, exist_ok=True)
                self._disk_cache_dir = target
            return self._disk_cache_dir

    def render_status(self) -> dict[str, Any]:
        """Return O(1) background pre-rendering progress for live streaming clients."""
        total = self.total_frames
        if self._disk_cache_dir is None:
            return {
                "rendered": total,
                "total": total,
                "ready": True,
                "prerendering": False,
                "disk_cached": False,
                "temp_dir": None,
                "error": None,
            }
        with self._lock:
            rendered = min(len(self._rendered_indices), total)
        return {
            "rendered": rendered,
            "total": total,
            "ready": (rendered >= total) and not self._prerender_active,
            "prerendering": self._prerender_active,
            "disk_cached": True,
            "temp_dir": str(self._disk_cache_dir),
            "error": self._prerender_error,
        }

    def prerender_all(
        self,
        *,
        workers: int | None = None,
        cache_dir: str | os.PathLike[str] | None = None,
        on_progress: Callable[[int, int], None] | None = None,
    ) -> Path:
        """Pre-render every frame PNG in parallel into a temp store on disk.

        Uses ThreadPoolExecutor with C++ zxing-cpp QR rasterization and fast
        grayscale PNG encoding (both release the GIL) for zero process-spawn
        latency and ~150 frames/sec throughput in both source and frozen binaries.
        """
        target_dir = self.attach_disk_cache(cache_dir)
        total = self.total_frames
        self._prerender_stop.clear()
        self._prerender_error = None
        self._prerender_active = True

        try:
            if self._external_encoder is not None:
                for idx in range(total):
                    if self._prerender_stop.is_set():
                        break
                    self._ensure_external_frame_rendered(idx, target_dir)
                    if on_progress is not None:
                        with self._lock:
                            done_count = len(self._rendered_indices)
                        on_progress(done_count, total)
                return target_dir

            pending_tasks = []
            already_done_indices: list[int] = []
            for idx, pf in enumerate(self.frames):
                if (target_dir / f"frame_{idx:06d}.png").is_file():
                    already_done_indices.append(idx)
                    continue
                pending_tasks.append(
                    (
                        idx,
                        pf.tile_packets,
                        self.profile,
                        self.geometry,
                        pf.file_name,
                        pf.encoded_path,
                        pf.file_size,
                        pf.file_sha256,
                        pf.compression,
                        self.batch_id,
                        self.source_frame_count,
                        total,
                        pf.repair_block,
                        str(target_dir),
                    )
                )

            with self._lock:
                self._rendered_indices.update(already_done_indices)
                done_count = len(self._rendered_indices)
            if on_progress is not None and done_count > 0:
                on_progress(done_count, total)

            if not pending_tasks:
                return target_dir

            cpu_count = os.cpu_count() or 2
            max_workers = workers if workers is not None else min(cpu_count, 8)
            max_workers = max(1, min(max_workers, len(pending_tasks)))

            if max_workers == 1 or len(pending_tasks) <= 2:
                for task in pending_tasks:
                    if self._prerender_stop.is_set():
                        break
                    rendered_idx = _render_single_frame_worker(task)
                    with self._lock:
                        self._rendered_indices.add(rendered_idx)
                        done_count = len(self._rendered_indices)
                    if on_progress is not None:
                        on_progress(done_count, total)
            else:
                # Submit frames sequentially in bounded batches so early frames
                # (0, 1, 2, ...) land on disk first while Pass-1 streaming plays.
                with ThreadPoolExecutor(max_workers=max_workers) as pool:
                    futures = [
                        pool.submit(_render_single_frame_worker, task)
                        for task in pending_tasks
                    ]
                    for fut in as_completed(futures):
                        if self._prerender_stop.is_set():
                            break
                        rendered_idx = fut.result()
                        with self._lock:
                            self._rendered_indices.add(rendered_idx)
                            done_count = len(self._rendered_indices)
                        if on_progress is not None:
                            on_progress(done_count, total)
        except Exception as exc:
            self._prerender_error = str(exc)
            raise
        finally:
            self._prerender_active = False

        return target_dir

    def start_background_prerender(
        self,
        *,
        workers: int | None = None,
        cache_dir: str | os.PathLike[str] | None = None,
        on_progress: Callable[[int, int], None] | None = None,
    ) -> Path:
        """Start parallel pre-rendering in a background daemon thread immediately."""
        target_dir = self.attach_disk_cache(cache_dir)
        self._prerender_active = True
        self._prerender_error = None

        def _runner() -> None:
            try:
                self.prerender_all(
                    workers=workers,
                    cache_dir=target_dir,
                    on_progress=on_progress,
                )
            except Exception:
                # Error recorded in self._prerender_error for /api/render-status
                pass

        t = threading.Thread(target=_runner, name="lightbeam-prerender", daemon=True)
        self._prerender_thread = t
        t.start()
        return target_dir

    def _ensure_external_frame_rendered(
        self, global_index: int, disk_dir: Path | None
    ) -> bytes:
        """Advance the stateful external optical encoder sequentially up to `global_index`."""
        assert self._external_encoder is not None
        with self._external_lock:
            while self._external_frames_emitted <= global_index:
                cur_idx = self._external_frames_emitted
                bgr = self._external_encoder.next_frame_bgr()
                ok, enc_buf = cv2.imencode(
                    ".png", bgr, [cv2.IMWRITE_PNG_COMPRESSION, 1]
                )
                if not ok:
                    raise RuntimeError(f"Failed to PNG-encode external frame {cur_idx}")
                png_bytes = enc_buf.tobytes()

                if disk_dir is not None:
                    dst = disk_dir / f"frame_{cur_idx:06d}.png"
                    tmp = dst.with_suffix(
                        f".png.tmp.{os.getpid()}.{threading.get_ident()}"
                    )
                    tmp.write_bytes(png_bytes)
                    os.replace(tmp, dst)
                    with self._lock:
                        self._rendered_indices.add(cur_idx)

                with self._lock:
                    self._png_cache[cur_idx] = png_bytes
                    while len(self._png_cache) > self._cache_size:
                        self._png_cache.popitem(last=False)

                self._external_frames_emitted += 1

        if disk_dir is not None:
            dst = disk_dir / f"frame_{global_index:06d}.png"
            if dst.is_file():
                return dst.read_bytes()
        with self._lock:
            cached = self._png_cache.get(global_index)
            if cached is not None:
                return cached
        raise RuntimeError(f"External frame {global_index} not available in cache")

    def close(self) -> None:
        """Stop any background pre-render thread and clean up temporary disk storage."""
        self._prerender_stop.set()
        if self._prerender_thread is not None and self._prerender_thread.is_alive():
            self._prerender_thread.join(timeout=5.0)
        self._prerender_thread = None
        if self._external_encoder is not None:
            try:
                self._external_encoder.close()
            except Exception:
                pass
            self._external_encoder = None
        if self._temp_dir is not None:
            try:
                self._temp_dir.cleanup()
            except OSError:
                pass
            self._temp_dir = None
            self._disk_cache_dir = None

    def render_frame_png(self, global_index: int) -> bytes:
        """Fetch pre-rendered PNG from temp store / LRU cache, or render on demand."""
        if not (0 <= global_index < len(self.frames)):
            raise IndexError(
                f"global_index {global_index} out of range [0, {len(self.frames)})"
            )
        disk_path = self.frame_cache_path(global_index)
        if disk_path is not None and disk_path.is_file():
            return disk_path.read_bytes()

        with self._lock:
            cached = self._png_cache.get(global_index)
            if cached is not None:
                self._png_cache.move_to_end(global_index)
                return cached

        if self._external_encoder is not None:
            return self._ensure_external_frame_rendered(global_index, self._disk_cache_dir)

        pf = self.frames[global_index]
        if pf.repair_block is not None:
            img = render_repair_frame_image(
                tile_packets=list(pf.tile_packets),
                repair=pf.repair_block,
                profile=self.profile,
                geometry=self.geometry,
                global_index=pf.global_index,
                total_beam_frames=self.total_frames,
            )
        else:
            img = render_frame_image(
                tile_packets=list(pf.tile_packets),
                profile=self.profile,
                geometry=self.geometry,
                file_name=pf.file_name,
                file_path=pf.encoded_path,
                file_size=pf.file_size,
                file_sha256=pf.file_sha256,
                compression=pf.compression,
                batch_id=self.batch_id,
                batch_frame_index=pf.global_index,
                batch_total_frames=self.source_frame_count,
            )
        buf = io.BytesIO()
        img.save(buf, format="PNG", compress_level=1)
        png_bytes = buf.getvalue()

        if disk_path is not None:
            try:
                tmp = disk_path.with_suffix(f".png.tmp.{os.getpid()}.{threading.get_ident()}")
                tmp.write_bytes(png_bytes)
                os.replace(tmp, disk_path)
                with self._lock:
                    self._rendered_indices.add(global_index)
            except OSError:
                pass

        with self._lock:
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
            "batch_id": f"{self.batch_id:08X}",
            "source_file_count": self.source_file_count,
            "encoded_file_count": len(self.files),
            "source_frame_count": self.source_frame_count,
            "repair_frame_count": self.repair_frame_count,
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
                    "batch_id": f"{self.batch_id:08X}",
                    "batch_frame_index": fr.global_index,
                    "batch_total_frames": self.source_frame_count,
                    "file_index": fr.file_index,
                    "file_name": fr.file_name,
                    "encoded_path": fr.encoded_path,
                    "frame_index": fr.frame_index,
                    "total_file_frames": fr.total_file_frames,
                    "transfer_id": f"{fr.transfer_id:08X}",
                    "is_repair": fr.is_repair,
                }
                for fr in self.frames
            ],
        }


def _derive_batch_id(prepared_list: list[PreparedFileFrames]) -> int:
    if len(prepared_list) == 1:
        return prepared_list[0].transfer_id
    h = hashlib.sha256()
    for prep in prepared_list:
        h.update(prep.file_path.encode("utf-8"))
        h.update(prep.file_sha256)
    h.update(os.urandom(8))
    bid = struct.unpack(">I", h.digest()[:4])[0]
    return bid if bid != 0 else 1


def build_beam_plan(
    inputs: list[str | os.PathLike[str]],
    *,
    mode: str = "per-file",
    profile_name: str = DEFAULT_PROFILE,
    width: int = MAX_IMAGE_WIDTH,
    height: int = MAX_IMAGE_HEIGHT,
    base_dir: str | os.PathLike[str] | None = None,
    encoded_path: str | None = None,
    include_globs: list[str] | None = None,
    exclude_globs: list[str] | None = None,
    use_default_ignores: bool = True,
    use_gitignore: bool | None = None,
    compress: bool = True,
    archive_name: str | None = None,
    repair_ratio: float = DEFAULT_REPAIR_RATIO,
    stripe_size: int = DEFAULT_STRIPE_SIZE,
) -> BeamPlan:
    """Create a BeamPlan from one or more files or codebase directories.

    Emits all M systematic LBF2 source frames first (0% overhead on a clean
    pass), followed by a finite, round-robin interleaved pool of LBR1
    inter-frame Reed-Solomon repair frames (controlled by ``repair_ratio`` and
    ``stripe_size``) so dropped frames are repaired immediately without waiting
    for another full playback loop.
    """
    if mode not in ("per-file", "archive"):
        raise ValueError(f"Unsupported mode {mode!r}; expected 'per-file' or 'archive'")

    specs = collect_source_files(
        inputs,
        base_dir=base_dir,
        encoded_path=encoded_path,
        include_globs=include_globs,
        exclude_globs=exclude_globs,
        use_default_ignores=use_default_ignores,
        use_gitignore=use_gitignore,
    )
    if not specs:
        raise ValueError("No files found to encode in the given input path(s)")

    # Delegate transparently to any installed external optical codec plugin when selected
    ext_match = get_external_profile(profile_name)
    if ext_match is not None:
        provider, ext_meta = ext_match
        if mode == "archive" or len(specs) > 1:
            raw_bytes = build_archive_bytes(specs)
            stem = archive_name or (Path(inputs[0]).resolve().name or "codebase")
            file_name = stem if stem.endswith(ARCHIVE_SUFFIX) else f"{stem}{ARCHIVE_SUFFIX}"
            enc_path_str = file_name
            effective_mode = "archive"
        else:
            spec0 = specs[0]
            raw_bytes = spec0.disk_path.read_bytes()
            file_name = spec0.file_name
            enc_path_str = spec0.encoded_path
            effective_mode = "per-file"

        ext_enc = provider.create_encoder(
            str(ext_meta["name"]), file_name, enc_path_str, raw_bytes
        )
        source_frames = max(1, int(ext_enc.source_frames))
        repair_frames = (
            max(1, int(math.ceil(source_frames * max(0.0, float(repair_ratio)))))
            if repair_ratio > 0.0
            else 0
        )
        total_frames = source_frames + repair_frames
        digest = hashlib.sha256(raw_bytes).digest()
        batch_id = struct.unpack(">I", digest[:4])[0] or 1

        shim_profile = Profile(
            name=str(ext_meta["name"]),
            description=str(ext_meta.get("description", provider.display_name)),
            cols=1,
            rows=1,
            qr_version=1,
            error_correction=0,
            ecc_label="EXT",
            quiet_modules=0,
            parity_tiles=0,
            alphanum_capacity=0,
            channels=3,
        )
        shim_geom = CanvasGeometry(
            width=int(ext_enc.width),
            height=int(ext_enc.height),
            fiducial_centers=((0.0, 0.0), (0.0, 0.0), (0.0, 0.0), (0.0, 0.0)),
            fiducial_boxes=((0, 0, 0, 0), (0, 0, 0, 0), (0, 0, 0, 0), (0, 0, 0, 0)),
            tiles=(),
            box_size=1,
        )
        ext_planned_files = [
            PlannedFile(
                file_index=0,
                file_name=file_name,
                encoded_path=enc_path_str,
                file_size=len(raw_bytes),
                sha256_hex=digest.hex(),
                transfer_id=batch_id,
                start_global_frame=0,
                frame_count=source_frames,
                compression=1,
            )
        ]
        ext_planned_frames = [
            PlannedFrame(
                global_index=i,
                file_index=0 if i < source_frames else -1,
                file_name=file_name if i < source_frames else f"[REPAIR {i - source_frames + 1}/{repair_frames}]",
                encoded_path=enc_path_str if i < source_frames else f"[REPAIR {i - source_frames + 1}/{repair_frames}]",
                file_size=len(raw_bytes),
                file_sha256=digest,
                transfer_id=batch_id,
                frame_index=i,
                total_file_frames=source_frames,
                compression=1,
                tile_packets=(),
                batch_id=batch_id,
                batch_total_frames=source_frames,
                is_repair=(i >= source_frames),
                repair_block=None,
            )
            for i in range(total_frames)
        ]
        return BeamPlan(
            profile=shim_profile,
            geometry=shim_geom,
            mode=effective_mode,
            files=ext_planned_files,
            frames=ext_planned_frames,
            source_file_count=len(specs),
            batch_id=batch_id,
            source_frame_count=source_frames,
            repair_frame_count=repair_frames,
            external_encoder=ext_enc,
        )

    profile = get_profile(profile_name)
    geometry = compute_canvas_geometry(profile, width=width, height=height)
    reserve_repair = repair_ratio > 0.0

    planned_files: list[PlannedFile] = []
    planned_frames: list[PlannedFrame] = []
    source_raw_blocks: list[bytes] = []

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

        prepared = prepare_file_frames(
            raw_bytes=raw_archive,
            file_name=arc_filename,
            file_path=arc_filename,
            data_tiles=profile.data_tiles,
            max_tile_bytes=profile.max_tile_bytes,
            compress=False,  # Already gzip-compressed
            reserve_repair_overhead=reserve_repair,
        )
        batch_id = prepared.transfer_id
        batch_total_source = prepared.total_frames
        frame_tiles, raw_blocks = pack_prepared_file_frames_with_blocks(
            prepared=prepared,
            data_tiles=profile.data_tiles,
            parity_tiles=profile.parity_tiles,
            batch_id=batch_id,
            batch_start_index=0,
            batch_total_frames=batch_total_source,
        )
        source_raw_blocks.extend(raw_blocks)
        planned_files.append(
            PlannedFile(
                file_index=0,
                file_name=arc_filename,
                encoded_path=arc_filename,
                file_size=prepared.file_size,
                sha256_hex=prepared.file_sha256.hex(),
                transfer_id=prepared.transfer_id,
                start_global_frame=0,
                frame_count=batch_total_source,
                compression=prepared.compression,
            )
        )
        for f_idx, tiles in enumerate(frame_tiles):
            planned_frames.append(
                PlannedFrame(
                    global_index=f_idx,
                    file_index=0,
                    file_name=arc_filename,
                    encoded_path=arc_filename,
                    file_size=prepared.file_size,
                    file_sha256=prepared.file_sha256,
                    transfer_id=prepared.transfer_id,
                    frame_index=f_idx,
                    total_file_frames=batch_total_source,
                    compression=prepared.compression,
                    tile_packets=tuple(tiles),
                    batch_id=batch_id,
                    batch_total_frames=batch_total_source,
                )
            )
    else:
        # Pass 1: chunk every selected file so we know the exact whole-set source total
        prepared_list: list[PreparedFileFrames] = []
        for spec in specs:
            raw_bytes = spec.disk_path.read_bytes()
            prepared_list.append(
                prepare_file_frames(
                    raw_bytes=raw_bytes,
                    file_name=spec.file_name,
                    file_path=spec.encoded_path,
                    data_tiles=profile.data_tiles,
                    max_tile_bytes=profile.max_tile_bytes,
                    compress=compress,
                    reserve_repair_overhead=reserve_repair,
                )
            )

        batch_total_source = sum(p.total_frames for p in prepared_list)
        batch_id = _derive_batch_id(prepared_list)

        # Pass 2: stamp every source frame with its sequential set number (0 .. M - 1)
        global_offset = 0
        for file_idx, prepared in enumerate(prepared_list):
            frame_tiles, raw_blocks = pack_prepared_file_frames_with_blocks(
                prepared=prepared,
                data_tiles=profile.data_tiles,
                parity_tiles=profile.parity_tiles,
                batch_id=batch_id,
                batch_start_index=global_offset,
                batch_total_frames=batch_total_source,
            )
            source_raw_blocks.extend(raw_blocks)
            planned_files.append(
                PlannedFile(
                    file_index=file_idx,
                    file_name=prepared.file_name,
                    encoded_path=prepared.file_path,
                    file_size=prepared.file_size,
                    sha256_hex=prepared.file_sha256.hex(),
                    transfer_id=prepared.transfer_id,
                    start_global_frame=global_offset,
                    frame_count=prepared.total_frames,
                    compression=prepared.compression,
                )
            )
            for f_idx, tiles in enumerate(frame_tiles):
                planned_frames.append(
                    PlannedFrame(
                        global_index=global_offset + f_idx,
                        file_index=file_idx,
                        file_name=prepared.file_name,
                        encoded_path=prepared.file_path,
                        file_size=prepared.file_size,
                        file_sha256=prepared.file_sha256,
                        transfer_id=prepared.transfer_id,
                        frame_index=f_idx,
                        total_file_frames=prepared.total_frames,
                        compression=prepared.compression,
                        tile_packets=tuple(tiles),
                        batch_id=batch_id,
                        batch_total_frames=batch_total_source,
                    )
                )
            global_offset += prepared.total_frames

    # Pass 3: append finite round-robin inter-frame LBR1 repair frames
    repair_items = build_interframe_repair_frames(
        source_raw_blocks,
        batch_id=batch_id,
        data_tiles=profile.data_tiles,
        parity_tiles=profile.parity_tiles,
        repair_ratio=repair_ratio,
        stripe_size=stripe_size,
    )
    for r_idx, (rb, r_tiles) in enumerate(repair_items):
        sample_pkt = r_tiles[0]
        label = (
            f"[REPAIR S{rb.stripe_id + 1} "
            f"R{rb.repair_index + 1}/{rb.stripe_parity_count}]"
        )
        planned_frames.append(
            PlannedFrame(
                global_index=len(planned_frames),
                file_index=-1,
                file_name=label,
                encoded_path=label,
                file_size=len(rb.payload),
                file_sha256=b"\x00" * 32,
                transfer_id=sample_pkt.transfer_id,
                frame_index=sample_pkt.frame_index,
                total_file_frames=sample_pkt.total_frames,
                compression=0,
                tile_packets=tuple(r_tiles),
                batch_id=batch_id,
                batch_total_frames=batch_total_source,
                is_repair=True,
                repair_block=rb,
            )
        )

    return BeamPlan(
        profile=profile,
        geometry=geometry,
        mode=mode,
        files=planned_files,
        frames=planned_frames,
        source_file_count=len(specs),
        batch_id=batch_id,
        source_frame_count=batch_total_source,
        repair_frame_count=len(repair_items),
    )


def export_beam_plan(
    plan: BeamPlan,
    output_dir: str | os.PathLike[str],
    *,
    generate_viewer: bool = False,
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
    if generate_viewer and written:
        if len(plan.files) == 1:
            f0 = plan.files[0]
            viewer_name = f0.file_name
            viewer_label = f0.encoded_path
            viewer_tid = f0.transfer_id
        else:
            viewer_name = f"beam_{plan.batch_id:08X}"
            viewer_label = f"{plan.source_file_count} file(s) ({plan.mode})"
            viewer_tid = plan.batch_id
        write_slideshow_viewer(
            out_dir,
            written,
            file_name=viewer_name,
            file_path=viewer_label,
            transfer_id=viewer_tid,
        )
    return written


@dataclass(frozen=True)
class VideoExportResult:
    """Summary of exporting a BeamPlan as a playable optical video file."""

    output_path: Path
    total_unique_frames: int
    loops: int
    fps: float
    duration_seconds: float
    width: int
    height: int
    encoder: str


def _encode_video_ffmpeg(
    ffmpeg_bin: str,
    frame_paths: list[Path],
    output_path: Path,
    *,
    width: int,
    height: int,
    fps: float,
    loops: int,
) -> str:
    import cv2

    # Ensure even dimensions for yuv420p H.264 compatibility
    out_w = width - (width % 2)
    out_h = height - (height % 2)
    ext = output_path.suffix.lower()
    # Emit a standard 30 fps CFR stream when slide fps < 30 so every media player
    # (QuickTime, Windows Media Player, VLC, mobile players) plays at exact speed.
    out_fps = max(fps, 30.0) if fps < 30.0 else fps

    cmd: list[str] = [
        ffmpeg_bin,
        "-y",
        "-loglevel",
        "error",
        "-f",
        "rawvideo",
        "-vcodec",
        "rawvideo",
        "-pix_fmt",
        "bgr24",
        "-s",
        f"{out_w}x{out_h}",
        "-framerate",
        f"{fps:.6f}",
        "-i",
        "-",
    ]
    if ext == ".webm":
        cmd.extend(["-c:v", "libvpx-vp9", "-crf", "16", "-b:v", "0", "-pix_fmt", "yuv420p"])
        enc_label = "ffmpeg-vp9"
    else:
        cmd.extend(
            [
                "-c:v",
                "libx264",
                "-preset",
                "fast",
                "-crf",
                "12",
                "-tune",
                "stillimage",
                "-pix_fmt",
                "yuv420p",
            ]
        )
        if ext in (".mp4", ".mov", ".m4v"):
            cmd.extend(["-movflags", "+faststart"])
        enc_label = "ffmpeg-libx264"

    cmd.extend(["-r", f"{out_fps:.6f}", str(output_path)])

    proc = subprocess.Popen(
        cmd,
        stdin=subprocess.PIPE,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
    )
    assert proc.stdin is not None
    try:
        cached_raw: list[bytes] = []
        for fp in frame_paths:
            bgr = cv2.imread(str(fp), cv2.IMREAD_COLOR)
            if bgr is None:
                raise RuntimeError(f"Failed to read pre-rendered PNG: {fp}")
            if bgr.shape[1] != out_w or bgr.shape[0] != out_h:
                bgr = cv2.resize(bgr, (out_w, out_h), interpolation=cv2.INTER_NEAREST)
            raw = bgr.tobytes()
            proc.stdin.write(raw)
            if loops > 1:
                cached_raw.append(raw)
        for _ in range(loops - 1):
            for raw in cached_raw:
                proc.stdin.write(raw)
        proc.stdin.close()
        stderr_out = proc.stderr.read().decode("utf-8", errors="replace") if proc.stderr else ""
        ret = proc.wait()
        if ret != 0:
            raise RuntimeError(f"ffmpeg exited with code {ret}: {stderr_out.strip()}")
    except Exception:
        try:
            proc.kill()
        except OSError:
            pass
        proc.wait()
        raise
    return enc_label


def _encode_video_opencv(
    frame_paths: list[Path],
    output_path: Path,
    *,
    width: int,
    height: int,
    fps: float,
    loops: int,
) -> str:
    import cv2

    ext = output_path.suffix.lower()
    # Emit a >=24 fps CFR stream when slide fps < 24 (matching _encode_video_ffmpeg)
    # so media players play smoothly and consecutive frames per slide stay stable.
    repeat = max(1, int(round(24.0 / fps))) if fps < 24.0 else 1
    out_fps = float(fps) * repeat
    fourcc_candidates = (
        [("MJPG", "opencv-mjpg")]
        if ext == ".avi"
        else [("mp4v", "opencv-mp4v"), ("MJPG", "opencv-mjpg")]
    )
    writer = None
    enc_label = ""
    for code, label in fourcc_candidates:
        w_try = cv2.VideoWriter(
            str(output_path),
            cv2.VideoWriter_fourcc(*code),
            out_fps,
            (width, height),
        )
        if w_try.isOpened():
            writer = w_try
            enc_label = label
            break
        w_try.release()

    if writer is None:
        raise RuntimeError(
            f"OpenCV VideoWriter failed to open {output_path.name}; "
            "install ffmpeg or use an .avi / .mp4 output path."
        )

    try:
        cached_bgr = []
        for fp in frame_paths:
            bgr = cv2.imread(str(fp), cv2.IMREAD_COLOR)
            if bgr is None:
                raise RuntimeError(f"Failed to read pre-rendered PNG: {fp}")
            if bgr.shape[1] != width or bgr.shape[0] != height:
                bgr = cv2.resize(bgr, (width, height), interpolation=cv2.INTER_NEAREST)
            for _ in range(repeat):
                writer.write(bgr)
            if loops > 1:
                cached_bgr.append(bgr)
        for _ in range(loops - 1):
            for bgr in cached_bgr:
                for _ in range(repeat):
                    writer.write(bgr)
    finally:
        writer.release()

    return enc_label


def export_beam_video(
    plan: BeamPlan,
    output_path: str | os.PathLike[str],
    *,
    fps: float = 5.0,
    loops: int = 2,
    workers: int | None = None,
    prefer_ffmpeg: bool = True,
) -> VideoExportResult:
    """Export every frame of a BeamPlan into a crisp, playable optical video file.

    Pre-renders all frames in parallel into a temporary store and encodes them
    at ``fps`` slides/second repeated ``loops`` times (so capture clients can
    start mid-playback and recover any skipped frame on subsequent loops).
    Uses ``ffmpeg`` (high-quality H.264 CRF 12 / stillimage) when available on
    PATH, falling back seamlessly to OpenCV ``VideoWriter``.
    """
    if not (0.1 <= fps <= 60.0):
        raise ValueError(f"fps must be between 0.1 and 60.0, got {fps}")
    if loops < 1:
        raise ValueError(f"loops must be >= 1, got {loops}")

    out_path = Path(output_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)

    had_disk_cache = plan._disk_cache_dir is not None
    try:
        cache_dir = plan.prerender_all(workers=workers)
        frame_paths = [cache_dir / f"frame_{i:06d}.png" for i in range(plan.total_frames)]

        width = plan.geometry.width
        height = plan.geometry.height
        ffmpeg_bin = shutil.which("ffmpeg") if prefer_ffmpeg else None

        if ffmpeg_bin is not None:
            try:
                encoder = _encode_video_ffmpeg(
                    ffmpeg_bin,
                    frame_paths,
                    out_path,
                    width=width,
                    height=height,
                    fps=fps,
                    loops=loops,
                )
            except Exception:
                encoder = _encode_video_opencv(
                    frame_paths,
                    out_path,
                    width=width,
                    height=height,
                    fps=fps,
                    loops=loops,
                )
        else:
            encoder = _encode_video_opencv(
                frame_paths,
                out_path,
                width=width,
                height=height,
                fps=fps,
                loops=loops,
            )
    finally:
        if not had_disk_cache:
            plan.close()

    duration = (plan.total_frames * loops) / float(fps)
    return VideoExportResult(
        output_path=out_path,
        total_unique_frames=plan.total_frames,
        loops=loops,
        fps=float(fps),
        duration_seconds=duration,
        width=plan.geometry.width,
        height=plan.geometry.height,
        encoder=encoder,
    )
