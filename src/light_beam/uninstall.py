"""Cross-platform complete uninstaller and temp-file scrubber for light-beam.

Removes:
  - Standalone light-beam executables (Windows %LOCALAPPDATA%\\light-beam\\light-beam.exe,
    Linux/macOS ~/.local/bin/light-beam, /usr/local/bin/light-beam, or active frozen binary)
  - Windows User PATH entry for the light-beam install directory
  - All temporary files, cached frame directories, TLS cert dirs, unpack job dirs, and
    installer leftovers in the OS temp folder (lightbeam_*, light-beam-*, light_beam_*)
  - Any user cache/config/data directories created for light-beam
  - Optionally the Python pip package when installed via pip (non-frozen)
"""

from __future__ import annotations

import ctypes
import importlib.metadata
import os
import platform
import shutil
import stat
import subprocess
import sys
import tempfile
from dataclasses import dataclass, field
from pathlib import Path

TEMP_PREFIXES: tuple[str, ...] = (
    "lightbeam_",
    "light-beam-",
    "light_beam_",
)


@dataclass
class UninstallPlan:
    """Discovered light-beam files, directories, and OS entries to remove."""

    temp_paths: list[Path] = field(default_factory=list)
    data_dirs: list[Path] = field(default_factory=list)
    binary_paths: list[Path] = field(default_factory=list)
    windows_path_entries: list[str] = field(default_factory=list)
    pip_installed: bool = False
    estimated_bytes: int = 0

    @property
    def has_anything(self) -> bool:
        return bool(
            self.temp_paths
            or self.data_dirs
            or self.binary_paths
            or self.windows_path_entries
            or self.pip_installed
        )


@dataclass
class UninstallReport:
    """Execution summary returned by `perform_uninstall`."""

    dry_run: bool
    temp_only: bool
    removed_temp_paths: list[Path] = field(default_factory=list)
    removed_data_dirs: list[Path] = field(default_factory=list)
    removed_binaries: list[Path] = field(default_factory=list)
    deferred_windows_paths: list[Path] = field(default_factory=list)
    removed_path_entries: list[str] = field(default_factory=list)
    pip_uninstalled: bool = False
    freed_bytes: int = 0
    errors: list[str] = field(default_factory=list)


def _path_size_bytes(path: Path) -> int:
    """Compute disk usage for a file or directory without following symlinks."""
    try:
        if path.is_symlink() or path.is_file():
            return path.lstat().st_size
        if path.is_dir():
            total = 0
            for root, _dirs, files in os.walk(path, followlinks=False):
                for fname in files:
                    fpath = Path(root) / fname
                    try:
                        total += fpath.lstat().st_size
                    except OSError:
                        pass
            return total
    except OSError:
        return 0
    return 0


def _handle_remove_readonly(func, path, _exc_info) -> None:
    """Clear read-only attributes on Windows before retrying unlink/rmdir."""
    try:
        os.chmod(path, stat.S_IWRITE | stat.S_IREAD)
        func(path)
    except OSError:
        pass


def _delete_path(path: Path) -> None:
    if path.is_symlink() or path.is_file():
        try:
            os.chmod(path, stat.S_IWRITE | stat.S_IREAD)
        except OSError:
            pass
        path.unlink(missing_ok=True)
    elif path.is_dir():
        shutil.rmtree(path, onerror=_handle_remove_readonly)


def _is_lightbeam_temp_name(name: str) -> bool:
    lower = name.lower()
    return any(lower.startswith(prefix) for prefix in TEMP_PREFIXES)


def discover_temp_paths(temp_root: Path | None = None) -> list[Path]:
    """Return every light-beam temporary directory or file inside `temp_root`."""
    root = Path(temp_root) if temp_root is not None else Path(tempfile.gettempdir())
    if not root.is_dir():
        return []
    found: list[Path] = []
    try:
        for entry in sorted(root.iterdir(), key=lambda p: p.name.lower()):
            if _is_lightbeam_temp_name(entry.name):
                found.append(entry)
    except OSError:
        pass
    return found


def _default_install_candidates(
    *,
    system: str,
    home_dir: Path,
    local_app_data: Path | None,
    custom_install_dir: Path | None,
    frozen_executable: Path | None,
) -> tuple[list[Path], list[Path]]:
    """Return (candidate_binaries, candidate_data_dirs) for the given OS."""
    binaries: list[Path] = []
    data_dirs: list[Path] = []

    if frozen_executable is not None:
        binaries.append(frozen_executable)

    if custom_install_dir is not None:
        exe_name = "light-beam.exe" if system == "windows" else "light-beam"
        binaries.append(custom_install_dir / exe_name)
        if custom_install_dir.name.lower() == "light-beam":
            data_dirs.append(custom_install_dir)

    if system == "windows":
        if local_app_data is not None:
            win_dir = local_app_data / "light-beam"
            binaries.append(win_dir / "light-beam.exe")
            data_dirs.append(win_dir)
        roaming = os.environ.get("APPDATA")
        if roaming:
            data_dirs.append(Path(roaming) / "light-beam")
    elif system == "darwin":
        binaries.append(home_dir / ".local" / "bin" / "light-beam")
        binaries.append(Path("/usr/local/bin/light-beam"))
        data_dirs.append(home_dir / "Library" / "Caches" / "light-beam")
        data_dirs.append(home_dir / "Library" / "Application Support" / "light-beam")
        data_dirs.append(home_dir / ".light-beam")
    else:
        binaries.append(home_dir / ".local" / "bin" / "light-beam")
        binaries.append(Path("/usr/local/bin/light-beam"))
        xdg_cache = Path(os.environ.get("XDG_CACHE_HOME", str(home_dir / ".cache")))
        xdg_config = Path(os.environ.get("XDG_CONFIG_HOME", str(home_dir / ".config")))
        xdg_data = Path(os.environ.get("XDG_DATA_HOME", str(home_dir / ".local" / "share")))
        data_dirs.extend(
            [
                xdg_cache / "light-beam",
                xdg_config / "light-beam",
                xdg_data / "light-beam",
                home_dir / ".light-beam",
            ]
        )

    return binaries, data_dirs


def _dedupe_existing(paths: list[Path]) -> list[Path]:
    seen: set[str] = set()
    out: list[Path] = []
    for p in paths:
        try:
            exists = p.exists() or p.is_symlink()
        except OSError:
            exists = False
        if not exists:
            continue
        try:
            key = os.path.normcase(str(p.resolve()))
        except OSError:
            key = os.path.normcase(str(p))
        if key not in seen:
            seen.add(key)
            out.append(p)
    return out


def _inspect_windows_user_path(target_dirs: list[Path]) -> list[str]:
    """Return matching light-beam entries currently present in Windows HKCU\\Environment\\Path."""
    if platform.system().lower() != "windows":
        return []
    try:
        import winreg
    except ImportError:
        return []

    target_norms = {
        os.path.normcase(os.path.normpath(str(d))) for d in target_dirs
    }
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment", 0, winreg.KEY_READ) as key:
            raw_val, _reg_type = winreg.QueryValueEx(key, "Path")
    except OSError:
        return []

    if not isinstance(raw_val, str):
        return []

    matches: list[str] = []
    for part in raw_val.split(";"):
        clean = part.strip()
        if not clean:
            continue
        expanded = os.path.expandvars(clean)
        norm = os.path.normcase(os.path.normpath(expanded))
        if norm in target_norms or norm.endswith(os.path.normcase(os.path.sep + "light-beam")):
            matches.append(clean)
    return matches


def _remove_windows_user_path_entries(entries_to_remove: list[str]) -> list[str]:
    """Remove matching entries from HKCU\\Environment\\Path and broadcast WM_SETTINGCHANGE."""
    if not entries_to_remove or platform.system().lower() != "windows":
        return []
    try:
        import winreg
    except ImportError:
        return []

    remove_norms = {
        os.path.normcase(os.path.normpath(os.path.expandvars(e))) for e in entries_to_remove
    }
    try:
        with winreg.OpenKey(
            winreg.HKEY_CURRENT_USER,
            "Environment",
            0,
            winreg.KEY_READ | winreg.KEY_SET_VALUE,
        ) as key:
            raw_val, reg_type = winreg.QueryValueEx(key, "Path")
            if not isinstance(raw_val, str):
                return []
            kept: list[str] = []
            removed: list[str] = []
            for part in raw_val.split(";"):
                clean = part.strip()
                if not clean:
                    continue
                norm = os.path.normcase(os.path.normpath(os.path.expandvars(clean)))
                if norm in remove_norms:
                    removed.append(clean)
                else:
                    kept.append(clean)
            if removed:
                winreg.SetValueEx(key, "Path", 0, reg_type, ";".join(kept))
    except OSError:
        return []

    if removed:
        try:
            HWND_BROADCAST = 0xFFFF
            WM_SETTINGCHANGE = 0x001A
            SMTO_ABORTIFHUNG = 0x0002
            ctypes.windll.user32.SendMessageTimeoutW(  # type: ignore[attr-defined]
                HWND_BROADCAST,
                WM_SETTINGCHANGE,
                0,
                "Environment",
                SMTO_ABORTIFHUNG,
                2000,
                None,
            )
        except Exception:
            pass
    return removed


def _is_pip_installed() -> bool:
    if getattr(sys, "frozen", False):
        return False
    try:
        importlib.metadata.distribution("light-beam")
        return True
    except importlib.metadata.PackageNotFoundError:
        return False


def _schedule_windows_self_delete(paths_to_delete: list[Path]) -> None:
    """Spawn a detached hidden cmd.exe process to remove the running .exe after exit."""
    commands: list[str] = ["ping -n 3 127.0.0.1 >nul"]
    for p in paths_to_delete:
        escaped = str(p).replace('"', '""')
        if p.is_dir():
            commands.append(f'rmdir /s /q "{escaped}" >nul 2>&1')
        else:
            commands.append(f'del /f /q "{escaped}" >nul 2>&1')
    cmdline = " & ".join(commands)
    creationflags = 0
    creationflags |= getattr(subprocess, "DETACHED_PROCESS", 0x00000008)
    creationflags |= getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
    subprocess.Popen(
        ["cmd.exe", "/c", cmdline],
        cwd=tempfile.gettempdir(),
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        stdin=subprocess.DEVNULL,
        close_fds=True,
        creationflags=creationflags,
    )


def discover_uninstall_targets(
    *,
    temp_root: Path | None = None,
    install_dir: Path | None = None,
    home_dir: Path | None = None,
    include_system_install: bool = True,
    temp_only: bool = False,
    check_pip: bool = True,
    check_windows_path: bool = True,
) -> UninstallPlan:
    """Discover all light-beam artifacts, temp files, binaries, and PATH entries."""
    plan = UninstallPlan()
    plan.temp_paths = discover_temp_paths(temp_root=temp_root)

    if not temp_only:
        system = platform.system().lower()
        resolved_home = Path(home_dir) if home_dir is not None else Path.home()
        local_app_data: Path | None = None
        if include_system_install and system == "windows":
            raw_lad = os.environ.get("LOCALAPPDATA")
            if raw_lad:
                local_app_data = Path(raw_lad)

        env_install = os.environ.get("LIGHT_BEAM_INSTALL_DIR") if include_system_install else None
        custom_dir = install_dir or (Path(env_install) if env_install else None)
        frozen_exe = (
            Path(sys.executable).resolve()
            if (include_system_install and getattr(sys, "frozen", False))
            else None
        )

        if include_system_install:
            cand_bins, cand_dirs = _default_install_candidates(
                system=system,
                home_dir=resolved_home,
                local_app_data=local_app_data,
                custom_install_dir=custom_dir,
                frozen_executable=frozen_exe,
            )
        else:
            cand_bins = []
            cand_dirs = []
            if custom_dir is not None:
                exe_name = "light-beam.exe" if system == "windows" else "light-beam"
                cand_bins.append(custom_dir / exe_name)
                cand_dirs.append(custom_dir)

        plan.binary_paths = _dedupe_existing(cand_bins)
        plan.data_dirs = _dedupe_existing(cand_dirs)

        if check_windows_path and system == "windows":
            path_targets = list(plan.data_dirs)
            if local_app_data is not None:
                path_targets.append(local_app_data / "light-beam")
            if custom_dir is not None:
                path_targets.append(custom_dir)
            plan.windows_path_entries = _inspect_windows_user_path(path_targets)

        if check_pip and include_system_install:
            plan.pip_installed = _is_pip_installed()

    # Estimate bytes without double-counting binaries inside data_dirs
    counted: set[str] = set()
    total_bytes = 0
    for group in (plan.temp_paths, plan.data_dirs, plan.binary_paths):
        for p in group:
            try:
                resolved = p.resolve()
            except OSError:
                resolved = p
            key = os.path.normcase(str(resolved))
            if key in counted:
                continue
            # Skip binary if its parent directory is already counted
            if any(
                key.startswith(parent_key + os.sep)
                for parent_key in counted
            ):
                continue
            counted.add(key)
            total_bytes += _path_size_bytes(p)
    plan.estimated_bytes = total_bytes
    return plan


def perform_uninstall(
    plan: UninstallPlan,
    *,
    dry_run: bool = False,
    temp_only: bool = False,
    uninstall_pip: bool = True,
    modify_windows_path: bool = True,
) -> UninstallReport:
    """Execute the discovered `UninstallPlan` safely."""
    report = UninstallReport(
        dry_run=dry_run,
        temp_only=temp_only,
        freed_bytes=plan.estimated_bytes,
    )

    if dry_run:
        report.removed_temp_paths = list(plan.temp_paths)
        if not temp_only:
            report.removed_data_dirs = list(plan.data_dirs)
            report.removed_binaries = list(plan.binary_paths)
            report.removed_path_entries = list(plan.windows_path_entries)
            report.pip_uninstalled = bool(plan.pip_installed and uninstall_pip)
        return report

    # 1. Remove all temporary directories and files
    for tp in plan.temp_paths:
        try:
            _delete_path(tp)
            report.removed_temp_paths.append(tp)
        except OSError as exc:
            report.errors.append(f"Could not remove temp path {tp}: {exc}")

    if temp_only:
        return report

    # 2. Clean Windows User PATH entries
    if modify_windows_path and plan.windows_path_entries:
        report.removed_path_entries = _remove_windows_user_path_entries(
            plan.windows_path_entries
        )

    is_windows = platform.system().lower() == "windows"
    is_frozen = bool(getattr(sys, "frozen", False))
    running_exe = Path(sys.executable).resolve() if is_frozen else None
    deferred_win: list[Path] = []

    # 3. Remove binaries
    for bp in plan.binary_paths:
        try:
            bp_resolved = bp.resolve()
        except OSError:
            bp_resolved = bp
        if is_windows and running_exe is not None and (
            os.path.normcase(str(bp_resolved)) == os.path.normcase(str(running_exe))
        ):
            deferred_win.append(bp_resolved)
            continue
        try:
            _delete_path(bp)
            report.removed_binaries.append(bp)
        except OSError as exc:
            if is_windows:
                deferred_win.append(bp_resolved)
            else:
                report.errors.append(f"Could not remove binary {bp}: {exc}")

    # 4. Remove install / data directories
    for dd in plan.data_dirs:
        try:
            dd_resolved = dd.resolve()
        except OSError:
            dd_resolved = dd
        # If the running frozen Windows binary lives inside this directory, defer removing it
        if is_windows and running_exe is not None:
            dd_norm = os.path.normcase(str(dd_resolved))
            exe_norm = os.path.normcase(str(running_exe))
            if exe_norm == dd_norm or exe_norm.startswith(dd_norm + os.sep):
                deferred_win.append(dd_resolved)
                continue
        if not dd.exists():
            report.removed_data_dirs.append(dd)
            continue
        try:
            _delete_path(dd)
            report.removed_data_dirs.append(dd)
        except OSError as exc:
            if is_windows:
                deferred_win.append(dd_resolved)
            else:
                report.errors.append(f"Could not remove directory {dd}: {exc}")

    # 5. Launch detached Windows self-cleanup helper if the running binary was locked
    if deferred_win:
        # Delete files first, then parent directories
        deferred_sorted = sorted(deferred_win, key=lambda p: (p.is_dir(), -len(str(p))))
        try:
            _schedule_windows_self_delete(deferred_sorted)
            report.deferred_windows_paths = deferred_sorted
        except OSError as exc:
            report.errors.append(f"Could not schedule Windows self-removal: {exc}")

    # 6. Remove pip package if running from Python environment (non-frozen)
    if uninstall_pip and plan.pip_installed and not is_frozen:
        try:
            proc = subprocess.run(
                [sys.executable, "-m", "pip", "uninstall", "-y", "light-beam"],
                capture_output=True,
                text=True,
                timeout=60,
            )
            if proc.returncode == 0:
                report.pip_uninstalled = True
            else:
                msg = (proc.stderr or proc.stdout).strip()
                report.errors.append(f"pip uninstall exited with code {proc.returncode}: {msg}")
        except Exception as exc:
            report.errors.append(f"pip uninstall failed: {exc}")

    return report


def format_bytes(num_bytes: int) -> str:
    """Format byte counts concisely for terminal output."""
    val = float(max(0, num_bytes))
    for unit in ("B", "KB", "MB", "GB"):
        if val < 1024.0 or unit == "GB":
            return f"{val:.1f} {unit}" if unit != "B" else f"{int(val)} B"
        val /= 1024.0
    return f"{num_bytes} B"
