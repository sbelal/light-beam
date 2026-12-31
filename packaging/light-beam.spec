# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller --onefile specification for building standalone light-beam binaries.

Usage:
    pyinstaller --clean --noconfirm packaging/light-beam.spec

Environment overrides:
    LIGHT_BEAM_BIN_NAME: Output executable stem (default: "light-beam").
"""

from __future__ import annotations

import os
from pathlib import Path

from PyInstaller.utils.hooks import (
    collect_data_files,
    collect_dynamic_libs,
    collect_submodules,
    copy_metadata,
)

SPEC_DIR = Path(SPECPATH).resolve()
REPO_ROOT = SPEC_DIR.parent
SRC_DIR = REPO_ROOT / "src"
STATIC_DIR = SRC_DIR / "light_beam" / "static"

BIN_NAME = os.environ.get("LIGHT_BEAM_BIN_NAME", "light-beam").strip() or "light-beam"

# Bundle offline WASM & JS decoder assets at <MEIPASS>/light_beam/static
datas = [
    (str(STATIC_DIR), os.path.join("light_beam", "static")),
]

binaries = []
for pkg in ("zxingcpp", "cv2", "cryptography"):
    try:
        binaries += collect_dynamic_libs(pkg)
    except Exception:
        pass

for pkg in ("cv2", "cryptography"):
    try:
        datas += collect_data_files(pkg, include_py_files=False)
    except Exception:
        pass

hiddenimports = [
    "uvicorn.logging",
    "uvicorn.loops",
    "uvicorn.loops.auto",
    "uvicorn.loops.asyncio",
    "uvicorn.protocols",
    "uvicorn.protocols.http",
    "uvicorn.protocols.http.auto",
    "uvicorn.protocols.http.h11_impl",
    "uvicorn.protocols.websockets",
    "uvicorn.protocols.websockets.auto",
    "uvicorn.lifespan",
    "uvicorn.lifespan.on",
    "uvicorn.lifespan.off",
    "anyio._backends._asyncio",
    "multipart",
    "python_multipart",
    "qrcode.image.pil",
    "reedsolo",
    "zxingcpp",
]

for pkg in ("uvicorn", "starlette", "fastapi", "pydantic"):
    try:
        hiddenimports += collect_submodules(pkg)
    except Exception:
        pass

# Phase 3 cross-platform desktop shell hooks (pywebview + OS WebView runtime bridges)
try:
    import webview  # noqa: F401

    for _wv_pkg in (
        "webview",
        "clr_loader",
        "pythonnet",
        "bottle",
        "proxy_tools",
        "objc",
        "AppKit",
        "Foundation",
        "WebKit",
        "Cocoa",
        "gi",
    ):
        try:
            hiddenimports += collect_submodules(_wv_pkg)
            datas += collect_data_files(_wv_pkg, include_py_files=False)
            binaries += collect_dynamic_libs(_wv_pkg)
        except Exception:
            pass
except Exception:
    pass

# Dynamically bundle any installed optional `light_beam.codecs` plugins at build time
try:
    from importlib.metadata import entry_points as _entry_points

    for _ep in _entry_points(group="light_beam.codecs"):
        _top_pkg = _ep.value.split(":", 1)[0].split(".", 1)[0]
        _dist_obj = getattr(_ep, "dist", None)
        _dist_name = _dist_obj.name if _dist_obj is not None else _top_pkg
        hiddenimports += collect_submodules(_top_pkg)
        datas += collect_data_files(_top_pkg, include_py_files=False)
        datas += copy_metadata(_dist_name)
        binaries += collect_dynamic_libs(_top_pkg)
except Exception:
    pass

excludes = [
    "tkinter",
    "_tkinter",
    "unittest",
    "pytest",
    "pydoc",
    "doctest",
    "matplotlib",
    "scipy",
    "pandas",
    "IPython",
    "jupyter",
    "notebook",
    "test",
    "tests",
]

a = Analysis(
    [str(SPEC_DIR / "entrypoint.py")],
    pathex=[str(SRC_DIR)],
    binaries=binaries,
    datas=datas,
    hiddenimports=sorted(set(hiddenimports)),
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=excludes,
    noarchive=False,
    optimize=1,
)

pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.datas,
    [],
    name=BIN_NAME,
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    upx_exclude=[],
    runtime_tmpdir=None,
    console=True,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
)
