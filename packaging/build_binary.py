"""Build helper for compiling the standalone zero-Python light-beam --onefile binary."""

from __future__ import annotations

import argparse
import os
import platform
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
SPEC_PATH = REPO_ROOT / "packaging" / "light-beam.spec"
SMOKE_TEST_PATH = REPO_ROOT / "packaging" / "smoke_test_binary.py"


def expected_binary_path(dist_dir: Path, name: str) -> Path:
    suffix = ".exe" if platform.system().lower() == "windows" else ""
    return dist_dir / f"{name}{suffix}"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Build standalone zero-Python light-beam --onefile executable."
    )
    parser.add_argument(
        "--name",
        default="light-beam",
        help="Output binary stem (default: light-beam).",
    )
    parser.add_argument(
        "--dist-dir",
        default=str(REPO_ROOT / "dist"),
        help="Output directory for the compiled binary (default: dist/).",
    )
    parser.add_argument(
        "--work-dir",
        default=str(REPO_ROOT / "build" / "pyinstaller"),
        help="PyInstaller work directory (default: build/pyinstaller).",
    )
    parser.add_argument(
        "--no-clean",
        action="store_true",
        help="Skip PyInstaller --clean flag for faster incremental rebuilds.",
    )
    parser.add_argument(
        "--smoke-test",
        action="store_true",
        help="Run packaging/smoke_test_binary.py immediately after building.",
    )
    args = parser.parse_args(argv)

    dist_dir = Path(args.dist_dir).resolve()
    work_dir = Path(args.work_dir).resolve()
    dist_dir.mkdir(parents=True, exist_ok=True)
    work_dir.mkdir(parents=True, exist_ok=True)

    env = os.environ.copy()
    env["LIGHT_BEAM_BIN_NAME"] = args.name

    cmd = [
        sys.executable,
        "-m",
        "PyInstaller",
        "--noconfirm",
        "--distpath",
        str(dist_dir),
        "--workpath",
        str(work_dir),
    ]
    if not args.no_clean:
        cmd.append("--clean")
    cmd.append(str(SPEC_PATH))

    print(f"Building standalone binary via: {' '.join(cmd)}")
    proc = subprocess.run(cmd, cwd=str(REPO_ROOT), env=env)
    if proc.returncode != 0:
        return proc.returncode

    bin_path = expected_binary_path(dist_dir, args.name)
    if not bin_path.is_file():
        print(f"Expected binary not found: {bin_path}", file=sys.stderr)
        return 1

    size_mb = bin_path.stat().st_size / (1024 * 1024)
    print(f"\nBuilt standalone binary: {bin_path} ({size_mb:.2f} MB)")

    if args.smoke_test:
        print("\nRunning frozen binary smoke test...")
        smoke = subprocess.run(
            [sys.executable, str(SMOKE_TEST_PATH), str(bin_path)],
            cwd=str(REPO_ROOT),
        )
        return smoke.returncode

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
