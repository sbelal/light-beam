"""Unit tests for binary wire protocol, CRC checking, and path sanitization."""

from __future__ import annotations

import pytest

from light_beam.protocol import (
    COMPRESSION_NONE,
    FRAME_HEADER_V1_STRUCT,
    FRAME_MAGIC_V1,
    ProtocolError,
    build_frame_packets,
    normalize_encoded_path,
    pack_tile,
    reassemble_file,
    reconstruct_frame_from_tiles,
    sanitize_output_relpath,
    unpack_frame_block,
    unpack_tile,
)


def test_tile_pack_unpack_and_crc_detection() -> None:
    frames, _tid, _sha, _comp = build_frame_packets(
        raw_bytes=b"print('hello world')\n",
        file_name="hello.py",
        file_path="scripts/hello.py",
        data_tiles=7,
        parity_tiles=1,
        max_tile_bytes=206,
    )
    assert len(frames) == 1
    pkt = frames[0][0]
    raw = pack_tile(pkt)
    assert unpack_tile(raw) == pkt

    # Flip one bit in payload -> CRC must fail
    corrupted = bytearray(raw)
    corrupted[-1] ^= 0x01
    with pytest.raises(ProtocolError, match="CRC mismatch"):
        unpack_tile(bytes(corrupted))


def test_multi_frame_protocol_roundtrip_with_erasure() -> None:
    source = "".join(
        f"def compute_{i:04d}(x):\n    return x * {i} + {(i * 7919) % 10007}\n"
        for i in range(120)
    ).encode("utf-8")
    frames_tiles, _tid, sha, _comp = build_frame_packets(
        raw_bytes=source,
        file_name="compute.py",
        file_path="src/math/compute.py",
        data_tiles=6,
        parity_tiles=2,
        max_tile_bytes=82,
    )
    assert len(frames_tiles) > 1

    decoded_frames = {}
    for f_idx, tile_list in enumerate(frames_tiles):
        # Drop 2 tiles per frame to verify RS(6+2) recovery inside protocol
        subset = {t.tile_index: t for t in tile_list if t.tile_index not in (0, 3)}
        fb = reconstruct_frame_from_tiles(subset)
        assert fb.metadata.file_name == "compute.py"
        assert fb.metadata.file_path == "src/math/compute.py"
        assert fb.metadata.frame_index == f_idx
        assert fb.metadata.total_frames == len(frames_tiles)
        decoded_frames[f_idx] = fb

    restored, meta = reassemble_file(decoded_frames)
    assert restored == source
    assert meta.file_sha256 == sha


def test_path_normalization_and_traversal_sanitization() -> None:
    assert normalize_encoded_path(r"C:\Users\dev\app\main.py") == "Users/dev/app/main.py"
    assert normalize_encoded_path("/etc/shadow") == "etc/shadow"
    assert normalize_encoded_path("../../evil/../secret.py") == "secret.py"
    assert normalize_encoded_path("../../app/sub/secret.py") == "app/sub/secret.py"

    safe = sanitize_output_relpath("../../etc/passwd", "passwd")
    assert ".." not in safe.parts
    assert not safe.is_absolute()
    assert str(safe) == "etc/passwd"

    fallback = sanitize_output_relpath("../../../", "script.py")
    assert str(fallback) == "script.py"


def test_lbf2_batch_metadata_and_lbf1_backward_compat() -> None:
    import hashlib

    frames_tiles, tid, _sha, _comp = build_frame_packets(
        raw_bytes=b"hello set metadata\n" * 60,
        file_name="part.py",
        file_path="pkg/part.py",
        data_tiles=6,
        parity_tiles=2,
        max_tile_bytes=82,
        compress=False,
        batch_id=0xCAFEBABE,
        batch_start_index=5,
        batch_total_frames=20,
    )
    assert len(frames_tiles) >= 2
    for f_idx, tile_list in enumerate(frames_tiles):
        fb = reconstruct_frame_from_tiles({t.tile_index: t for t in tile_list})
        assert fb.metadata.transfer_id == tid
        assert fb.metadata.frame_index == f_idx
        assert fb.metadata.total_frames == len(frames_tiles)
        assert fb.metadata.batch_id == 0xCAFEBABE
        assert fb.metadata.batch_frame_index == 5 + f_idx
        assert fb.metadata.batch_total_frames == 20

    # Legacy LBF1 frame block must still decode cleanly with single-file fallback set fields
    payload = b"legacy v1 content"
    sha = hashlib.sha256(payload).digest()
    name_b = b"old.txt"
    path_b = b"dir/old.txt"
    raw_v1 = (
        FRAME_HEADER_V1_STRUCT.pack(
            FRAME_MAGIC_V1,
            len(payload),
            sha,
            COMPRESSION_NONE,
            len(payload),
            0,
            len(payload),
            len(name_b),
            len(path_b),
        )
        + name_b
        + path_b
        + payload
    )
    fb_v1 = unpack_frame_block(raw_v1, transfer_id=0x12345678, frame_index=1, total_frames=3)
    assert fb_v1.metadata.file_name == "old.txt"
    assert fb_v1.metadata.file_path == "dir/old.txt"
    assert fb_v1.metadata.batch_id == 0x12345678
    assert fb_v1.metadata.batch_frame_index == 1
    assert fb_v1.metadata.batch_total_frames == 3
    assert fb_v1.chunk_data == payload
