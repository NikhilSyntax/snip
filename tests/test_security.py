from app.core.security import (
    generate_token,
    hash_password,
    hash_token,
    verify_password,
)

# PASSWORD TESTS


def test_password_is_hashed():
    password = "my-strong-password"

    password_hash = hash_password(password)

    # The stored value must not be the original password.
    assert password_hash != password

    # Argon2 hashes should identify their algorithm.
    assert password_hash.startswith("$argon2")


def test_correct_password_is_verified():
    password = "my-strong-password"

    password_hash = hash_password(password)

    assert verify_password(password, password_hash) is True


def test_wrong_password_is_rejected():
    password_hash = hash_password("my-strong-password")

    assert verify_password("wrong-password", password_hash) is False


def test_same_password_produces_different_hashes():
    password = "my-strong-password"

    first_hash = hash_password(password)
    second_hash = hash_password(password)

    # Argon2 automatically generates a different salt each time.
    assert first_hash != second_hash

    # Both hashes should still verify the original password.
    assert verify_password(password, first_hash)
    assert verify_password(password, second_hash)


# TOKEN TESTS


def test_generate_token():
    token = generate_token()

    assert isinstance(token, str)
    assert len(token) > 0


def test_generated_tokens_are_different():
    first_token = generate_token()
    second_token = generate_token()

    assert first_token != second_token


def test_hash_token():
    token = "example-random-token"

    token_hash = hash_token(token)

    assert token_hash != token
    assert len(token_hash) == 64


def test_same_token_produces_same_hash():
    token = "example-random-token"

    assert hash_token(token) == hash_token(token)


def test_different_tokens_produce_different_hashes():
    assert hash_token("token-one") != hash_token("token-two")
