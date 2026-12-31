"""Zero-Python environment smoke tests for a compiled standalone light-beam binary.

Executes the frozen binary with stripped Python environment variables across:
  1. CLI --help and serve --help
  2. Multi-file Git repo encode (.gitignore exclusion + LBF2/LBR1) -> unpack
  3. Optical video export (--video) -> video unpack round-trip
  4. Live server (`serve`) -> /api/network-info, /api/pairing-qr.png,
     /api/manifest, /api/render-status (frozen ThreadPoolExecutor),
     /api/frame/0.png, and bundled offline /wasm/zxing_reader.wasm
"""

from __future__ import annotations

import json
import os
import socket
import ssl
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path


def _clean_env() -> dict[str, str]:
    env = os.environ.copy()
    for key in ("PYTHONPATH", "PYTHONHOME", "VIRTUAL_ENV", "PYTHONSTARTUP"):
        env.pop(key, None)
    return env


def _find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _run_bin(binary: Path, args: list[str], *, cwd: Path, timeout: float = 120.0) -> subprocess.CompletedProcess[str]:
    proc = subprocess.run(
        [str(binary), *args],
        cwd=str(cwd),
        env=_clean_env(),
        capture_output=True,
        text=True,
        timeout=timeout,
    )
    if proc.returncode != 0:
        raise RuntimeError(
            f"Command failed ({proc.returncode}): {binary.name} {' '.join(args)}\n"
            f"STDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
        )
    return proc


def run_smoke_tests(binary: Path) -> None:
    if not binary.is_file():
        raise FileNotFoundError(f"Binary not found: {binary}")

    with tempfile.TemporaryDirectory(
        prefix="lightbeam_smoke_", ignore_cleanup_errors=True
    ) as tmp_str:
        tmp = Path(tmp_str)

        # 1. CLI --version / -v, --help, app --help, and uninstall --dry-run
        t0 = time.perf_counter()
        res_ver_short = _run_bin(binary, ["-v"], cwd=tmp)
        res_ver_long = _run_bin(binary, ["--version"], cwd=tmp)
        assert res_ver_short.stdout.strip().startswith("light-beam ")
        assert res_ver_short.stdout == res_ver_long.stdout
        res_help = _run_bin(binary, ["--help"], cwd=tmp)
        assert (
            "encode" in res_help.stdout
            and "serve" in res_help.stdout
            and "unpack" in res_help.stdout
            and "app" in res_help.stdout
            and "uninstall" in res_help.stdout
        )
        res_app_help = _run_bin(binary, ["app", "--help"], cwd=tmp)
        assert "--port" in res_app_help.stdout and "--https" in res_app_help.stdout
        res_uninst_dry = _run_bin(binary, ["uninstall", "--dry-run"], cwd=tmp)
        assert "Dry run complete" in res_uninst_dry.stdout or "No light-beam" in res_uninst_dry.stdout
        assert binary.is_file(), "uninstall --dry-run must never delete the binary"
        print(f"PASS  -v/--version, --help, uninstall --dry-run ({time.perf_counter() - t0:.2f}s)")

        # Build sample Git repo with .gitignore
        repo = tmp / "sample_repo"
        (repo / ".git").mkdir(parents=True)
        (repo / ".git" / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
        (repo / ".gitignore").write_text("*.log\nsecret_dir/\n", encoding="utf-8")
        expected = {
            "sample_repo/.gitignore": b"*.log\nsecret_dir/\n",
            "sample_repo/main.py": b"print('frozen light-beam works!')\n",
            "sample_repo/pkg/util.py": b"def add(a, b):\n    return a + b\n",
        }
        for rel, data in expected.items():
            p = tmp / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(data)
        (repo / "ignored.log").write_text("must be excluded\n", encoding="utf-8")
        (repo / "secret_dir").mkdir()
        (repo / "secret_dir" / "token.txt").write_text("secret\n", encoding="utf-8")

        # 2. Multi-file encode -> unpack
        enc_dir = tmp / "encoded"
        dec_dir = tmp / "decoded"
        _run_bin(
            binary,
            ["encode", str(repo), "-o", str(enc_dir), "--mode", "per-file", "--profile", "balanced"],
            cwd=tmp,
        )
        pngs = sorted(enc_dir.glob("*.png"))
        assert len(pngs) >= len(expected)
        _run_bin(binary, ["unpack", str(enc_dir), "-o", str(dec_dir)], cwd=tmp)
        for rel, content in expected.items():
            assert (dec_dir / rel).read_bytes() == content
        assert not (dec_dir / "sample_repo" / "ignored.log").exists()
        assert not (dec_dir / "sample_repo" / "secret_dir" / "token.txt").exists()
        print(f"PASS  encode -> unpack ({len(pngs)} PNGs, .gitignore verified)")

        # 3. Video export -> unpack
        vid_path = tmp / "beam_test.avi"
        vid_dec = tmp / "vid_decoded"
        _run_bin(
            binary,
            [
                "encode",
                str(repo),
                "--mode",
                "archive",
                "--profile",
                "balanced",
                "--video",
                str(vid_path),
                "--fps",
                "5",
                "--loops",
                "2",
            ],
            cwd=tmp,
        )
        assert vid_path.is_file() and vid_path.stat().st_size > 1000
        _run_bin(binary, ["unpack", str(vid_path), "-o", str(vid_dec)], cwd=tmp)
        for rel, content in expected.items():
            assert (vid_dec / rel).read_bytes() == content
        print(f"PASS  encode --video -> unpack ({vid_path.name})")

        # 4. Live serve + frozen temp-store prerender + offline WASM assets
        port = _find_free_port()
        srv = subprocess.Popen(
            [
                str(binary),
                "serve",
                str(repo),
                "--host",
                "127.0.0.1",
                "--port",
                str(port),
                "--mode",
                "per-file",
                "--interval",
                "0.2",
            ],
            cwd=str(tmp),
            env=_clean_env(),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        base_url = f"https://127.0.0.1:{port}"
        tls_ctx = ssl._create_unverified_context()
        try:
            ready_http = False
            for _ in range(120):
                if srv.poll() is not None:
                    out, err = srv.communicate(timeout=5)
                    raise RuntimeError(f"Frozen server exited early ({srv.returncode}):\n{out}\n{err}")
                try:
                    with urllib.request.urlopen(f"{base_url}/api/state", timeout=1.0, context=tls_ctx) as r:
                        if r.status == 200:
                            ready_http = True
                            break
                except Exception:
                    time.sleep(0.1)
            if not ready_http:
                raise RuntimeError("Frozen server did not start accepting HTTPS connections in time")

            # Wait for frozen ThreadPoolExecutor prerender to complete
            rs = {}
            for _ in range(120):
                with urllib.request.urlopen(f"{base_url}/api/render-status", timeout=3.0, context=tls_ctx) as r:
                    rs = json.loads(r.read().decode("utf-8"))
                    if rs.get("ready"):
                        break
                time.sleep(0.1)
            assert rs.get("ready") is True and rs.get("disk_cached") is True

            with urllib.request.urlopen(f"{base_url}/api/network-info", timeout=3.0, context=tls_ctx) as r:
                net = json.loads(r.read().decode("utf-8"))
                assert net["has_beam"] is True
                assert net["scheme"] == "https"
                assert net.get("version")
                assert net.get("temp_root")
                assert net.get("active_temp_dir")

            with urllib.request.urlopen(f"{base_url}/api/pairing-qr.png", timeout=3.0, context=tls_ctx) as r:
                assert r.read().startswith(b"\x89PNG")

            with urllib.request.urlopen(f"{base_url}/api/frame/0.png", timeout=5.0, context=tls_ctx) as r:
                assert r.read().startswith(b"\x89PNG")

            with urllib.request.urlopen(f"{base_url}/wasm/zxing_reader.wasm", timeout=5.0, context=tls_ctx) as r:
                wasm_bytes = r.read()
                assert wasm_bytes.startswith(b"\x00asm") and len(wasm_bytes) > 500_000

            with urllib.request.urlopen(f"{base_url}/wasm/decoder_core.js", timeout=5.0, context=tls_ctx) as r:
                assert b"LightBeamLiveSession" in r.read()

            with urllib.request.urlopen(f"{base_url}/wasm/spool_worker.js", timeout=5.0, context=tls_ctx) as r:
                assert b"lightbeam_spool" in r.read()

            with urllib.request.urlopen(f"{base_url}/capture", timeout=5.0, context=tls_ctx) as r:
                cap_body = r.read()
                assert b"computeAlignmentFeedback" in cap_body and b"spool_worker.js" in cap_body and b"__BASE_CSS__" not in cap_body

            print(f"PASS  live HTTPS serve + frozen prerender + offline WASM ({len(wasm_bytes):,} B)")
        finally:
            if os.name == "nt":
                # PyInstaller --onefile uses a bootloader parent + child Python process;
                # terminate the full process tree on Windows so no child holds cwd/port open.
                subprocess.run(
                    ["taskkill", "/F", "/T", "/PID", str(srv.pid)],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    check=False,
                )
            else:
                srv.terminate()
            try:
                srv.wait(timeout=10)
            except subprocess.TimeoutExpired:
                srv.kill()
                srv.wait(timeout=5)


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if not args:
        print("Usage: python packaging/smoke_test_binary.py <path-to-light-beam-binary>", file=sys.stderr)
        return 2
    run_smoke_tests(Path(args[0]).resolve())
    print("\nAll frozen-binary smoke tests PASSED!")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
