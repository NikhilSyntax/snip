import secrets
import string

# Base62 uses 62 characters:
# 0-9 (10) + a-z (26) + A-Z (26) = 62.
BASE62_ALPHABET = string.digits + string.ascii_lowercase + string.ascii_uppercase


def encode_base62(number: int) -> str:
    """Convert a non-negative integer into a Base62 string."""

    if number < 0:
        raise ValueError("Number cannot be negative")

    if number == 0:
        return "0"

    result = ""

    while number > 0:
        remainder = number % 62
        result = BASE62_ALPHABET[remainder] + result
        number //= 62

    return result


def generate_code(length: int = 7) -> str:
    """Generate a cryptographically secure random short code."""

    if length <= 0:
        raise ValueError("Length must be greater than zero")

    return "".join(secrets.choice(BASE62_ALPHABET) for _ in range(length))
