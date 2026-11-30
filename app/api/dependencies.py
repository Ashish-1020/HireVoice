from __future__ import annotations

import uuid
from collections.abc import Callable
from dataclasses import dataclass

import jwt
from fastapi import Depends, HTTPException, status
from fastapi.security import OAuth2PasswordBearer
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.security import decode_access_token
from app.database.session import get_db_session
from app.models import User
from app.models.enums import UserRole

oauth2_scheme = OAuth2PasswordBearer(tokenUrl=f"{get_settings().api_v1_prefix}/auth/token")

DbSession = Depends(get_db_session)


@dataclass(frozen=True)
class CurrentUser:
    id: uuid.UUID
    organization_id: uuid.UUID
    role: UserRole
    email: str


async def get_current_user(
    token: str = Depends(oauth2_scheme), session: AsyncSession = DbSession
) -> CurrentUser:
    unauthorized = HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Invalid or expired credentials",
        headers={"WWW-Authenticate": "Bearer"},
    )
    try:
        payload = decode_access_token(token)
        user_id = uuid.UUID(payload["sub"])
    except (jwt.PyJWTError, ValueError, KeyError):
        raise unauthorized from None
    user = (await session.execute(select(User).where(User.id == user_id))).scalar_one_or_none()
    # Re-check the DB so deactivated users / role changes take effect immediately.
    if user is None or not user.is_active or str(user.organization_id) != payload.get("org"):
        raise unauthorized
    return CurrentUser(id=user.id, organization_id=user.organization_id, role=user.role, email=user.email)


def require_roles(*roles: UserRole) -> Callable[..., CurrentUser]:
    async def checker(user: CurrentUser = Depends(get_current_user)) -> CurrentUser:
        if user.role not in roles:
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Insufficient permissions")
        return user

    return checker


# Read access: everyone in the org. Write access: admins + recruiters.
reader = Depends(get_current_user)
writer = Depends(require_roles(UserRole.ADMIN, UserRole.RECRUITER))
admin = Depends(require_roles(UserRole.ADMIN))
