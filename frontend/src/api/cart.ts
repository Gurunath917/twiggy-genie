import { apiRequest } from "./client";
import type {
  CartItemAddRequest,
  CartItemUpdateRequest,
  CartResponse,
} from "./types";

/**
 * Typed cart API client strictly matching backend/app/api/routes/cart.py.
 * Backend rejects query params on all cart endpoints and never accepts client totals/owner IDs.
 */

export function getCartApi(signal?: AbortSignal): Promise<CartResponse> {
  return apiRequest<CartResponse>("/api/cart", {
    method: "GET",
    auth: true,
    signal,
  });
}

export function addCartItemApi(payload: CartItemAddRequest): Promise<CartResponse> {
  return apiRequest<CartResponse>("/api/cart/items", {
    method: "POST",
    body: {
      dish_id: payload.dish_id,
      quantity: payload.quantity ?? 1,
      budget: payload.budget ?? null,
      confirm_switch: payload.confirm_switch ?? false,
    },
    auth: true,
  });
}

export function updateCartItemApi(
  dishId: string,
  payload: CartItemUpdateRequest,
): Promise<CartResponse> {
  return apiRequest<CartResponse>(
    `/api/cart/items/${encodeURIComponent(dishId)}`,
    {
      method: "PATCH",
      body: { quantity: payload.quantity },
      auth: true,
    },
  );
}

export function removeCartItemApi(dishId: string): Promise<void> {
  return apiRequest<void>(`/api/cart/items/${encodeURIComponent(dishId)}`, {
    method: "DELETE",
    auth: true,
  });
}

export function clearCartApi(): Promise<void> {
  return apiRequest<void>("/api/cart", {
    method: "DELETE",
    auth: true,
  });
}
