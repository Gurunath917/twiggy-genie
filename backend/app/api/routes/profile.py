from uuid import UUID

from fastapi import APIRouter, Depends, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_current_user, get_current_user_id
from app.db.session import get_db
from app.models.user import User
from app.schemas.auth import UserOut
from app.schemas.profile import ProfileUpdateRequest
from app.services.profile_service import build_user_out, update_user_profile

router = APIRouter(tags=["profile"])


@router.get("/me", response_model=UserOut, status_code=status.HTTP_200_OK)
async def get_me(
    current_user: User = Depends(get_current_user),
) -> UserOut:
    """Return the authenticated user's identity and profile."""
    return build_user_out(current_user)


@router.patch("/me", response_model=UserOut, status_code=status.HTTP_200_OK)
async def patch_me(
    payload: ProfileUpdateRequest,
    user_id: UUID = Depends(get_current_user_id),
    session: AsyncSession = Depends(get_db),
) -> UserOut:
    """Partially update the authenticated user's profile and allergen preferences."""
    return await update_user_profile(session, user_id, payload)
