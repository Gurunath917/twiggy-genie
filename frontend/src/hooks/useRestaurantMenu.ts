import { useCallback, useEffect, useRef, useState } from "react";
import { ApiError, isAbortError, toFriendlyError } from "../api/errors";
import { getRestaurantMenuApi } from "../api/menus";
import { getRestaurantApi } from "../api/restaurants";
import type {
  DishOut,
  MenuQueryParams,
  MenuRestaurantOut,
  RestaurantDetailOut,
} from "../api/types";

export interface UseRestaurantMenuState {
  detail: RestaurantDetailOut | null;
  menuRestaurant: MenuRestaurantOut | null;
  dishes: DishOut[];
  loadingDetail: boolean;
  loadingMenu: boolean;
  detailError: string | null;
  detailNotFound: boolean;
  menuError: string | null;
  retryAll: () => void;
  retryMenu: () => void;
}

/**
 * Load restaurant metadata (GET /api/restaurants/{id}) and filtered menu
 * (GET /api/restaurants/{id}/menu) independently with AbortController cancellation,
 * stale-response sequence guards, and session isolation.
 */
export function useRestaurantMenu(
  restaurantId: string | undefined,
  menuParams: MenuQueryParams,
  options: { enabled: boolean; userKey: string | null },
): UseRestaurantMenuState {
  const [detail, setDetail] = useState<RestaurantDetailOut | null>(null);
  const [menuRestaurant, setMenuRestaurant] = useState<MenuRestaurantOut | null>(null);
  const [dishes, setDishes] = useState<DishOut[]>([]);
  const [loadingDetail, setLoadingDetail] = useState(false);
  const [loadingMenu, setLoadingMenu] = useState(false);
  const [detailError, setDetailError] = useState<string | null>(null);
  const [detailNotFound, setDetailNotFound] = useState(false);
  const [menuError, setMenuError] = useState<string | null>(null);
  const [detailNonce, setDetailNonce] = useState(0);
  const [menuNonce, setMenuNonce] = useState(0);

  const detailSeqRef = useRef(0);
  const menuSeqRef = useRef(0);

  const { enabled, userKey } = options;
  const { veg_only, jain_friendly, max_price, spice_min, spice_max } = menuParams;
  const allergensKey = menuParams.exclude_allergens
    ? Array.from(new Set(menuParams.exclude_allergens)).sort().join(",")
    : "";

  // Restaurant detail effect (independent of menu filters so toggling filters never reloads header).
  useEffect(() => {
    if (!enabled || !userKey || !restaurantId) {
      detailSeqRef.current += 1;
      setDetail(null);
      setLoadingDetail(false);
      setDetailError(null);
      setDetailNotFound(false);
      return;
    }

    const seq = ++detailSeqRef.current;
    const controller = new AbortController();
    setDetail(null);
    setLoadingDetail(true);
    setDetailError(null);
    setDetailNotFound(false);

    getRestaurantApi(restaurantId, controller.signal)
      .then((res) => {
        if (seq !== detailSeqRef.current || controller.signal.aborted) return;
        setDetail(res);
        setLoadingDetail(false);
      })
      .catch((err) => {
        if (seq !== detailSeqRef.current || controller.signal.aborted || isAbortError(err)) {
          return;
        }
        setDetail(null);
        setDetailNotFound(err instanceof ApiError && err.status === 404);
        setDetailError(toFriendlyError(err));
        setLoadingDetail(false);
      });

    return () => {
      controller.abort();
    };
  }, [enabled, userKey, restaurantId, detailNonce]);

  // Menu effect (re-runs whenever restaurantId, userKey, or menu filters change).
  useEffect(() => {
    if (!enabled || !userKey || !restaurantId) {
      menuSeqRef.current += 1;
      setMenuRestaurant(null);
      setDishes([]);
      setLoadingMenu(false);
      setMenuError(null);
      return;
    }

    // Do not send invalid spice ranges to the backend.
    if (spice_min !== undefined && spice_max !== undefined && spice_min > spice_max) {
      menuSeqRef.current += 1;
      setLoadingMenu(false);
      return;
    }

    const seq = ++menuSeqRef.current;
    const controller = new AbortController();
    setLoadingMenu(true);
    setMenuError(null);

    const parsedAllergens = allergensKey
      ? (allergensKey.split(",") as NonNullable<MenuQueryParams["exclude_allergens"]>)
      : undefined;

    getRestaurantMenuApi(
      restaurantId,
      {
        veg_only,
        jain_friendly,
        max_price,
        spice_min,
        spice_max,
        exclude_allergens: parsedAllergens,
      },
      controller.signal,
    )
      .then((res) => {
        if (seq !== menuSeqRef.current || controller.signal.aborted) return;
        setMenuRestaurant(res.restaurant);
        setDishes(res.dishes);
        setLoadingMenu(false);
      })
      .catch((err) => {
        if (seq !== menuSeqRef.current || controller.signal.aborted || isAbortError(err)) {
          return;
        }
        setMenuRestaurant(null);
        setDishes([]);
        setMenuError(toFriendlyError(err));
        setLoadingMenu(false);
      });

    return () => {
      controller.abort();
    };
  }, [
    enabled,
    userKey,
    restaurantId,
    veg_only,
    jain_friendly,
    max_price,
    spice_min,
    spice_max,
    allergensKey,
    menuNonce,
  ]);

  const retryAll = useCallback(() => {
    setDetailNonce((n) => n + 1);
    setMenuNonce((n) => n + 1);
  }, []);

  const retryMenu = useCallback(() => {
    setMenuNonce((n) => n + 1);
  }, []);

  return {
    detail,
    menuRestaurant,
    dishes,
    loadingDetail,
    loadingMenu,
    detailError,
    detailNotFound,
    menuError,
    retryAll,
    retryMenu,
  };
}
