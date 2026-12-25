import { useCallback, useEffect, useRef, useState } from "react";
import { isAbortError, toFriendlyError } from "../api/errors";
import { listRestaurantsApi } from "../api/restaurants";
import type { RestaurantOut, RestaurantQueryParams } from "../api/types";

export interface UseRestaurantsState {
  restaurants: RestaurantOut[];
  loading: boolean;
  error: string | null;
  lastUpdated: number | null;
  retry: () => void;
}

/**
 * Fetch restaurants with AbortController cancellation, monotonic request sequence
 * protection against out-of-order responses, and session/user isolation.
 */
export function useRestaurants(
  params: RestaurantQueryParams,
  options: { enabled: boolean; userKey: string | null },
): UseRestaurantsState {
  const [restaurants, setRestaurants] = useState<RestaurantOut[]>([]);
  const [loading, setLoading] = useState<boolean>(false);
  const [error, setError] = useState<string | null>(null);
  const [lastUpdated, setLastUpdated] = useState<number | null>(null);
  const [reloadNonce, setReloadNonce] = useState(0);

  const requestSeqRef = useRef(0);
  const { city, cuisine, name_query, open_only, veg_safe, max_price_band } = params;
  const { enabled, userKey } = options;

  useEffect(() => {
    // Clear cached data immediately when signed out or switched user.
    if (!enabled || !userKey) {
      requestSeqRef.current += 1;
      setRestaurants([]);
      setError(null);
      setLoading(false);
      setLastUpdated(null);
      return;
    }

    const seq = ++requestSeqRef.current;
    const controller = new AbortController();
    setLoading(true);
    setError(null);

    listRestaurantsApi(
      { city, cuisine, name_query, open_only, veg_safe, max_price_band },
      controller.signal,
    )
      .then((res) => {
        if (seq !== requestSeqRef.current || controller.signal.aborted) return;
        setRestaurants(res.restaurants);
        setLastUpdated(Date.now());
        setLoading(false);
      })
      .catch((err) => {
        if (seq !== requestSeqRef.current || controller.signal.aborted || isAbortError(err)) {
          return;
        }
        setRestaurants([]);
        setError(toFriendlyError(err));
        setLoading(false);
      });

    return () => {
      controller.abort();
    };
  }, [
    enabled,
    userKey,
    city,
    cuisine,
    name_query,
    open_only,
    veg_safe,
    max_price_band,
    reloadNonce,
  ]);

  const retry = useCallback(() => {
    setReloadNonce((n) => n + 1);
  }, []);

  return { restaurants, loading, error, lastUpdated, retry };
}
