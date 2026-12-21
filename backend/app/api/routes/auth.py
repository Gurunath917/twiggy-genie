from fastapi import APIRouter, Depends, Request, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.rate_limit import auth_rate_limiter, get_client_ip
from app.db.session import get_db
from app.schemas.auth import (
    LoginRequest,
    LoginResponse,
    RegisterRequest,
    RegisterResponse,
)
from app.services.auth_service import authenticate_user, register_user

router = APIRouter(prefix="/auth", tags=["auth"])


@router.post("/register", response_model=RegisterResponse, status_code=status.HTTP_201_CREATED)
async def register(
    request: Request,
    payload: RegisterRequest,
    session: AsyncSession = Depends(get_db),
) -> RegisterResponse:
    """Register a new user account with profile and allergen preferences."""
    settings = get_settings()
    await auth_rate_limiter.check(
        "register",
        get_client_ip(request),
        settings.auth_rate_limit_register_per_min,
    )
    user_out = await register_user(session, payload)
    return RegisterResponse(user=user_out)


@router.post("/login", response_model=LoginResponse, status_code=status.HTTP_200_OK)
async def login(
    request: Request,
    payload: LoginRequest,
    session: AsyncSession = Depends(get_db),
) -> LoginResponse:
    """Authenticate an existing user and issue a bearer JWT."""
    settings = get_settings()
    await auth_rate_limiter.check(
        "login",
        get_client_ip(request),
        settings.auth_rate_limit_login_per_min,
    )
    return await authenticate_user(session, payload)
