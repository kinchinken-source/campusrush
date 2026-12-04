import jwt
from fastapi import Depends
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from app.db import session_factory
from app.errors import DomainError
from app.models import User
from app.observability import measure
from app.schemas import UserOut
from app.security import decode_token

bearer = HTTPBearer(auto_error=False)


@measure("auth_ms")
async def current_user(
    credentials: HTTPAuthorizationCredentials | None = Depends(bearer),
) -> UserOut:
    if credentials is None:
        raise DomainError(401, "UNAUTHENTICATED", "Bearer token required")
    try:
        user_id = decode_token(credentials.credentials)
    except (jwt.InvalidTokenError, ValueError, TypeError) as exc:
        raise DomainError(401, "UNAUTHENTICATED", "Invalid or expired token") from exc
    async with session_factory() as session:
        user = await session.get(User, user_id)
        if user is None:
            raise DomainError(401, "UNAUTHENTICATED", "User no longer exists")
        return UserOut.model_validate(user)


async def admin_user(user: UserOut = Depends(current_user)) -> UserOut:
    if user.role != "admin":
        raise DomainError(403, "FORBIDDEN", "Administrator permission required")
    return user
