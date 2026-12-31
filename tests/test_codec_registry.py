"""Unit tests for the generic optional optical codec plugin interface."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from pathlib import Path

import numpy as np

from light_beam.batch import build_beam_plan, export_beam_plan
from light_beam.codec_registry import (
    clear_registered_providers,
    has_encode_only_external_codecs,
    list_decode_providers,
    list_external_profiles,
    register_codec_provider,
)
from light_beam.unpacker import unpack_sources


@dataclass(frozen=True)
class _MockDecodeStatus:
    is_complete: bool
    session_id: int = 1


@dataclass(frozen=True)
class _MockDecodedFile:
    file_name: str
    file_path: str
    data: bytes
    sha256_hex: str


class _MockEncoder:
    def __init__(self, file_name: str, file_path: str, data: bytes) -> None:
        self.width = 160
        self.height = 120
        self.source_frames = 2
        self._payload = (file_name, file_path, data)
        self._seq = 0

    def next_frame_bgr(self) -> np.ndarray:
        # Encode payload length in top-left pixels as a trivial synthetic marker
        frame = np.full((self.height, self.width, 3), (40 + self._seq * 30, 80, 120), dtype=np.uint8)
        self._seq += 1
        return frame

    def close(self) -> None:
        pass


class _MockDecoder:
    def __init__(self, expected: tuple[str, str, bytes]) -> None:
        self._expected = expected
        self._seen = 0

    def push_bgr(self, _bgr: np.ndarray) -> _MockDecodeStatus:
        self._seen += 1
        return _MockDecodeStatus(is_complete=(self._seen >= 2), session_id=77)

    def take_result(self) -> _MockDecodedFile | None:
        if self._seen < 2:
            return None
        fname, fpath, data = self._expected
        return _MockDecodedFile(
            file_name=fname,
            file_path=fpath,
            data=data,
            sha256_hex=hashlib.sha256(data).hexdigest(),
        )

    def close(self) -> None:
        pass


class _MockProvider:
    codec_id = "mock-ext"
    display_name = "Mock Optical Codec"

    def __init__(self, *, allow_decode: bool) -> None:
        self._allow_decode = allow_decode
        self._last_encoded: tuple[str, str, bytes] | None = None

    @property
    def supports_encode(self) -> bool:
        return True

    @property
    def supports_decode(self) -> bool:
        return self._allow_decode

    def profiles(self) -> list[dict[str, object]]:
        return [
            {
                "name": "mock-fast",
                "canvas_w": 160,
                "canvas_h": 120,
                "description": "Synthetic test profile",
            }
        ]

    def create_encoder(
        self, profile_name: str, file_name: str, file_path: str, data: bytes
    ) -> _MockEncoder:
        assert profile_name == "mock-fast"
        self._last_encoded = (file_name, file_path, data)
        return _MockEncoder(file_name, file_path, data)

    def create_decoder(self) -> _MockDecoder:
        if not self._allow_decode:
            raise RuntimeError("decode unsupported")
        assert self._last_encoded is not None
        return _MockDecoder(self._last_encoded)


def test_encode_only_provider_encodes_and_does_not_register_decoder(tmp_path: Path) -> None:
    clear_registered_providers()
    try:
        register_codec_provider(_MockProvider(allow_decode=False))
        profs = list_external_profiles()
        assert any(p["name"] == "mock-fast" and not p["supports_decode"] for p in profs)
        assert list_decode_providers() == []
        assert has_encode_only_external_codecs() is True

        src = tmp_path / "demo.txt"
        src.write_bytes(b"hello external optical codec")
        plan = build_beam_plan([src], profile_name="mock-fast", repair_ratio=0.5)
        assert plan.source_frame_count == 2
        assert plan.repair_frame_count == 1
        assert plan.total_frames == 3
        pngs = export_beam_plan(plan, tmp_path / "frames", generate_viewer=False)
        assert len(pngs) == 3

        # Encode-only build must NOT decode mock frames
        res = unpack_sources(pngs, output_dir=tmp_path / "out_enc_only")
        assert res.is_complete is False
        assert res.transfers == []
    finally:
        clear_registered_providers()


def test_full_provider_roundtrip_encode_and_unpack(tmp_path: Path) -> None:
    clear_registered_providers()
    try:
        provider = _MockProvider(allow_decode=True)
        register_codec_provider(provider)
        assert len(list_decode_providers()) == 1

        src = tmp_path / "payload.bin"
        raw = b"verified external optical payload" * 10
        src.write_bytes(raw)
        plan = build_beam_plan([src], profile_name="mock-fast", repair_ratio=0.0)
        pngs = export_beam_plan(plan, tmp_path / "frames", generate_viewer=False)
        assert len(pngs) == 2

        res = unpack_sources(pngs, output_dir=tmp_path / "restored")
        assert res.is_complete is True
        assert len(res.transfers) == 1
        assert res.transfers[0].sha256_hex == hashlib.sha256(raw).hexdigest()
        assert (tmp_path / "restored" / "payload.bin").read_bytes() == raw
    finally:
        clear_registered_providers()
