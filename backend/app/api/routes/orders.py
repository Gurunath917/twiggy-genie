from uuid import UUID

from fastapi import APIRouter, Body, Depends, Path, Request, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_current_user_id
from app.core.errors import AppError
from app.db.session import get_db
from app.schemas.order import (
    OrderCancelRequest,
    OrderCancelResponse,
    OrderConsentRequest,
    OrderConsentResponse,
    OrderDetailResponse,
    OrderListResponse,
    OrderPlaceRequest,
    OrderPlaceResponse,
    OrderPreviewRequest,
    OrderPreviewResponse,
)
from app.services.order_service import (
    cancel_order,
    get_order_detail,
    list_orders,
    place_order,
    preview_order,
    record_consent,
)

router = APIRouter(tags=["orders"])


def _reject_query_params(request: Request) -> None:
    if request.query_params:
        raise AppError(
            status_code=422,
            code="VALIDATION",
            message="Unsupported query parameter.",
            details={},
        )


@router.post(
    "/orders/preview",
    response_model=OrderPreviewResponse,
    status_code=status.HTTP_200_OK,
)
async def create_order_preview(
    request: Request,
    payload: OrderPreviewRequest | None = Body(default=None),
    user_id: UUID = Depends(get_current_user_id),
    session: AsyncSession = Depends(get_db),
) -> OrderPreviewResponse:
    """Validate cart and mint a single-use PENDING order confirmation."""
    _reject_query_params(request)
    return await preview_order(session, user_id, payload)


@router.post(
    "/orders/confirmations/{confirmation_id}/consent",
    response_model=OrderConsentResponse,
    status_code=status.HTTP_200_OK,
)
async def submit_order_consent(
    request: Request,
    payload: OrderConsentRequest,
    confirmation_id: UUID = Path(..., description="Order confirmation UUID."),
    user_id: UUID = Depends(get_current_user_id),
    session: AsyncSession = Depends(get_db),
) -> OrderConsentResponse:
    """Record explicit step-1 or step-2 user consent on an active confirmation."""
    _reject_query_params(request)
    return await record_consent(session, user_id, confirmation_id, payload)


@router.post(
    "/orders",
    response_model=OrderPlaceResponse,
    status_code=status.HTTP_201_CREATED,
)
async def create_order(
    request: Request,
    payload: OrderPlaceRequest,
    user_id: UUID = Depends(get_current_user_id),
    session: AsyncSession = Depends(get_db),
) -> OrderPlaceResponse:
    """Atomically claim a consented confirmation and place an order."""
    _reject_query_params(request)
    return await place_order(session, user_id, payload)


@router.get(
    "/orders",
    response_model=OrderListResponse,
    status_code=status.HTTP_200_OK,
)
async def read_orders(
    request: Request,
    user_id: UUID = Depends(get_current_user_id),
    session: AsyncSession = Depends(get_db),
) -> OrderListResponse:
    """Return the authenticated user's order history ordered newest-first."""
    _reject_query_params(request)
    return await list_orders(session, user_id)


@router.get(
    "/orders/{id}",
    response_model=OrderDetailResponse,
    status_code=status.HTTP_200_OK,
)
async def read_order_detail(
    request: Request,
    id: UUID = Path(..., description="Order UUID."),
    user_id: UUID = Depends(get_current_user_id),
    session: AsyncSession = Depends(get_db),
) -> OrderDetailResponse:
    """Return an owned order and its chronological status event timeline."""
    _reject_query_params(request)
    return await get_order_detail(session, user_id, id)


@router.post(
    "/orders/{id}/cancel",
    response_model=OrderCancelResponse,
    status_code=status.HTTP_200_OK,
)
async def cancel_user_order(
    request: Request,
    id: UUID = Path(..., description="Order UUID."),
    payload: OrderCancelRequest | None = Body(default=None),
    user_id: UUID = Depends(get_current_user_id),
    session: AsyncSession = Depends(get_db),
) -> OrderCancelResponse:
    """Cancel an owned order while in PLACED or ACCEPTED status."""
    _reject_query_params(request)
    return await cancel_order(session, user_id, id, payload)
