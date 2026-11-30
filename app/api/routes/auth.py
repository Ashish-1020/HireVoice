from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, status
from fastapi.security import OAuth2PasswordRequestForm
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.dependencies import CurrentUser, DbSession, admin, reader
from app.core.config import get_settings
from app.core.rate_limit import limit
from app.core.security import create_access_token
from app.models import User
from app.schemas.auth import RegisterRequest, TokenResponse, UserCreate, UserOut
from app.services import auth_service

router = APIRouter(prefix="/auth", tags=["auth"])


def _token_for(user: User) -> TokenResponse:
    return TokenResponse(
        access_token=create_access_token(user.id, user.organization_id, user.role.value),
        expires_in=get_settings().access_token_expire_minutes * 60,
    )


_login_limit = limit("login", lambda: get_settings().rate_limit_login_per_minute, 60)
_register_limit = limit("register", lambda: get_settings().rate_limit_register_per_hour, 3600)


@router.post("/register", response_model=TokenResponse, status_code=status.HTTP_201_CREATED,
             dependencies=[Depends(_register_limit)])
async def register(req: RegisterRequest, session: AsyncSession = DbSession) -> TokenResponse:
    """Create an organization and its first admin user."""
    if not get_settings().allow_self_registration:
        raise HTTPException(status_code=403, detail="Self-registration is disabled")
    _, user = await auth_service.register_organization(session, req)
    return _token_for(user)


@router.post("/token", response_model=TokenResponse, dependencies=[Depends(_login_limit)])
async def login(form: OAuth2PasswordRequestForm = Depends(), session: AsyncSession = DbSession) -> TokenResponse:
    """OAuth2 password flow: form fields `username` (email) and `password`."""
    user = await auth_service.authenticate(session, form.username, form.password)
    if user is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Incorrect email or password",
            headers={"WWW-Authenticate": "Bearer"},
        )
    return _token_for(user)


@router.get("/me", response_model=UserOut)
async def me(user: CurrentUser = reader, session: AsyncSession = DbSession) -> User:
    return await session.get(User, user.id)


@router.post("/users", response_model=UserOut, status_code=status.HTTP_201_CREATED)
async def create_user(req: UserCreate, user: CurrentUser = admin, session: AsyncSession = DbSession) -> User:
    """Admins add recruiters/viewers to their organization."""
    return await auth_service.create_user(session, user.organization_id, req)


@router.get("/users", response_model=list[UserOut])
async def list_users(user: CurrentUser = admin, session: AsyncSession = DbSession) -> list[User]:
    rows = await session.execute(
        select(User).where(User.organization_id == user.organization_id).order_by(User.created_at)
    )
    return list(rows.scalars())


@router.get("/config")
async def public_config() -> dict:
    """Non-secret settings the web dashboard needs before login."""
    s = get_settings()
    return {
        "app_name": s.app_name,
        "self_registration": s.allow_self_registration,
        "telephony_provider": s.telephony_provider,
        "environment": s.environment,
    }
