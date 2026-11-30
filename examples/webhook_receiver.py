"""
Example webhook receiver demonstrating how to verify Snip webhook signatures.

Run locally:
    WEBHOOK_SECRET=whsec_... uv run fastapi dev examples/webhook_receiver.py --port 9000
"""

import hashlib
import hmac
import json
import os
import time

from fastapi import FastAPI, Header, HTTPException, Request, status

app = FastAPI(title="Snip Example Webhook Receiver")

WEBHOOK_SECRET = os.environ.get("WEBHOOK_SECRET", "whsec_replace_me")
TOLERANCE_SECONDS = 300


def verify_snip_signature(
    secret: str, timestamp: str, raw_body: bytes, signature: str
) -> bool:
    try:
        ts_val = int(timestamp)
    except (TypeError, ValueError):
        return False

    if abs(time.time() - ts_val) > TOLERANCE_SECONDS:
        return False

    if not signature.startswith("sha256="):
        return False

    signed_payload = f"{ts_val}.{raw_body.decode('utf-8')}".encode()
    expected = (
        "sha256="
        + hmac.new(secret.encode("utf-8"), signed_payload, hashlib.sha256).hexdigest()
    )
    return hmac.compare_digest(expected, signature)


@app.post("/webhook")
async def receive_webhook(
    request: Request,
    x_snip_timestamp: str = Header(...),
    x_snip_signature: str = Header(...),
) -> dict[str, object]:
    raw_body = await request.body()

    if not verify_snip_signature(
        WEBHOOK_SECRET, x_snip_timestamp, raw_body, x_snip_signature
    ):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or expired webhook signature.",
        )

    event = json.loads(raw_body)
    print(f"Verified Snip webhook: id={event.get('id')} type={event.get('type')}")
    return {"received": True, "event_id": event.get("id")}
