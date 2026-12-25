import { apiRequest } from "./client";
import type { MenuQueryParams, MenuResponse } from "./types";

/**
 * Serialize only explicitly supported GET /api/restaurants/{id}/menu query parameters.
 * Backend strictly rejects unknown params and relaxes NO profile dietary/allergen guards.
 */
export function buildMenuQueryString(params: MenuQueryParams = {}): string {
  const sp = new URLSearchParams();

  if (params.veg_only === true) {
    sp.set("veg_only", "true");
  }
  if (params.jain_friendly === true) {
    sp.set("jain_friendly", "true");
  }
  if (
    typeof params.max_price === "number" &&
    Number.isInteger(params.max_price) &&
    params.max_price >= 1
  ) {
    sp.set("max_price", String(params.max_price));
  }
  if (
    typeof params.spice_min === "number" &&
    Number.isInteger(params.spice_min) &&
    params.spice_min >= 0 &&
    params.spice_min <= 5
  ) {
    sp.set("spice_min", String(params.spice_min));
  }
  if (
    typeof params.spice_max === "number" &&
    Number.isInteger(params.spice_max) &&
    params.spice_max >= 0 &&
    params.spice_max <= 5
  ) {
    sp.set("spice_max", String(params.spice_max));
  }
  if (params.exclude_allergens && params.exclude_allergens.length > 0) {
    const unique = Array.from(new Set(params.exclude_allergens)).sort();
    sp.set("exclude_allergens", unique.join(","));
  }

  const encoded = sp.toString();
  return encoded ? `?${encoded}` : "";
}

export function getRestaurantMenuApi(
  restaurantId: string,
  params: MenuQueryParams = {},
  signal?: AbortSignal,
): Promise<MenuResponse> {
  const qs = buildMenuQueryString(params);
  return apiRequest<MenuResponse>(
    `/api/restaurants/${encodeURIComponent(restaurantId)}/menu${qs}`,
    {
      method: "GET",
      auth: true,
      signal,
    },
  );
}
