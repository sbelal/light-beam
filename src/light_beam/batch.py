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
import os
import re
import struct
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
from .protocol import (
    PreparedFileFrames,
    TilePacket,
    normalize_encoded_path,
    pack_prepared_file_frames,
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
    batch_id: int = 0
    batch_total_frames: int = 1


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
        batch_id: int = 0,
        cache_size: int = 32,
    ) -> None:
        self.profile = profile
        self.geometry = geometry
        self.mode = mode
        self.files = files
        self.frames = frames
        self.source_file_count = source_file_count
        self.batch_id = batch_id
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
            batch_id=self.batch_id,
            batch_frame_index=pf.global_index,
            batch_total_frames=self.total_frames,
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
            "batch_id": f"{self.batch_id:08X}",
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
                    "batch_id": f"{self.batch_id:08X}",
                    "batch_frame_index": fr.global_index,
                    "batch_total_frames": self.total_frames,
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
    include_globs: list[str] | None = None,
    exclude_globs: list[str] | None = None,
    use_default_ignores: bool = True,
    use_gitignore: bool | None = None,
    compress: bool = True,
    archive_name: str | None = None,
) -> BeamPlan:
    """Create a BeamPlan from one or more files or codebase directories.

    Every frame across the entire set is counted ahead of time and stamped with a
    shared ``batch_id``, its 0-based sequential set index (``0 .. total - 1``),
    and ``batch_total_frames`` so capture clients can join mid-playback, loop
    around, and recover any missed images reliably.
    """
    if mode not in ("per-file", "archive"):
        raise ValueError(f"Unsupported mode {mode!r}; expected 'per-file' or 'archive'")

    specs = collect_source_files(
        inputs,
        base_dir=base_dir,
        include_globs=include_globs,
        exclude_globs=exclude_globs,
        use_default_ignores=use_default_ignores,
        use_gitignore=use_gitignore,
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

        prepared = prepare_file_frames(
            raw_bytes=raw_archive,
            file_name=arc_filename,
            file_path=arc_filename,
            data_tiles=profile.data_tiles,
            max_tile_bytes=profile.max_tile_bytes,
            compress=False,  # Already gzip-compressed
        )
        batch_id = prepared.transfer_id
        batch_total_frames = prepared.total_frames
        frame_tiles = pack_prepared_file_frames(
            prepared=prepared,
            data_tiles=profile.data_tiles,
            parity_tiles=profile.parity_tiles,
            batch_id=batch_id,
            batch_start_index=0,
            batch_total_frames=batch_total_frames,
        )
        planned_files.append(
            PlannedFile(
                file_index=0,
                file_name=arc_filename,
                encoded_path=arc_filename,
                file_size=prepared.file_size,
                sha256_hex=prepared.file_sha256.hex(),
                transfer_id=prepared.transfer_id,
                start_global_frame=0,
                frame_count=batch_total_frames,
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
                    total_file_frames=batch_total_frames,
                    compression=prepared.compression,
                    tile_packets=tuple(tiles),
                    batch_id=batch_id,
                    batch_total_frames=batch_total_frames,
                )
            )
    else:
        # Pass 1: chunk every selected file so we know the exact whole-set frame total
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
                )
            )

        batch_total_frames = sum(p.total_frames for p in prepared_list)
        batch_id = _derive_batch_id(prepared_list)

        # Pass 2: stamp every frame with its sequential set number (0 .. batch_total_frames - 1)
        global_offset = 0
        for file_idx, prepared in enumerate(prepared_list):
            frame_tiles = pack_prepared_file_frames(
                prepared=prepared,
                data_tiles=profile.data_tiles,
                parity_tiles=profile.parity_tiles,
                batch_id=batch_id,
                batch_start_index=global_offset,
                batch_total_frames=batch_total_frames,
            )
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
                        batch_total_frames=batch_total_frames,
                    )
                )
            global_offset += prepared.total_frames

    return BeamPlan(
        profile=profile,
        geometry=geometry,
        mode=mode,
        files=planned_files,
        frames=planned_frames,
        source_file_count=len(specs),
        batch_id=batch_id,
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
