import hmac
from fastapi import Security, HTTPException, status
from fastapi.security.api_key import APIKeyHeader
from app.core.config import settings

api_key_header = APIKeyHeader(name="X-API-Key", auto_error=False)


async def verify_api_key(api_key: str = Security(api_key_header)) -> str:
    """
    Validates the X-API-Key header using a constant-time comparison to
    prevent timing-based side-channel attacks.

    Returns the reviewer identity string for audit logging.
    Raises HTTP 401 if the key is missing, 403 if it is invalid.
    """
    if not api_key:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Missing API Key. Include 'X-API-Key' in your request headers.",
        )
    # hmac.compare_digest() is constant-time — it does not short-circuit on mismatch,
    # so an attacker cannot recover the key by measuring response latency.
    if not hmac.compare_digest(api_key, settings.ADMIN_API_KEY):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Invalid API Key.",
        )
    # In a multi-user system, look up the reviewer identity from the DB here.
    return "admin_user"
