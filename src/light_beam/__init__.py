"""light-beam: Optical file & codebase transfer via <=1080p images."""

from .batch import BeamPlan, build_beam_plan, collect_source_files, export_beam_plan
from .capture import (
    CaptureResult,
    StabilityDetector,
    capture_airgap,
    capture_synced,
)
from .decoder import (
    BatchSetStatus,
    DecodeResult,
    DecoderSession,
    ImageScanReport,
    TransferStatus,
    decode_images,
    scan_image,
)
from .encoder import EncodeResult, encode_file
from .profiles import (
    DEFAULT_PROFILE,
    MAX_IMAGE_HEIGHT,
    MAX_IMAGE_WIDTH,
    PROFILES,
    Profile,
    get_profile,
)
from .unpacker import UnpackResult, unpack_sources

__all__ = [
    "DEFAULT_PROFILE",
    "MAX_IMAGE_HEIGHT",
    "MAX_IMAGE_WIDTH",
    "PROFILES",
    "BatchSetStatus",
    "BeamPlan",
    "CaptureResult",
    "DecodeResult",
    "DecoderSession",
    "EncodeResult",
    "ImageScanReport",
    "Profile",
    "StabilityDetector",
    "TransferStatus",
    "UnpackResult",
    "build_beam_plan",
    "capture_airgap",
    "capture_synced",
    "collect_source_files",
    "decode_images",
    "encode_file",
    "export_beam_plan",
    "get_profile",
    "scan_image",
    "unpack_sources",
]

__version__ = "0.2.0"
