"""End-to-end encode/unpack round-trip and CLI tests."""

from __future__ import annotations

import os
import random
from pathlib import Path

import pytest
from PIL import Image

from light_beam.batch import build_beam_plan, export_beam_plan
from light_beam.cli import main as cli_main
from light_beam.decoder import scan_image
from light_beam.profiles import MAX_IMAGE_HEIGHT, MAX_IMAGE_WIDTH
from light_beam.unpacker import unpack_sources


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
    plan = build_beam_plan(
        [src_file],
        base_dir=tmp_path / "repo",
        profile_name="balanced",
        repair_ratio=0.0,
    )
    image_paths = export_beam_plan(plan, enc_dir, generate_viewer=True)
    assert plan.source_frame_count == 1
    assert plan.files[0].file_name == "calculator.py"
    assert plan.files[0].encoded_path == "pkg/sub/calculator.py"
    assert (enc_dir / "calculator.py_viewer.html").is_file()

    with Image.open(image_paths[0]) as im:
        assert im.width <= MAX_IMAGE_WIDTH
        assert im.height <= MAX_IMAGE_HEIGHT
        assert im.size == (1920, 1080)

    out_dir = tmp_path / "decoded"
    dec = unpack_sources(image_paths, output_dir=out_dir)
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
    plan = build_beam_plan(
        [src_file],
        encoded_path="services/worker/big_script.py",
        profile_name="balanced",
        repair_ratio=0.0,
    )
    image_paths = export_beam_plan(plan, enc_dir)
    assert plan.source_frame_count >= 3

    # Inspect middle frame independently: must report filename, path, and series number!
    mid_idx = plan.source_frame_count // 2
    report = scan_image(image_paths[mid_idx])
    assert len(report.frames_reconstructed) == 1
    fb = next(iter(report.frames_reconstructed.values()))
    assert fb.metadata.file_name == "big_script.py"
    assert fb.metadata.file_path == "services/worker/big_script.py"
    assert fb.metadata.frame_index == mid_idx
    assert fb.metadata.total_frames == plan.source_frame_count

    # Shuffle frame order before unpacking
    shuffled = list(image_paths)
    rng.shuffle(shuffled)

    out_dir = tmp_path / "restored"
    dec = unpack_sources(shuffled, output_dir=out_dir)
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
    plan = build_beam_plan(
        [src_file],
        encoded_path="assets/données_テスト.bin",
        profile_name=profile,
        repair_ratio=0.0,
    )
    image_paths = export_beam_plan(plan, enc_dir, generate_viewer=False)
    for p in image_paths:
        with Image.open(p) as im:
            assert im.width <= MAX_IMAGE_WIDTH
            assert im.height <= MAX_IMAGE_HEIGHT

    dec_dir = tmp_path / f"dec_{profile}"
    dec = unpack_sources([enc_dir], output_dir=dec_dir)
    assert dec.transfers[0].complete
    assert (dec_dir / "assets" / "données_テスト.bin").read_bytes() == payload


def test_empty_file_and_720p_and_reject_over_1080p(tmp_path: Path) -> None:
    empty = tmp_path / "empty.py"
    empty.write_bytes(b"")

    # Reject dimensions larger than 1080p
    with pytest.raises(ValueError, match="1920"):
        build_beam_plan([empty], width=2560, height=1080)
    with pytest.raises(ValueError, match="1080"):
        build_beam_plan([empty], width=1920, height=1440)

    # 720p must work cleanly too
    plan = build_beam_plan(
        [empty],
        encoded_path="empty/empty.py",
        width=1280,
        height=720,
        profile_name="balanced",
        repair_ratio=0.0,
    )
    image_paths = export_beam_plan(plan, tmp_path / "enc720")
    with Image.open(image_paths[0]) as im:
        assert im.size == (1280, 720)

    dec = unpack_sources(image_paths, output_dir=tmp_path / "dec720")
    assert dec.transfers[0].complete
    assert (tmp_path / "dec720" / "empty" / "empty.py").read_bytes() == b""


def test_cli_end_to_end(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    src = tmp_path / "hello_cli.py"
    src.write_text("print('light-beam CLI works!')\n", encoding="utf-8")

    enc_dir = tmp_path / "cli_enc"
    dec_dir = tmp_path / "cli_dec"
    sim_jpg = tmp_path / "sim.jpg"

    assert (
        cli_main(
            [
                "encode",
                str(src),
                "-o",
                str(enc_dir),
                "--path",
                "demo/hello_cli.py",
                "--repair-ratio",
                "0",
            ]
        )
        == 0
    )
    pngs = sorted(enc_dir.glob("*.png"))
    assert len(pngs) == 1
    assert (enc_dir / "hello_cli.py_viewer.html").is_file()

    assert cli_main(["simulate-camera", str(pngs[0]), str(sim_jpg)]) == 0
    assert sim_jpg.is_file()

    assert cli_main(["inspect", str(sim_jpg)]) == 0
    out_inspect = capsys.readouterr().out
    assert "demo/hello_cli.py" in out_inspect
    assert "Series 1/1" in out_inspect

    assert cli_main(["unpack", str(sim_jpg), "-o", str(dec_dir)]) == 0
    assert (dec_dir / "demo" / "hello_cli.py").read_text(encoding="utf-8") == (
        "print('light-beam CLI works!')\n"
    )
