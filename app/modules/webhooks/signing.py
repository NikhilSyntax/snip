import hashlib
import hmac
import time

SIGNATURE_TOLERANCE_SECONDS = 300  # 5 minutes


def _decode_body(body: bytes | str) -> str:
    if isinstance(body, bytes):
        return body.decode("utf-8")
    return body


def sign(secret: str, timestamp: int | str, body: bytes | str) -> str:
    """
    Compute HMAC-SHA256 signature (`sha256=<hex>`) over `timestamp` and `body`.
    """
    body_text = _decode_body(body)
    signed_payload = f"{timestamp}.{body_text}".encode()
    digest = hmac.new(
        secret.encode("utf-8"),
        signed_payload,
        hashlib.sha256,
    ).hexdigest()
    return f"sha256={digest}"


def verify(
    secret: str,
    timestamp: int | str,
    body: bytes | str,
    signature: str,
    *,
    tolerance_seconds: int = SIGNATURE_TOLERANCE_SECONDS,
    now: float | None = None,
) -> bool:
    """
    Verify a Snip webhook signature using constant-time comparison and
    reject timestamps outside the allowed replay tolerance window (5 minutes).
    """
    try:
        ts_val = int(timestamp)
    except (TypeError, ValueError):
        return False

    current_time = now if now is not None else time.time()
    if abs(current_time - ts_val) > tolerance_seconds:
        return False

    if not signature.startswith("sha256="):
        return False

    expected = sign(secret, ts_val, body)
    return hmac.compare_digest(expected, signature)
