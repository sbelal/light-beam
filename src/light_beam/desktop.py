"""Cross-platform native Desktop App for light-beam powered by pywebview.

Embeds the FastAPI/Uvicorn Sender & Unpacker server in-process on a background
thread while rendering the Studio UI and 1080p vsync QR canvas natively inside
the operating system's WebView (WebView2 on Windows, WKWebView on macOS,
WebKitGTK on Linux). Remote capture clients (Android app, Mobile PWA, Python
webcam) connect directly to the desktop app's LAN address to control playback
or upload captured snapshots/videos.
"""

from __future__ import annotations

import ctypes
import os
import platform
import socket
import ssl
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
from pathlib import Path
from typing import Any

import uvicorn

from .batch import BeamPlan
from .server import _detect_lan_ip, create_app, generate_self_signed_tls

# Win32 SetThreadExecutionState flags
_ES_CONTINUOUS = 0x80000000
_ES_SYSTEM_REQUIRED = 0x00000001
_ES_DISPLAY_REQUIRED = 0x00000002


class _DisplayWakeLock:
    """Cross-platform display wake-lock preventing monitor sleep while beaming."""

    def __init__(self) -> None:
        self._active = False
        self._proc: subprocess.Popen[bytes] | None = None
        self._lock = threading.Lock()

    @property
    def active(self) -> bool:
        return self._active

    def set_enabled(self, enabled: bool) -> bool:
        with self._lock:
            target = bool(enabled)
            if target == self._active:
                return self._active

            system = platform.system().lower()
            if system == "windows":
                try:
                    flags = (
                        _ES_CONTINUOUS | _ES_SYSTEM_REQUIRED | _ES_DISPLAY_REQUIRED
                        if target
                        else _ES_CONTINUOUS
                    )
                    ctypes.windll.kernel32.SetThreadExecutionState(flags)  # type: ignore[attr-defined]
                    self._active = target
                except Exception:
                    self._active = False
            elif system == "darwin":
                if target:
                    try:
                        self._proc = subprocess.Popen(
                            ["caffeinate", "-d"],
                            stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL,
                        )
                        self._active = True
                    except OSError:
                        self._active = False
                else:
                    self._stop_proc()
                    self._active = False
            else:
                # Linux: no universal dependency-free wake-lock; degrade gracefully
                self._active = False
            return self._active

    def _stop_proc(self) -> None:
        if self._proc is not None:
            try:
                self._proc.terminate()
                self._proc.wait(timeout=3)
            except Exception:
                try:
                    self._proc.kill()
                except Exception:
                    pass
            self._proc = None

    def release(self) -> None:
        self.set_enabled(False)


def _hide_console_if_standalone_windows() -> bool:
    """Hide the auto-created console window when double-clicked from Windows Explorer.

    Leaves the terminal untouched when launched from an existing PowerShell/CMD shell.
    """
    if platform.system().lower() != "windows":
        return False
    try:
        kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
        user32 = ctypes.windll.user32  # type: ignore[attr-defined]
        hwnd = kernel32.GetConsoleWindow()
        if not hwnd:
            return False

        # Inspect PIDs attached to this console
        buf = (ctypes.c_uint32 * 16)()
        count = kernel32.GetConsoleProcessList(buf, 16)
        if count <= 0:
            return False

        own_name = Path(sys.executable).name.lower()
        # In normal Python, count == 1; in PyInstaller --onefile, count == 2 (parent + child)
        # both with the same executable basename. If another shell (powershell/cmd) is attached,
        # do NOT hide the user's terminal.
        if count > 2:
            return False

        if count == 2:
            PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
            names: set[str] = set()
            for i in range(count):
                pid = int(buf[i])
                handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
                if not handle:
                    return False
                try:
                    name_buf = ctypes.create_unicode_buffer(512)
                    size = ctypes.c_uint32(512)
                    if kernel32.QueryFullProcessImageNameW(handle, 0, name_buf, ctypes.byref(size)):
                        names.add(Path(name_buf.value).name.lower())
                    else:
                        return False
                finally:
                    kernel32.CloseHandle(handle)
            if names != {own_name}:
                return False

        SW_HIDE = 0
        user32.ShowWindow(hwnd, SW_HIDE)
        return True
    except Exception:
        return False


def _resolve_listen_port(host: str, preferred_port: int) -> int:
    """Return `preferred_port` if bindable, else pick an ephemeral free port."""
    bind_host = "127.0.0.1" if host in ("0.0.0.0", "::", "") else host
    for candidate in (preferred_port, 0):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            try:
                s.bind((bind_host, candidate))
                return int(s.getsockname()[1])
            except OSError:
                continue
    return preferred_port


class _EmbeddedServer:
    """Runs the FastAPI/Uvicorn light-beam server cleanly inside a background thread.

    When ``use_https=True`` (the default for mobile browser camera pairing over LAN),
    binds the primary self-signed HTTPS listener on ``host:port`` for phones AND a
    lightweight loopback-only HTTP companion on ``127.0.0.1:<local_port>`` sharing
    the exact same in-process FastAPI app so the native OS WebView loads with zero
    self-signed certificate warnings while the Pairing QR advertises ``https://``.
    """

    def __init__(
        self,
        *,
        beam_plan: BeamPlan | None = None,
        host: str = "0.0.0.0",
        port: int = 8765,
        interval_ms: int = 200,
        loop: bool = True,
        autoplay: bool = False,
        use_https: bool = True,
        source_inputs: list[str] | None = None,
    ) -> None:
        self.host = host
        self.port = _resolve_listen_port(host, port)
        self.use_https = use_https
        self.scheme = "https" if use_https else "http"
        self.lan_ip = _detect_lan_ip() or "127.0.0.1"
        self.lan_url = f"{self.scheme}://{self.lan_ip}:{self.port}/"

        self._tmp_tls: tempfile.TemporaryDirectory[str] | None = None
        ssl_kwargs: dict[str, Any] = {}
        if use_https:
            self._tmp_tls = tempfile.TemporaryDirectory(prefix="lightbeam_desktop_tls_")
            cert_path, key_path = generate_self_signed_tls(Path(self._tmp_tls.name))
            ssl_kwargs["ssl_certfile"] = str(cert_path)
            ssl_kwargs["ssl_keyfile"] = str(key_path)

        app = create_app(
            beam_plan,
            interval_ms=interval_ms,
            loop=loop,
            autoplay=autoplay,
            source_inputs=source_inputs,
            public_scheme=self.scheme,
            public_port=self.port,
        )
        config = uvicorn.Config(
            app,
            host=self.host,
            port=self.port,
            log_level="warning",
            **ssl_kwargs,
        )
        self._server = uvicorn.Server(config)
        self._thread = threading.Thread(
            target=self._server.run,
            name="lightbeam-desktop-server",
            daemon=True,
        )

        # Companion loopback HTTP server for WebView so native OS WebViews never show
        # a self-signed TLS interstitial while LAN phones connect over HTTPS.
        self._local_server: uvicorn.Server | None = None
        self._local_thread: threading.Thread | None = None
        if use_https:
            self.local_port = _resolve_listen_port("127.0.0.1", 0)
            self.local_url = f"http://127.0.0.1:{self.local_port}/"
            local_cfg = uvicorn.Config(
                app,
                host="127.0.0.1",
                port=self.local_port,
                log_level="warning",
            )
            self._local_server = uvicorn.Server(local_cfg)
            self._local_thread = threading.Thread(
                target=self._local_server.run,
                name="lightbeam-desktop-local-http",
                daemon=True,
            )
        else:
            self.local_port = self.port
            self.local_url = f"http://127.0.0.1:{self.port}/"

    def _wait_ready(
        self, url: str, thread: threading.Thread, *, verify_tls: bool, deadline: float
    ) -> None:
        ctx = None if verify_tls else ssl._create_unverified_context()
        while time.monotonic() < deadline:
            if not thread.is_alive():
                raise RuntimeError("Embedded light-beam server exited before becoming ready.")
            try:
                with urllib.request.urlopen(url, timeout=1.0, context=ctx) as resp:
                    if resp.status == 200:
                        return
            except Exception:
                time.sleep(0.05)
        raise TimeoutError(f"Embedded server did not become ready at {url}")

    def start(self, timeout_seconds: float = 15.0) -> None:
        deadline = time.monotonic() + timeout_seconds
        self._thread.start()
        if self._local_thread is not None:
            self._local_thread.start()
        self._wait_ready(
            f"{self.scheme}://127.0.0.1:{self.port}/api/state",
            self._thread,
            verify_tls=not self.use_https,
            deadline=deadline,
        )
        if self._local_thread is not None:
            self._wait_ready(
                f"http://127.0.0.1:{self.local_port}/api/state",
                self._local_thread,
                verify_tls=True,
                deadline=deadline,
            )

    def stop(self) -> None:
        self._server.should_exit = True
        if self._local_server is not None:
            self._local_server.should_exit = True
        if self._thread.is_alive():
            self._thread.join(timeout=5.0)
        if self._local_thread is not None and self._local_thread.is_alive():
            self._local_thread.join(timeout=5.0)
        if self._tmp_tls is not None:
            try:
                self._tmp_tls.cleanup()
            except OSError:
                pass
            self._tmp_tls = None


class _DesktopApi:
    """Python bridge exposed to the pywebview Studio UI as `window.pywebview.api`."""

    def __init__(self, wake_lock: _DisplayWakeLock | None = None) -> None:
        self._window: Any = None
        self._fullscreen = False
        self._wake_lock = wake_lock or _DisplayWakeLock()

    def attach_window(self, window: Any) -> None:
        self._window = window

    def _dialog_kind(self, name: str) -> Any:
        try:
            import webview
        except ImportError:
            return name

        fd = getattr(webview, "FileDialog", None)
        if fd is not None and hasattr(fd, name):
            return getattr(fd, name)
        legacy = {"FOLDER": "FOLDER_DIALOG", "OPEN": "OPEN_DIALOG", "SAVE": "SAVE_DIALOG"}
        return getattr(webview, legacy[name])

    def pick_folder(self) -> str | None:
        if self._window is None:
            return None
        result = self._window.create_file_dialog(self._dialog_kind("FOLDER"))
        if not result:
            return None
        return str(result[0]) if isinstance(result, (list, tuple)) else str(result)

    def pick_files(self) -> list[str]:
        if self._window is None:
            return []
        result = self._window.create_file_dialog(
            self._dialog_kind("OPEN"), allow_multiple=True
        )
        if not result:
            return []
        if isinstance(result, (list, tuple)):
            return [str(p) for p in result]
        return [str(result)]

    def pick_save_video(self) -> str | None:
        if self._window is None:
            return None
        result = self._window.create_file_dialog(
            self._dialog_kind("SAVE"),
            save_filename="light_beam_export.mp4",
            file_types=("MP4 Video (*.mp4)", "AVI Video (*.avi)", "All files (*.*)"),
        )
        if not result:
            return None
        chosen = str(result[0]) if isinstance(result, (list, tuple)) else str(result)
        return chosen or None

    def toggle_fullscreen(self) -> bool:
        if self._window is None:
            return False
        self._window.toggle_fullscreen()
        self._fullscreen = not self._fullscreen
        return self._fullscreen

    def set_keep_awake(self, enabled: bool) -> bool:
        return self._wake_lock.set_enabled(bool(enabled))

    def open_folder(self, path: str) -> bool:
        """Open a local directory in the OS file manager so the user can inspect temp files."""
        target = Path(path).expanduser()
        if not target.exists():
            return False
        if target.is_file():
            target = target.parent
        system = platform.system().lower()
        try:
            if system == "windows":
                os.startfile(str(target))  # type: ignore[attr-defined]
            elif system == "darwin":
                subprocess.Popen(
                    ["open", str(target)],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
            else:
                subprocess.Popen(
                    ["xdg-open", str(target)],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
            return True
        except Exception:
            return False


def launch_desktop_app(
    beam_plan: BeamPlan | None = None,
    *,
    host: str = "0.0.0.0",
    port: int = 8765,
    interval_ms: int = 200,
    loop: bool = True,
    autoplay: bool = False,
    use_https: bool = True,
    source_inputs: list[str] | None = None,
    hide_console: bool = False,
) -> int:
    """Launch the cross-platform light-beam Desktop App hosting the live server."""
    try:
        import webview
    except ImportError as exc:
        raise RuntimeError(
            "Desktop App mode requires 'pywebview'. "
            "Install it with: pip install -e \".[desktop]\""
        ) from exc

    if hide_console:
        _hide_console_if_standalone_windows()

    wake_lock = _DisplayWakeLock()
    api = _DesktopApi(wake_lock=wake_lock)
    srv = _EmbeddedServer(
        beam_plan=beam_plan,
        host=host,
        port=port,
        interval_ms=interval_ms,
        loop=loop,
        autoplay=autoplay,
        use_https=use_https,
        source_inputs=source_inputs,
    )

    try:
        srv.start()
        window = webview.create_window(
            title=f"light-beam — {srv.lan_url}",
            url=srv.local_url,
            js_api=api,
            width=1280,
            height=800,
            min_size=(860, 560),
        )
        api.attach_window(window)
        webview.start()
        return 0
    finally:
        wake_lock.release()
        srv.stop()
        if beam_plan is not None:
            beam_plan.close()
