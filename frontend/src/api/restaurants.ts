import { apiRequest } from "./client";
import type {
  RestaurantDetailOut,
  RestaurantListResponse,
  RestaurantQueryParams,
} from "./types";

/**
 * Serialize only explicitly supported GET /api/restaurants query parameters.
 * Backend strictly rejects unknown or blank filter params with 422 VALIDATION.
 */
export function buildRestaurantQueryString(params: RestaurantQueryParams = {}): string {
  const sp = new URLSearchParams();

  if (params.city && params.city.trim()) {
    sp.set("city", params.city.trim());
  }
  if (params.cuisine && params.cuisine.trim()) {
    sp.set("cuisine", params.cuisine.trim());
  }
  if (params.name_query && params.name_query.trim()) {
    sp.set("name_query", params.name_query.trim().slice(0, 100));
  }
  if (typeof params.open_only === "boolean") {
    sp.set("open_only", params.open_only ? "true" : "false");
  }
  if (typeof params.veg_safe === "boolean") {
    sp.set("veg_safe", params.veg_safe ? "true" : "false");
  }
  if (
    typeof params.max_price_band === "number" &&
    Number.isInteger(params.max_price_band) &&
    params.max_price_band >= 1 &&
    params.max_price_band <= 4
  ) {
    sp.set("max_price_band", String(params.max_price_band));
  }

  const encoded = sp.toString();
  return encoded ? `?${encoded}` : "";
}

export function listRestaurantsApi(
  params: RestaurantQueryParams = {},
  signal?: AbortSignal,
): Promise<RestaurantListResponse> {
  const qs = buildRestaurantQueryString(params);
  return apiRequest<RestaurantListResponse>(`/api/restaurants${qs}`, {
    method: "GET",
    auth: true,
    signal,
  });
}

export function getRestaurantApi(
  restaurantId: string,
  signal?: AbortSignal,
): Promise<RestaurantDetailOut> {
  return apiRequest<RestaurantDetailOut>(
    `/api/restaurants/${encodeURIComponent(restaurantId)}`,
    {
      method: "GET",
      auth: true,
      signal,
    },
  );
}
