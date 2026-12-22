from uuid import UUID

from fastapi import APIRouter, Depends, Path, Request, Response, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_current_user_id
from app.core.errors import AppError
from app.db.session import get_db
from app.schemas.cart import CartItemAddRequest, CartItemUpdateRequest, CartResponse
from app.services.cart_service import (
    add_to_cart,
    clear_cart,
    get_cart,
    remove_cart_item,
    update_cart_item,
)

router = APIRouter(tags=["cart"])


def _reject_query_params(request: Request) -> None:
    if request.query_params:
        raise AppError(
            status_code=422,
            code="VALIDATION",
            message="Unsupported query parameter.",
            details={},
        )


@router.get(
    "/cart",
    response_model=CartResponse,
    status_code=status.HTTP_200_OK,
)
async def read_cart(
    request: Request,
    user_id: UUID = Depends(get_current_user_id),
    session: AsyncSession = Depends(get_db),
) -> CartResponse:
    """Return the authenticated user's active cart without creating a row."""
    _reject_query_params(request)
    return await get_cart(session, user_id)


@router.post(
    "/cart/items",
    response_model=CartResponse,
    status_code=status.HTTP_201_CREATED,
)
async def create_cart_item(
    request: Request,
    payload: CartItemAddRequest,
    user_id: UUID = Depends(get_current_user_id),
    session: AsyncSession = Depends(get_db),
) -> CartResponse:
    """Add a dish to the authenticated user's active cart (additive on duplicate dish_id)."""
    _reject_query_params(request)
    return await add_to_cart(session, user_id, payload)


@router.patch(
    "/cart/items/{dish_id}",
    response_model=CartResponse,
    status_code=status.HTTP_200_OK,
)
async def patch_cart_item(
    request: Request,
    payload: CartItemUpdateRequest,
    dish_id: str = Path(..., description="Dish identifier (e.g., D0001)."),
    user_id: UUID = Depends(get_current_user_id),
    session: AsyncSession = Depends(get_db),
) -> CartResponse:
    """Replace an item's quantity in the authenticated user's active cart (0 removes it)."""
    _reject_query_params(request)
    return await update_cart_item(session, user_id, dish_id, payload)


@router.delete(
    "/cart/items/{dish_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    response_class=Response,
)
async def delete_cart_item(
    request: Request,
    dish_id: str = Path(..., description="Dish identifier (e.g., D0001)."),
    user_id: UUID = Depends(get_current_user_id),
    session: AsyncSession = Depends(get_db),
) -> Response:
    """Remove a dish from the authenticated user's active cart."""
    _reject_query_params(request)
    await remove_cart_item(session, user_id, dish_id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.delete(
    "/cart",
    status_code=status.HTTP_204_NO_CONTENT,
    response_class=Response,
)
async def delete_cart(
    request: Request,
    user_id: UUID = Depends(get_current_user_id),
    session: AsyncSession = Depends(get_db),
) -> Response:
    """Idempotently clear the authenticated user's active cart."""
    _reject_query_params(request)
    await clear_cart(session, user_id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)
