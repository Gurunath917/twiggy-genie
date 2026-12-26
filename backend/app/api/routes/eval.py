from fastapi import APIRouter, Depends, Request, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.errors import AppError
from app.core.rate_limit import auth_rate_limiter, get_client_ip
from app.db.session import get_db
from app.schemas.eval_token import EvalTokenRequest, EvalTokenResponse
from app.services.auth_service import issue_eval_token

router = APIRouter(prefix="/eval", tags=["eval"])


@router.post("/token", response_model=EvalTokenResponse, status_code=status.HTTP_200_OK)
async def create_eval_token(
    request: Request,
    payload: EvalTokenRequest,
    session: AsyncSession = Depends(get_db),
) -> EvalTokenResponse:
    """Create a fresh isolated evaluation user and return a signed bearer JWT."""
    if request.query_params:
        raise AppError(
            status_code=422,
            code="VALIDATION",
            message="Unsupported query parameter.",
            details={},
        )
    settings = get_settings()
    await auth_rate_limiter.check(
        "eval_token",
        get_client_ip(request),
        settings.auth_rate_limit_eval_token_per_min,
    )
    return await issue_eval_token(session, payload)
