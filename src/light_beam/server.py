"""FastAPI server for light-beam: Sender Display, Sync Control API, Capture Client, and Web Unpacker."""

from __future__ import annotations

import asyncio
import datetime
import io
import ipaddress
import json
import shutil
import socket
import tempfile
import threading
import uuid
from collections import OrderedDict
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import quote

import qrcode
from fastapi import FastAPI, File, HTTPException, Query, Request, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse, Response, StreamingResponse
from pydantic import BaseModel, Field

from .batch import BeamPlan, build_beam_plan, export_beam_video
from .profiles import DEFAULT_PROFILE, MAX_IMAGE_HEIGHT, MAX_IMAGE_WIDTH
from .protocol import DEFAULT_REPAIR_RATIO, DEFAULT_STRIPE_SIZE, ProtocolError
from .unpacker import pack_directory_as_zip, unpack_sources
from .web_ui import (
    get_static_dir,
    render_capture_html,
    render_pwa_icon_svg,
    render_pwa_manifest_json,
    render_pwa_sw_js,
    render_sender_html,
    render_studio_html,
    render_unpack_html,
)


class ControlCommand(BaseModel):
    """Playback control payload sent by the monitor HUD or a synced capture client."""

    action: str  # next | prev | jump | play | pause | set_interval | set_loop
    index: int | None = None
    interval_ms: int | None = None
    loop: bool | None = None


class BeamLoadRequest(BaseModel):
    """Dynamic project/file load payload sent by the Studio UI or desktop shell."""

    inputs: list[str] = Field(default_factory=list)
    path: str | None = None
    mode: str = "archive"
    profile: str = DEFAULT_PROFILE
    width: int = MAX_IMAGE_WIDTH
    height: int = MAX_IMAGE_HEIGHT
    interval_ms: int = 200
    loop: bool = True
    autoplay: bool = True
    repair_ratio: float = DEFAULT_REPAIR_RATIO
    stripe_size: int = DEFAULT_STRIPE_SIZE
    use_default_ignores: bool = True
    use_gitignore: bool | None = None
    compress: bool = True
    prerender: bool = True
    render_workers: int | None = None

    def resolved_inputs(self) -> list[str]:
        items = [s.strip() for s in self.inputs if s and s.strip()]
        if self.path and self.path.strip():
            items.append(self.path.strip())
        if not items:
            raise ValueError("Provide at least one file or directory path in 'inputs' or 'path'.")
        return items


class VideoExportRequest(BaseModel):
    """Export the active or specified project as a playable optical video file."""

    output_path: str
    inputs: list[str] | None = None
    mode: str = "archive"
    profile: str = DEFAULT_PROFILE
    width: int = MAX_IMAGE_WIDTH
    height: int = MAX_IMAGE_HEIGHT
    repair_ratio: float = DEFAULT_REPAIR_RATIO
    stripe_size: int = DEFAULT_STRIPE_SIZE
    use_default_ignores: bool = True
    use_gitignore: bool | None = None
    compress: bool = True
    fps: float = 5.0
    loops: int = 2
    workers: int | None = None


@dataclass
class _UnpackJob:
    job_id: str
    root_dir: Path
    uploads_dir: Path
    output_dir: Path
    restored_files: list[Path]


class _PlaybackState:
    """Thread/async-safe playback controller notifying SSE subscribers on state changes."""

    def __init__(
        self,
        total_frames: int,
        interval_ms: int = 2000,
        loop: bool = True,
        playing: bool = False,
        has_beam: bool = False,
        batch_id: str | None = None,
    ) -> None:
        self.total_frames = max(0, total_frames)
        self.current_index = 0
        self.interval_ms = max(50, interval_ms)
        self.loop = loop
        self.playing = playing
        self.has_beam = has_beam
        self.batch_id = batch_id
        self.revision = 0
        self._subscribers: set[asyncio.Queue[dict[str, Any]]] = set()

    def snapshot(self) -> dict[str, Any]:
        return {
            "current_index": self.current_index,
            "total_frames": self.total_frames,
            "interval_ms": self.interval_ms,
            "loop": self.loop,
            "playing": self.playing,
            "has_beam": self.has_beam,
            "batch_id": self.batch_id,
            "revision": self.revision,
        }

    def reset(
        self,
        *,
        total_frames: int,
        interval_ms: int | None = None,
        loop: bool | None = None,
        playing: bool = False,
        has_beam: bool = False,
        batch_id: str | None = None,
    ) -> dict[str, Any]:
        self.total_frames = max(0, total_frames)
        self.current_index = 0
        if interval_ms is not None:
            self.interval_ms = max(50, min(30000, int(interval_ms)))
        if loop is not None:
            self.loop = bool(loop)
        self.playing = bool(playing) if self.total_frames > 0 else False
        self.has_beam = has_beam
        self.batch_id = batch_id
        self.revision += 1
        self._broadcast()
        return self.snapshot()

    def subscribe(self) -> asyncio.Queue[dict[str, Any]]:
        q: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=32)
        self._subscribers.add(q)
        return q

    def unsubscribe(self, q: asyncio.Queue[dict[str, Any]]) -> None:
        self._subscribers.discard(q)

    def _broadcast(self) -> None:
        snap = self.snapshot()
        for q in list(self._subscribers):
            if q.full():
                try:
                    q.get_nowait()
                except asyncio.QueueEmpty:
                    pass
            try:
                q.put_nowait(snap)
            except asyncio.QueueFull:
                pass

    def apply(self, cmd: ControlCommand) -> dict[str, Any]:
        action = cmd.action.strip().lower()
        if self.total_frames == 0:
            return self.snapshot()

        if action == "next":
            if self.current_index + 1 < self.total_frames:
                self.current_index += 1
            elif self.loop:
                self.current_index = 0
            else:
                self.playing = False
        elif action == "prev":
            if self.current_index > 0:
                self.current_index -= 1
            elif self.loop:
                self.current_index = self.total_frames - 1
        elif action == "jump":
            if cmd.index is None:
                raise ValueError("jump requires 'index'")
            self.current_index = max(0, min(self.total_frames - 1, int(cmd.index)))
        elif action == "play":
            self.playing = True
        elif action == "pause":
            self.playing = False
        elif action == "set_interval":
            if cmd.interval_ms is None:
                raise ValueError("set_interval requires 'interval_ms'")
            self.interval_ms = max(50, min(30000, int(cmd.interval_ms)))
        elif action == "set_loop":
            if cmd.loop is None:
                raise ValueError("set_loop requires 'loop'")
            self.loop = bool(cmd.loop)
        else:
            raise ValueError(f"Unknown control action: {cmd.action!r}")

        self.revision += 1
        self._broadcast()
        return self.snapshot()


class _BeamSessionManager:
    """Thread-safe holder for the active BeamPlan with automatic temp-store cleanup."""

    def __init__(
        self,
        initial_plan: BeamPlan | None = None,
        initial_inputs: list[str] | None = None,
    ) -> None:
        self._lock = threading.Lock()
        self._plan: BeamPlan | None = initial_plan
        self._owned: bool = False
        self._source_inputs: list[str] = list(initial_inputs or [])

    def get_plan(self) -> BeamPlan | None:
        with self._lock:
            return self._plan

    def get_source_inputs(self) -> list[str]:
        with self._lock:
            return list(self._source_inputs)

    def replace(
        self,
        new_plan: BeamPlan | None,
        *,
        owned: bool,
        source_inputs: list[str] | None = None,
    ) -> None:
        old_plan: BeamPlan | None = None
        old_owned = False
        with self._lock:
            old_plan = self._plan
            old_owned = self._owned
            self._plan = new_plan
            self._owned = owned
            self._source_inputs = list(source_inputs or [])
        if old_plan is not None and old_owned and old_plan is not new_plan:
            old_plan.close()

    def close(self) -> None:
        self.replace(None, owned=False, source_inputs=[])


def create_app(
    beam_plan: BeamPlan | None = None,
    *,
    interval_ms: int = 2000,
    loop: bool = True,
    autoplay: bool = False,
    max_unpack_jobs: int = 10,
    source_inputs: list[str] | None = None,
    public_scheme: str | None = None,
    public_port: int | None = None,
) -> FastAPI:
    """Create the FastAPI app serving Sender Display, Studio, Sync API, Capture Client, and Unpacker."""
    session_mgr = _BeamSessionManager(beam_plan, initial_inputs=source_inputs)
    playback = _PlaybackState(
        total_frames=beam_plan.total_frames if beam_plan is not None else 0,
        interval_ms=interval_ms,
        loop=loop,
        playing=autoplay if beam_plan is not None else False,
        has_beam=beam_plan is not None,
        batch_id=f"{beam_plan.batch_id:08X}" if beam_plan is not None else None,
    )
    jobs: OrderedDict[str, _UnpackJob] = OrderedDict()

    def _evict_old_jobs() -> None:
        while len(jobs) > max_unpack_jobs:
            _old_id, old_job = jobs.popitem(last=False)
            shutil.rmtree(old_job.root_dir, ignore_errors=True)

    @asynccontextmanager
    async def _lifespan(_app: FastAPI):
        try:
            yield
        finally:
            session_mgr.close()
            while jobs:
                _jid, job = jobs.popitem(last=False)
                shutil.rmtree(job.root_dir, ignore_errors=True)

    app = FastAPI(title="light-beam", version="0.3.0", lifespan=_lifespan)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=["*"],
        allow_methods=["*"],
        allow_headers=["*"],
    )

    def _network_urls(request: Request) -> dict[str, Any]:
        scheme = public_scheme or request.url.scheme or "http"
        port = public_port or request.url.port or (443 if scheme == "https" else 80)
        lan_ip = _detect_lan_ip() or request.url.hostname or "127.0.0.1"
        default_port = (scheme == "http" and port == 80) or (scheme == "https" and port == 443)
        host_part = lan_ip if default_port else f"{lan_ip}:{port}"
        base_url = f"{scheme}://{host_part}"
        return {
            "lan_ip": lan_ip,
            "scheme": scheme,
            "port": port,
            "base_url": base_url,
            "capture_url": f"{base_url}/capture",
            "unpack_url": f"{base_url}/unpack",
        }

    # --- HTML Views ---

    @app.get("/", response_class=HTMLResponse)
    async def index_page(studio: bool = Query(default=False)) -> HTMLResponse:
        if studio or session_mgr.get_plan() is None:
            return HTMLResponse(render_studio_html())
        return HTMLResponse(render_sender_html())

    @app.get("/capture", response_class=HTMLResponse)
    async def capture_page(request: Request) -> HTMLResponse:
        default_origin = str(request.base_url).rstrip("/")
        return HTMLResponse(render_capture_html(default_sender_origin=default_origin))

    @app.get("/unpack", response_class=HTMLResponse)
    async def unpack_page() -> HTMLResponse:
        return HTMLResponse(render_unpack_html())

    @app.get("/manifest.webmanifest")
    async def pwa_manifest() -> Response:
        return Response(
            content=render_pwa_manifest_json(),
            media_type="application/manifest+json",
        )

    @app.get("/sw.js")
    async def pwa_sw() -> Response:
        return Response(
            content=render_pwa_sw_js(),
            media_type="application/javascript",
            headers={"Service-Worker-Allowed": "/"},
        )

    @app.get("/icon.svg")
    async def pwa_icon() -> Response:
        return Response(content=render_pwa_icon_svg(), media_type="image/svg+xml")

    _static_dir = get_static_dir()
    _wasm_assets: dict[str, tuple[str, str]] = {
        "zxing_reader.js": ("zxing_reader.js", "application/javascript"),
        "zxing_reader.wasm": ("zxing_reader.wasm", "application/wasm"),
        "decoder_core.js": ("decoder_core.js", "application/javascript"),
        "wasm_worker.js": ("wasm_worker.js", "application/javascript"),
    }

    @app.get("/wasm/{asset_name}")
    async def wasm_asset(asset_name: str) -> Response:
        entry = _wasm_assets.get(asset_name)
        if entry is None:
            raise HTTPException(status_code=404, detail="Unknown WASM asset.")
        fname, media = entry
        fpath = _static_dir / fname
        if not fpath.is_file():
            raise HTTPException(status_code=404, detail=f"Asset missing: {fname}")
        return Response(
            content=fpath.read_bytes(),
            media_type=media,
            headers={"Cache-Control": "public, max-age=86400"},
        )

    # --- Dynamic Studio & Network Info APIs ---

    @app.get("/api/network-info")
    async def api_network_info(request: Request) -> dict[str, Any]:
        urls = _network_urls(request)
        plan = session_mgr.get_plan()
        return {
            **urls,
            "has_beam": plan is not None,
            "batch_id": f"{plan.batch_id:08X}" if plan is not None else None,
            "source_inputs": session_mgr.get_source_inputs(),
            "pairing_qr_url": "/api/pairing-qr.png?target=capture",
        }

    @app.get("/api/pairing-qr.png")
    async def api_pairing_qr(
        request: Request, target: str = Query(default="capture")
    ) -> Response:
        urls = _network_urls(request)
        url_text = urls["base_url"] if target == "root" else urls["capture_url"]
        qr = qrcode.QRCode(
            version=None,
            error_correction=qrcode.constants.ERROR_CORRECT_M,
            box_size=8,
            border=2,
        )
        qr.add_data(url_text)
        qr.make(fit=True)
        img = qr.make_image(fill_color="black", back_color="white").convert("RGB")
        buf = io.BytesIO()
        img.save(buf, format="PNG")
        return Response(
            content=buf.getvalue(),
            media_type="image/png",
            headers={"Cache-Control": "no-cache"},
        )

    @app.post("/api/beam/load")
    async def api_beam_load(req: BeamLoadRequest) -> dict[str, Any]:
        try:
            inputs = req.resolved_inputs()
            new_plan = await asyncio.to_thread(
                build_beam_plan,
                inputs,
                mode=req.mode,
                profile_name=req.profile,
                width=req.width,
                height=req.height,
                use_default_ignores=req.use_default_ignores,
                use_gitignore=req.use_gitignore,
                compress=req.compress,
                repair_ratio=req.repair_ratio,
                stripe_size=req.stripe_size,
            )
        except (FileNotFoundError, ValueError, ProtocolError, OSError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        if req.prerender:
            new_plan.start_background_prerender(workers=req.render_workers)

        session_mgr.replace(new_plan, owned=True, source_inputs=inputs)
        state_snap = playback.reset(
            total_frames=new_plan.total_frames,
            interval_ms=req.interval_ms,
            loop=req.loop,
            playing=req.autoplay,
            has_beam=True,
            batch_id=f"{new_plan.batch_id:08X}",
        )
        data = new_plan.to_manifest_dict()
        data["state"] = state_snap
        data["render_status"] = new_plan.render_status()
        return data

    @app.post("/api/beam/unload")
    async def api_beam_unload() -> dict[str, Any]:
        session_mgr.close()
        state_snap = playback.reset(
            total_frames=0,
            playing=False,
            has_beam=False,
            batch_id=None,
        )
        return {"loaded": False, "state": state_snap}

    @app.post("/api/beam/export-video")
    async def api_beam_export_video(req: VideoExportRequest) -> dict[str, Any]:
        if not req.output_path or not req.output_path.strip():
            raise HTTPException(status_code=400, detail="output_path must not be empty.")
        temp_plan: BeamPlan | None = None
        try:
            if req.inputs:
                temp_plan = await asyncio.to_thread(
                    build_beam_plan,
                    req.inputs,
                    mode=req.mode,
                    profile_name=req.profile,
                    width=req.width,
                    height=req.height,
                    use_default_ignores=req.use_default_ignores,
                    use_gitignore=req.use_gitignore,
                    compress=req.compress,
                    repair_ratio=req.repair_ratio,
                    stripe_size=req.stripe_size,
                )
                target_plan = temp_plan
            else:
                target_plan = session_mgr.get_plan()
                if target_plan is None:
                    raise HTTPException(
                        status_code=400,
                        detail="No active beam loaded and no 'inputs' provided for video export.",
                    )
            vres = await asyncio.to_thread(
                export_beam_video,
                target_plan,
                req.output_path.strip(),
                fps=req.fps,
                loops=req.loops,
                workers=req.workers,
            )
        except HTTPException:
            raise
        except (FileNotFoundError, ValueError, ProtocolError, OSError, RuntimeError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        finally:
            if temp_plan is not None:
                temp_plan.close()

        return {
            "output_path": str(vres.output_path),
            "encoder": vres.encoder,
            "total_unique_frames": vres.total_unique_frames,
            "loops": vres.loops,
            "fps": vres.fps,
            "duration_seconds": vres.duration_seconds,
            "width": vres.width,
            "height": vres.height,
            "file_size": vres.output_path.stat().st_size if vres.output_path.is_file() else 0,
        }

    # --- Sender API ---

    @app.get("/api/manifest")
    async def api_manifest() -> dict[str, Any]:
        plan = session_mgr.get_plan()
        if plan is None:
            raise HTTPException(
                status_code=404,
                detail="No active beam plan loaded (load a project in Studio or start with `light-beam serve <path>`).",
            )
        data = plan.to_manifest_dict()
        data["state"] = playback.snapshot()
        data["render_status"] = plan.render_status()
        return data

    @app.get("/api/render-status")
    async def api_render_status() -> dict[str, Any]:
        plan = session_mgr.get_plan()
        if plan is None:
            raise HTTPException(status_code=404, detail="No active beam plan loaded.")
        return plan.render_status()

    @app.get("/api/state")
    async def api_state() -> dict[str, Any]:
        return playback.snapshot()

    @app.post("/api/control")
    async def api_control(cmd: ControlCommand) -> dict[str, Any]:
        if session_mgr.get_plan() is None:
            raise HTTPException(status_code=404, detail="No active beam plan loaded.")
        try:
            return playback.apply(cmd)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.get("/api/frame/{index}.png")
    async def api_frame_png(index: int) -> Response:
        plan = session_mgr.get_plan()
        if plan is None:
            raise HTTPException(status_code=404, detail="No active beam plan loaded.")
        if not (0 <= index < plan.total_frames):
            raise HTTPException(status_code=404, detail=f"Frame {index} out of range.")
        disk_path = plan.frame_cache_path(index)
        if disk_path is not None and disk_path.is_file():
            png_bytes = disk_path.read_bytes()
        else:
            png_bytes = await asyncio.to_thread(plan.render_frame_png, index)
        return Response(
            content=png_bytes,
            media_type="image/png",
            headers={"Cache-Control": "public, max-age=3600"},
        )

    @app.get("/api/events")
    async def api_events(request: Request) -> StreamingResponse:
        queue = playback.subscribe()

        async def event_stream():
            try:
                yield f"data: {json.dumps(playback.snapshot())}\n\n"
                while True:
                    if await request.is_disconnected():
                        break
                    try:
                        payload = await asyncio.wait_for(queue.get(), timeout=15.0)
                        yield f"data: {json.dumps(payload)}\n\n"
                    except asyncio.TimeoutError:
                        yield ": keepalive\n\n"
            finally:
                playback.unsubscribe(queue)

        return StreamingResponse(
            event_stream(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    # --- Unpacker / Unzipper API ---

    @app.post("/api/unpack")
    async def api_unpack(
        files: list[UploadFile] = File(...),
        job_id: str | None = Query(default=None),
    ) -> dict[str, Any]:
        if not files:
            raise HTTPException(status_code=400, detail="No files uploaded.")

        if job_id and job_id in jobs:
            job = jobs[job_id]
            jobs.move_to_end(job_id)
        else:
            new_id = uuid.uuid4().hex[:12]
            root = Path(tempfile.mkdtemp(prefix=f"lightbeam_job_{new_id}_"))
            uploads = root / "uploads"
            out_dir = root / "restored"
            uploads.mkdir(parents=True, exist_ok=True)
            out_dir.mkdir(parents=True, exist_ok=True)
            job = _UnpackJob(
                job_id=new_id,
                root_dir=root,
                uploads_dir=uploads,
                output_dir=out_dir,
                restored_files=[],
            )
            jobs[new_id] = job
            _evict_old_jobs()

        existing_count = len(list(job.uploads_dir.iterdir()))
        for idx, upload in enumerate(files):
            orig_name = Path(upload.filename or f"upload_{idx}.jpg").name
            safe_dest = job.uploads_dir / f"{existing_count + idx:05d}_{orig_name}"
            content = await upload.read()
            safe_dest.write_bytes(content)

        # Clean previous restored tree before re-unpacking accumulated session uploads
        if job.output_dir.exists():
            shutil.rmtree(job.output_dir, ignore_errors=True)
        job.output_dir.mkdir(parents=True, exist_ok=True)

        try:
            result = await asyncio.to_thread(
                unpack_sources,
                [job.uploads_dir],
                job.output_dir,
                preserve_path=True,
                overwrite=True,
                extract_archives=True,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        restored = result.all_restored_files
        job.restored_files = restored

        restored_items = []
        for fpath in restored:
            rel = fpath.resolve().relative_to(job.output_dir.resolve()).as_posix()
            restored_items.append(
                {
                    "path": rel,
                    "size": fpath.stat().st_size,
                    "download_url": f"/api/unpack/{job.job_id}/file?path={quote(rel)}",
                }
            )

        transfers_json = [
            {
                "transfer_id": f"{tr.transfer_id:08X}",
                "batch_id": f"{tr.batch_id:08X}" if tr.batch_id is not None else None,
                "batch_total_frames": tr.batch_total_frames,
                "batch_frame_indices": [i + 1 for i in tr.batch_frame_indices],
                "file_name": tr.file_name,
                "file_path": tr.file_path,
                "file_size": tr.file_size,
                "sha256": tr.sha256_hex,
                "total_frames": tr.total_frames,
                "decoded_frames": [i + 1 for i in tr.decoded_frames],
                "missing_frames": [i + 1 for i in tr.missing_frames],
                "complete": tr.complete,
                "error": tr.error,
            }
            for tr in result.transfers
        ]

        batches_json = [
            {
                "batch_id": f"{b.batch_id:08X}",
                "total_frames": b.total_frames,
                "captured_frames": [i + 1 for i in b.captured_frames],
                "missing_frames": [i + 1 for i in b.missing_frames],
                "repair_frames_received": b.repair_frames_received,
                "recovered_via_repair": b.recovered_via_repair,
                "complete": b.complete,
            }
            for b in result.batches
        ]

        return {
            "job_id": job.job_id,
            "scanned_count": len(result.scanned_images),
            "batches": batches_json,
            "transfers": transfers_json,
            "restored_files": restored_items,
            "download_zip_url": (
                f"/api/unpack/{job.job_id}/download.zip" if restored_items else None
            ),
        }

    @app.get("/api/unpack/{job_id}/download.zip")
    async def api_unpack_download_zip(job_id: str) -> Response:
        job = jobs.get(job_id)
        if job is None or not job.restored_files:
            raise HTTPException(status_code=404, detail="No restored files for this job.")
        zip_bytes = pack_directory_as_zip(job.output_dir, job.restored_files)
        return Response(
            content=zip_bytes,
            media_type="application/zip",
            headers={
                "Content-Disposition": 'attachment; filename="light-beam-restored.zip"'
            },
        )

    @app.get("/api/unpack/{job_id}/file")
    async def api_unpack_download_file(job_id: str, path: str = Query(...)) -> Response:
        job = jobs.get(job_id)
        if job is None:
            raise HTTPException(status_code=404, detail="Unpack job not found.")
        root = job.output_dir.resolve()
        target = (root / path).resolve()
        if (root not in target.parents and target != root) or not target.is_file():
            raise HTTPException(status_code=404, detail="File not found.")
        return Response(
            content=target.read_bytes(),
            media_type="application/octet-stream",
            headers={
                "Content-Disposition": f'attachment; filename="{target.name}"'
            },
        )

    return app


def _detect_lan_ip() -> str | None:
    try:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.connect(("10.255.255.255", 1))
        ip = sock.getsockname()[0]
        sock.close()
        return ip
    except OSError:
        return None


def generate_self_signed_tls(cert_dir: Path) -> tuple[Path, Path]:
    """Generate a local self-signed TLS cert+key for smartphone LAN camera access."""
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    from cryptography.x509.oid import NameOID

    cert_dir.mkdir(parents=True, exist_ok=True)
    cert_path = cert_dir / "light_beam_cert.pem"
    key_path = cert_dir / "light_beam_key.pem"

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    subject = issuer = x509.Name(
        [x509.NameAttribute(NameOID.COMMON_NAME, "light-beam.local")]
    )
    san_entries: list[x509.GeneralName] = [
        x509.DNSName("localhost"),
        x509.DNSName("light-beam.local"),
        x509.IPAddress(ipaddress.IPv4Address("127.0.0.1")),
    ]
    lan_ip = _detect_lan_ip()
    if lan_ip:
        try:
            san_entries.append(x509.IPAddress(ipaddress.ip_address(lan_ip)))
        except ValueError:
            pass

    now = datetime.datetime.now(datetime.timezone.utc)
    cert = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(issuer)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(minutes=5))
        .not_valid_after(now + datetime.timedelta(days=365))
        .add_extension(x509.SubjectAlternativeName(san_entries), critical=False)
        .sign(key, hashes.SHA256())
    )

    key_path.write_bytes(
        key.private_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PrivateFormat.TraditionalOpenSSL,
            encryption_algorithm=serialization.NoEncryption(),
        )
    )
    cert_path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    return cert_path, key_path
