from __future__ import annotations

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import ConflictError
from app.core.security import hash_password, verify_password
from app.models import Organization, User
from app.models.enums import UserRole
from app.schemas.auth import RegisterRequest, UserCreate


async def register_organization(session: AsyncSession, req: RegisterRequest) -> tuple[Organization, User]:
    org = Organization(name=req.organization_name, slug=req.organization_slug)
    user = User(
        organization=org,
        email=req.email.lower(),
        full_name=req.full_name,
        hashed_password=hash_password(req.password),
        role=UserRole.ADMIN,
    )
    session.add_all([org, user])
    try:
        await session.flush()
    except IntegrityError as exc:
        await session.rollback()
        raise ConflictError("organization slug or email already registered") from exc
    await session.commit()
    return org, user


async def create_user(session: AsyncSession, organization_id, req: UserCreate) -> User:
    user = User(
        organization_id=organization_id,
        email=req.email.lower(),
        full_name=req.full_name,
        hashed_password=hash_password(req.password),
        role=req.role,
    )
    session.add(user)
    try:
        await session.flush()
    except IntegrityError as exc:
        await session.rollback()
        raise ConflictError("email already registered") from exc
    await session.commit()
    return user


async def authenticate(session: AsyncSession, email: str, password: str) -> User | None:
    user = (
        await session.execute(select(User).where(func.lower(User.email) == email.lower()))
    ).scalar_one_or_none()
    if user is None:
        # Spend comparable time to avoid user enumeration via timing.
        verify_password(password, "scrypt$16384$8$1$AAAAAAAAAAAAAAAAAAAAAA==$AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA=")
        return None
    if not user.is_active or not verify_password(password, user.hashed_password):
        return None
    return user
