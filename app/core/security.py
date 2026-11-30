import hashlib
import secrets

from pwdlib import PasswordHash

# --------------------------------------------------
# 1. PASSWORD HASHING
# --------------------------------------------------

# Create a password hasher using pwdlib's recommended
# configuration, which uses Argon2.
password_hasher = PasswordHash.recommended()


def hash_password(password: str) -> str:
    """
    Convert a plain-text password into a secure Argon2 hash.

    Example:
        Input:  "mysecretpassword"
        Output: "$argon2id$v=19$m=..."

    We store the output, NEVER the original password.
    """
    return password_hasher.hash(password)


def verify_password(password: str, password_hash: str) -> bool:
    """
    Check whether a plain-text password matches its stored hash.

    Returns:
        True  -> Password is correct.
        False -> Password is incorrect.
    """
    return password_hasher.verify(password, password_hash)


# --------------------------------------------------
# 2. SECURE RANDOM TOKEN GENERATION
# --------------------------------------------------


def generate_token() -> str:
    """
    Generate a cryptographically secure random token.

    Used for:
        - Login sessions
        - Email verification
        - Password reset
        - API keys (later)

    token_urlsafe(32) uses 32 random bytes and returns
    a URL-safe string.
    """
    return secrets.token_urlsafe(32)


# --------------------------------------------------
# 3. TOKEN HASHING
# --------------------------------------------------


def hash_token(token: str) -> str:
    """
    Convert a raw token into a SHA-256 hash.

    Unlike passwords, tokens are already randomly generated
    and have high entropy, so a fast hash is appropriate.

    The database stores this hash, not the original token.
    """
    return hashlib.sha256(token.encode("utf-8")).hexdigest()
