"""Unit tests for RFC 9285 Base45 and Reed-Solomon erasure coding."""

from __future__ import annotations

import itertools
import os

import pytest

from light_beam.base45 import BASE45_ALPHABET, Base45Error, b45decode, b45encode
from light_beam.erasure import ErasureDecodeError, decode_shards, encode_shards


def test_base45_rfc_vectors() -> None:
    assert b45encode(b"AB") == "BB8"
    assert b45encode(b"Hello!!") == "%69 VD92EX0"
    assert b45encode(b"base-45") == "UJCLQE7W581"
    assert b45decode("BB8") == b"AB"
    assert b45decode("%69 VD92EX0") == b"Hello!!"
    assert b45decode("UJCLQE7W581") == b"base-45"


@pytest.mark.parametrize("length", [0, 1, 2, 3, 15, 16, 127, 256, 353])
def test_base45_roundtrip_arbitrary_bytes(length: int) -> None:
    data = bytes(range(256)) if length == 256 else os.urandom(length)
    encoded = b45encode(data)
    assert all(ch in BASE45_ALPHABET for ch in encoded)
    assert b45decode(encoded) == data


def test_base45_invalid_inputs() -> None:
    with pytest.raises(Base45Error):
        b45decode("A")
    with pytest.raises(Base45Error):
        b45decode("abc")  # lowercase not in QR alphanumeric alphabet
    with pytest.raises(Base45Error):
        b45decode(":::")  # overflows uint16
    with pytest.raises(Base45Error):
        b45decode("::")  # overflows uint8


def test_erasure_single_parity_all_drop_patterns() -> None:
    data_shards = [os.urandom(180) for _ in range(7)]
    all_shards = encode_shards(data_shards, parity_count=1)
    assert len(all_shards) == 8

    # Dropping any 1 of the 8 shards must reconstruct all 7 data shards exactly
    for drop_idx in range(8):
        present = {i: s for i, s in enumerate(all_shards) if i != drop_idx}
        recovered = decode_shards(present, data_count=7, parity_count=1, shard_len=180)
        assert recovered == data_shards

    # Dropping 2 shards when P=1 must fail
    present_too_few = {i: s for i, s in enumerate(all_shards) if i not in (1, 5)}
    with pytest.raises(ErasureDecodeError):
        decode_shards(present_too_few, data_count=7, parity_count=1, shard_len=180)


def test_erasure_double_parity_all_two_drop_patterns() -> None:
    data_shards = [os.urandom(64) for _ in range(6)]
    all_shards = encode_shards(data_shards, parity_count=2)
    assert len(all_shards) == 8

    # Dropping ANY 2 of the 8 shards must recover all 6 data shards cleanly
    for drop_a, drop_b in itertools.combinations(range(8), 2):
        present = {i: s for i, s in enumerate(all_shards) if i not in (drop_a, drop_b)}
        recovered = decode_shards(present, data_count=6, parity_count=2, shard_len=64)
        assert recovered == data_shards
