import math
import random

import pytest

from shortlink.codes import (
    BASE62_ALPHABET,
    CODE_LENGTH,
    CODE_SPACE,
    SCRAMBLE_A,
    SCRAMBLE_B,
    code_for_id,
    decode_base62,
    encode_base62,
    random_code,
    scramble,
    unscramble,
)


def test_random_code_shape():
    codes = [random_code() for _ in range(1000)]

    assert all(len(code) == CODE_LENGTH == 7 for code in codes)
    assert all(char in BASE62_ALPHABET for code in codes for char in code)
    assert len(set(codes)) > 990


def test_base62_alphabet_order():
    assert BASE62_ALPHABET == ("0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz")


def roundtrip_sample() -> list[int]:
    rng = random.Random(20261130)
    edges = [0, 1, 61, 62, 10**9, CODE_SPACE - 1]
    return edges + [rng.randrange(CODE_SPACE) for _ in range(1000)]


def test_encode_known_values():
    assert encode_base62(0) == "0000000"
    assert encode_base62(61) == "000000z"
    assert encode_base62(62) == "0000010"
    assert encode_base62(CODE_SPACE - 1) == "zzzzzzz"


def test_encode_out_of_range():
    with pytest.raises(ValueError):
        encode_base62(-1)
    with pytest.raises(ValueError):
        encode_base62(CODE_SPACE)


def test_roundtrip_base62():
    for n in roundtrip_sample():
        assert decode_base62(encode_base62(n)) == n


def test_decode_rejects_invalid_input():
    with pytest.raises(ValueError):
        decode_base62("000000")  # wrong length
    with pytest.raises(ValueError):
        decode_base62("00000000")  # wrong length
    with pytest.raises(ValueError):
        decode_base62("00000-0")  # character outside the alphabet
    with pytest.raises(ValueError):
        decode_base62("0000 00")  # whitespace is not base62


def test_scramble_constants_valid():
    assert math.gcd(SCRAMBLE_A, CODE_SPACE) == 1
    assert 0 <= SCRAMBLE_B < CODE_SPACE


def test_scramble_roundtrip():
    for n in roundtrip_sample():
        assert unscramble(scramble(n)) == n


def test_scramble_no_collisions_on_range():
    assert len({scramble(n) for n in range(1, 100_001)}) == 100_000


def test_consecutive_ids_dont_look_sequential():
    codes = [code_for_id(n) for n in range(1, 21)]

    prefixes = [code[:5] for code in codes]
    assert len(set(prefixes)) == len(prefixes)
