import { apiRequest } from "./client";
import type {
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
} from "./types";

/**
 * Typed orders API client strictly matching backend/app/api/routes/orders.py.
 * Never retries non-idempotent mutations automatically.
 */

export function previewOrderApi(
  payload?: OrderPreviewRequest,
): Promise<OrderPreviewResponse> {
  return apiRequest<OrderPreviewResponse>("/api/orders/preview", {
    method: "POST",
    body: payload ?? {},
    auth: true,
  });
}

export function consentOrderApi(
  confirmationId: string,
  payload: OrderConsentRequest,
): Promise<OrderConsentResponse> {
  return apiRequest<OrderConsentResponse>(
    `/api/orders/confirmations/${encodeURIComponent(confirmationId)}/consent`,
    {
      method: "POST",
      body: {
        step: payload.step,
        order_fingerprint: payload.order_fingerprint,
        total_amount: payload.total_amount,
      },
      auth: true,
    },
  );
}

export function placeOrderApi(payload: OrderPlaceRequest): Promise<OrderPlaceResponse> {
  return apiRequest<OrderPlaceResponse>("/api/orders", {
    method: "POST",
    body: { confirmation_id: payload.confirmation_id },
    auth: true,
  });
}

export function listOrdersApi(signal?: AbortSignal): Promise<OrderListResponse> {
  return apiRequest<OrderListResponse>("/api/orders", {
    method: "GET",
    auth: true,
    signal,
  });
}

export function getOrderDetailApi(
  orderId: string,
  signal?: AbortSignal,
): Promise<OrderDetailResponse> {
  return apiRequest<OrderDetailResponse>(
    `/api/orders/${encodeURIComponent(orderId)}`,
    {
      method: "GET",
      auth: true,
      signal,
    },
  );
}

export function cancelOrderApi(
  orderId: string,
  payload?: OrderCancelRequest,
): Promise<OrderCancelResponse> {
  return apiRequest<OrderCancelResponse>(
    `/api/orders/${encodeURIComponent(orderId)}/cancel`,
    {
      method: "POST",
      body: payload ?? {},
      auth: true,
    },
  );
}
