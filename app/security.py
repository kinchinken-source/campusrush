import uuid
from datetime import UTC, datetime, timedelta

import jwt
from pwdlib import PasswordHash

from app.config import get_settings

password_hasher = PasswordHash.recommended()
# Constant fallback prevents username enumeration through skipping the expensive verifier.
dummy_hash = password_hasher.hash("campusrush-unused-fallback-password")


def make_token(user_id: uuid.UUID) -> str:
    settings = get_settings()
    now = datetime.now(UTC)
    return jwt.encode(
        {
            "sub": str(user_id),
            "iat": now,
            "exp": now + timedelta(minutes=settings.jwt_expiry_minutes),
            "iss": "campusrush",
            "aud": "campusrush-api",
        },
        settings.jwt_secret,
        algorithm="HS256",
    )


def decode_token(token: str) -> uuid.UUID:
    claims = jwt.decode(
        token,
        get_settings().jwt_secret,
        algorithms=["HS256"],
        issuer="campusrush",
        audience="campusrush-api",
        options={"require": ["sub", "exp", "iat"]},
    )
    return uuid.UUID(claims["sub"])
