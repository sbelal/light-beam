"""End-to-end encode/decode round-trip and CLI tests."""

from __future__ import annotations

import os
import random
from pathlib import Path

import pytest
from PIL import Image

from light_beam.cli import main as cli_main
from light_beam.decoder import decode_images, scan_image
from light_beam.encoder import encode_file
from light_beam.profiles import MAX_IMAGE_HEIGHT, MAX_IMAGE_WIDTH


def test_single_frame_python_file_roundtrip(tmp_path: Path) -> None:
    src_dir = tmp_path / "repo" / "pkg" / "sub"
    src_dir.mkdir(parents=True)
    src_file = src_dir / "calculator.py"
    content = (
        '"""Simple calculator module."""\n\n'
        "def add(a: int, b: int) -> int:\n"
        "    return a + b\n\n"
        "def multiply(a: int, b: int) -> int:\n"
        "    return a * b\n"
    )
    src_file.write_text(content, encoding="utf-8")

    enc_dir = tmp_path / "encoded"
    enc = encode_file(src_file, enc_dir, base_dir=tmp_path / "repo", profile_name="balanced")
    assert enc.total_frames == 1
    assert enc.file_name == "calculator.py"
    assert enc.encoded_path == "pkg/sub/calculator.py"
    assert enc.viewer_path is not None and enc.viewer_path.is_file()

    with Image.open(enc.image_paths[0]) as im:
        assert im.width <= MAX_IMAGE_WIDTH
        assert im.height <= MAX_IMAGE_HEIGHT
        assert im.size == (1920, 1080)

    out_dir = tmp_path / "decoded"
    dec = decode_images(enc.image_paths, output_dir=out_dir)
    assert len(dec.recovered_files) == 1
    restored = out_dir / "pkg" / "sub" / "calculator.py"
    assert restored.is_file()
    assert restored.read_text(encoding="utf-8") == content


def test_multi_frame_shuffled_decode_and_inspect(tmp_path: Path) -> None:
    src_file = tmp_path / "big_script.py"
    # Build a realistic ~18 KB non-trivial Python file that spans multiple 1080p frames
    lines = ["# Auto-generated test module\n"]
    rng = random.Random(12345)
    for i in range(420):
        tok = "".join(rng.choices("abcdefghijklmnopqrstuvwxyz0123456789", k=24))
        lines.append(f"def fn_{i:03d}(x_{i}):\n    return '{tok}' + str(x_{i} + {i})\n")
    original = "".join(lines).encode("utf-8")
    src_file.write_bytes(original)

    enc_dir = tmp_path / "frames"
    enc = encode_file(
        src_file,
        enc_dir,
        encoded_path="services/worker/big_script.py",
        profile_name="balanced",
    )
    assert enc.total_frames >= 3

    # Inspect middle frame independently: must report filename, path, and series number!
    mid_idx = enc.total_frames // 2
    report = scan_image(enc.image_paths[mid_idx])
    assert len(report.frames_reconstructed) == 1
    fb = next(iter(report.frames_reconstructed.values()))
    assert fb.metadata.file_name == "big_script.py"
    assert fb.metadata.file_path == "services/worker/big_script.py"
    assert fb.metadata.frame_index == mid_idx
    assert fb.metadata.total_frames == enc.total_frames

    # Shuffle frame order before decoding
    shuffled = list(enc.image_paths)
    rng.shuffle(shuffled)

    out_dir = tmp_path / "restored"
    dec = decode_images(shuffled, output_dir=out_dir)
    assert len(dec.transfers) == 1
    assert dec.transfers[0].complete is True
    restored = out_dir / "services" / "worker" / "big_script.py"
    assert restored.read_bytes() == original


@pytest.mark.parametrize("profile", ["robust", "balanced", "dense"])
def test_all_profiles_binary_and_unicode(tmp_path: Path, profile: str) -> None:
    src_file = tmp_path / "données_テスト.bin"
    payload = os.urandom(900)  # incompressible random binary
    src_file.write_bytes(payload)

    enc_dir = tmp_path / f"enc_{profile}"
    enc = encode_file(
        src_file,
        enc_dir,
        encoded_path="assets/données_テスト.bin",
        profile_name=profile,
        generate_viewer=False,
    )
    for p in enc.image_paths:
        with Image.open(p) as im:
            assert im.width <= MAX_IMAGE_WIDTH
            assert im.height <= MAX_IMAGE_HEIGHT

    dec_dir = tmp_path / f"dec_{profile}"
    dec = decode_images([enc_dir], output_dir=dec_dir)
    assert dec.transfers[0].complete
    assert (dec_dir / "assets" / "données_テスト.bin").read_bytes() == payload


def test_empty_file_and_720p_and_reject_over_1080p(tmp_path: Path) -> None:
    empty = tmp_path / "empty.py"
    empty.write_bytes(b"")

    # Reject dimensions larger than 1080p
    with pytest.raises(ValueError, match="1920"):
        encode_file(empty, tmp_path / "bad_w", width=2560, height=1080)
    with pytest.raises(ValueError, match="1080"):
        encode_file(empty, tmp_path / "bad_h", width=1920, height=1440)

    # 720p must work cleanly too
    enc = encode_file(
        empty,
        tmp_path / "enc720",
        encoded_path="empty/empty.py",
        width=1280,
        height=720,
        profile_name="balanced",
    )
    with Image.open(enc.image_paths[0]) as im:
        assert im.size == (1280, 720)

    dec = decode_images(enc.image_paths, output_dir=tmp_path / "dec720")
    assert dec.transfers[0].complete
    assert (tmp_path / "dec720" / "empty" / "empty.py").read_bytes() == b""


def test_cli_end_to_end(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    src = tmp_path / "hello_cli.py"
    src.write_text("print('light-beam CLI works!')\n", encoding="utf-8")

    enc_dir = tmp_path / "cli_enc"
    dec_dir = tmp_path / "cli_dec"
    sim_jpg = tmp_path / "sim.jpg"

    assert cli_main(["encode", str(src), "-o", str(enc_dir), "--path", "demo/hello_cli.py"]) == 0
    pngs = sorted(enc_dir.glob("*.png"))
    assert len(pngs) == 1

    assert cli_main(["simulate-camera", str(pngs[0]), str(sim_jpg)]) == 0
    assert sim_jpg.is_file()

    assert cli_main(["inspect", str(sim_jpg)]) == 0
    out_inspect = capsys.readouterr().out
    assert "demo/hello_cli.py" in out_inspect
    assert "Series 1/1" in out_inspect

    assert cli_main(["decode", str(sim_jpg), "-o", str(dec_dir)]) == 0
    assert (dec_dir / "demo" / "hello_cli.py").read_text(encoding="utf-8") == (
        "print('light-beam CLI works!')\n"
    )
