import pytest

from app.modules.links.codes import (
    BASE62_ALPHABET,
    encode_base62,
    generate_code,
)

# BASE62 TESTS


def test_base62_zero():
    assert encode_base62(0) == "0"


def test_base62_single_digit():
    assert encode_base62(10) == "a"


def test_base62_multiple_digits():
    assert encode_base62(62) == "10"


def test_base62_large_number():
    # 3844 = 62 * 62
    assert encode_base62(3844) == "100"


def test_base62_negative_number():
    with pytest.raises(ValueError):
        encode_base62(-1)


# CODE GENERATOR TESTS


def test_generate_code_default_length():
    code = generate_code()
    assert len(code) == 7


def test_generate_code_custom_length():
    code = generate_code(10)
    assert len(code) == 10


def test_generate_code_uses_base62_characters():
    code = generate_code()

    assert all(character in BASE62_ALPHABET for character in code)


def test_generate_code_rejects_zero_length():
    with pytest.raises(ValueError):
        generate_code(0)


def test_generate_code_rejects_negative_length():
    with pytest.raises(ValueError):
        generate_code(-1)


def test_generate_code_uniqueness_sample():
    codes = {generate_code() for _ in range(1000)}

    # This is a probabilistic test, not a mathematical guarantee.
    assert len(codes) == 1000
