"""Generic runtime plugin registry for optional external optical codecs.

External codec packages register under the ``light_beam.codecs`` entry-point
group, returning an object implementing ``OpticalCodecProvider``. When no
external codecs are installed, ``light-beam`` operates strictly in its built-in
QR mode with zero external dependencies.
"""

from __future__ import annotations

import threading
from importlib.metadata import entry_points
from typing import Any, Protocol, runtime_checkable

CODEC_ENTRY_POINT_GROUP = "light_beam.codecs"


@runtime_checkable
class OpticalCodecEncoder(Protocol):
    """Frame-streaming encoder returned by an external OpticalCodecProvider."""

    width: int
    height: int
    source_frames: int

    def next_frame_bgr(self) -> Any: ...

    def close(self) -> None: ...


@runtime_checkable
class OpticalCodecDecoder(Protocol):
    """Multi-frame optical decoder returned by an external OpticalCodecProvider."""

    def push_bgr(self, bgr: Any) -> Any: ...

    def take_result(self) -> Any: ...

    def close(self) -> None: ...


@runtime_checkable
class OpticalCodecProvider(Protocol):
    """Contract for optional optical codec plugins discovered via entry points."""

    codec_id: str
    display_name: str

    @property
    def supports_encode(self) -> bool: ...

    @property
    def supports_decode(self) -> bool: ...

    def profiles(self) -> list[dict[str, Any]]: ...

    def create_encoder(
        self, profile_name: str, file_name: str, file_path: str, data: bytes
    ) -> OpticalCodecEncoder: ...

    def create_decoder(self) -> OpticalCodecDecoder: ...


_LOCK = threading.Lock()
_CACHED_ENTRY_PROVIDERS: list[OpticalCodecProvider] | None = None
_MANUAL_PROVIDERS: list[OpticalCodecProvider] = []


def register_codec_provider(provider: OpticalCodecProvider) -> None:
    """Programmatically register an OpticalCodecProvider (primarily for tests)."""
    with _LOCK:
        _MANUAL_PROVIDERS[:] = [
            p for p in _MANUAL_PROVIDERS if p.codec_id != provider.codec_id
        ]
        _MANUAL_PROVIDERS.append(provider)


def clear_registered_providers() -> None:
    """Remove all programmatically registered providers and reset discovery cache."""
    global _CACHED_ENTRY_PROVIDERS
    with _LOCK:
        _MANUAL_PROVIDERS.clear()
        _CACHED_ENTRY_PROVIDERS = None


def discover_codec_providers(*, force_reload: bool = False) -> list[OpticalCodecProvider]:
    """Return all installed external OpticalCodecProvider instances."""
    global _CACHED_ENTRY_PROVIDERS
    with _LOCK:
        if _CACHED_ENTRY_PROVIDERS is None or force_reload:
            discovered: list[OpticalCodecProvider] = []
            seen_ids: set[str] = set()
            try:
                eps = entry_points(group=CODEC_ENTRY_POINT_GROUP)
            except TypeError:
                eps = entry_points().get(CODEC_ENTRY_POINT_GROUP, ())  # type: ignore[union-attr]
            for ep in eps:
                try:
                    factory = ep.load()
                    provider = factory() if callable(factory) else factory
                    if (
                        provider is not None
                        and hasattr(provider, "codec_id")
                        and hasattr(provider, "profiles")
                        and provider.codec_id not in seen_ids
                    ):
                        discovered.append(provider)
                        seen_ids.add(provider.codec_id)
                except Exception:
                    # Broken or incompatible optional plugin must never break built-in QR mode
                    continue
            _CACHED_ENTRY_PROVIDERS = discovered

        merged: list[OpticalCodecProvider] = list(_MANUAL_PROVIDERS)
        manual_ids = {p.codec_id for p in merged}
        for p in _CACHED_ENTRY_PROVIDERS:
            if p.codec_id not in manual_ids:
                merged.append(p)
        return merged


def list_external_profiles() -> list[dict[str, Any]]:
    """Return metadata dicts for every encode-capable external optical profile."""
    out: list[dict[str, Any]] = []
    for provider in discover_codec_providers():
        if not getattr(provider, "supports_encode", False):
            continue
        for p in provider.profiles():
            item = dict(p)
            item.setdefault("codec_id", provider.codec_id)
            item["supports_encode"] = bool(provider.supports_encode)
            item["supports_decode"] = bool(provider.supports_decode)
            out.append(item)
    return out


def get_external_profile(
    profile_name: str,
) -> tuple[OpticalCodecProvider, dict[str, Any]] | None:
    """Look up an external codec profile by name (case-insensitive)."""
    key = profile_name.strip().lower()
    if not key:
        return None
    for provider in discover_codec_providers():
        if not getattr(provider, "supports_encode", False):
            continue
        for p in provider.profiles():
            if str(p.get("name", "")).strip().lower() == key:
                return provider, dict(p)
    return None


def list_decode_providers() -> list[OpticalCodecProvider]:
    """Return only installed external providers that support optical decoding."""
    return [
        p
        for p in discover_codec_providers()
        if bool(getattr(p, "supports_decode", False))
    ]


def has_encode_only_external_codecs() -> bool:
    """True when at least one external codec is installed in encode-only mode."""
    return any(
        bool(getattr(p, "supports_encode", False))
        and not bool(getattr(p, "supports_decode", False))
        for p in discover_codec_providers()
    )
