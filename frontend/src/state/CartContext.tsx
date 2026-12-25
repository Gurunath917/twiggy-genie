import {
  createContext,
  useCallback,
  useContext,
  useEffect,
  useMemo,
  useRef,
  useState,
  type ReactNode,
} from "react";
import {
  addCartItemApi,
  clearCartApi,
  getCartApi,
  removeCartItemApi,
  updateCartItemApi,
} from "../api/cart";
import { ApiError, isAbortError, toFriendlyError } from "../api/errors";
import type {
  CartResponse,
  OrderOut,
  OrderPreviewResponse,
} from "../api/types";
import { useAuth } from "./AuthContext";

export interface SwitchConflictInfo {
  dishId: string;
  dishName: string;
  quantity: number;
  currentRestaurantId: string;
  currentRestaurantName: string;
  requestedRestaurantId: string;
  requestedRestaurantName: string;
  capturedCartVersion: number;
}

export interface PendingConfirmationState {
  preview: OrderPreviewResponse;
  profileKey: string;
  cartVersion: number;
  invalidatedReason: string | null;
}

export type CartMutationResult =
  | { ok: true; cart: CartResponse }
  | { ok: false; kind: "mismatch"; conflict: SwitchConflictInfo }
  | { ok: false; kind: "uncertain"; message: string }
  | { ok: false; kind: "stale" }
  | { ok: false; kind: "error"; code: string; message: string };

export interface VerifiedPlacement {
  orderId: string;
  userId: string;
}

export interface ApplyCartMeta {
  expectedEpoch?: number;
  expectedUserId?: string;
  /** When true (used for SSE cart_updated events), reject strictly older or conflicting equal-version snapshots. */
  rejectOlderVersion?: boolean;
}

export interface RefreshCartMeta {
  expectedEpoch?: number;
  expectedUserId?: string;
}

function areCartContentsEqual(a: CartResponse, b: CartResponse): boolean {
  if (
    a.subtotal !== b.subtotal ||
    (a.restaurant?.id ?? null) !== (b.restaurant?.id ?? null) ||
    (a.restaurant?.is_open ?? null) !== (b.restaurant?.is_open ?? null) ||
    a.items.length !== b.items.length
  ) {
    return false;
  }
  const sortItems = (list: CartResponse["items"]) =>
    [...list].sort((x, y) => x.dish_id.localeCompare(y.dish_id));
  const sa = sortItems(a.items);
  const sb = sortItems(b.items);
  for (let i = 0; i < sa.length; i += 1) {
    if (
      sa[i].dish_id !== sb[i].dish_id ||
      sa[i].quantity !== sb[i].quantity ||
      sa[i].unit_price !== sb[i].unit_price ||
      sa[i].violations.length !== sb[i].violations.length
    ) {
      return false;
    }
  }
  return true;
}

export type ApplyCartResult = "applied" | "stale" | "conflict";

interface CartContextValue {
  cart: CartResponse | null;
  itemCount: number;
  loading: boolean;
  mutating: boolean;
  genieTurnActive: boolean;
  reconciliationPending: boolean;
  pendingDishId: string | null;
  error: string | null;
  pendingConfirmation: PendingConfirmationState | null;
  lastOrderUpdate: OrderOut | null;
  verifiedPlacement: VerifiedPlacement | null;
  getSessionEpoch: () => number;
  getActiveUserId: () => string | null;
  getProfileKey: () => string;
  isCartMutating: () => boolean;
  getDishQuantity: (dishId: string) => number;
  refreshCart: (meta?: RefreshCartMeta) => Promise<CartResponse | null>;
  addDish: (params: {
    dishId: string;
    dishName: string;
    quantity?: number;
    restaurantId: string;
    restaurantName: string;
    confirmSwitch?: boolean;
  }) => Promise<CartMutationResult>;
  updateQuantity: (dishId: string, quantity: number) => Promise<CartMutationResult>;
  removeItem: (dishId: string) => Promise<CartMutationResult>;
  clearBasket: () => Promise<CartMutationResult>;
  // M7.4 SSE-ready authoritative integration hooks
  setGenieTurnActive: (active: boolean, expectedEpoch?: number) => void;
  setReconciliationPending: (pending: boolean, expectedEpoch?: number) => void;
  applyAuthoritativeCart: (nextCart: CartResponse, meta?: ApplyCartMeta) => ApplyCartResult;
  setPendingConfirmation: (
    preview: OrderPreviewResponse | null,
    meta?: { expectedEpoch?: number; expectedProfileKey?: string },
  ) => void;
  invalidatePendingConfirmation: (reason: string) => void;
  recordVerifiedPlacement: (order: OrderOut, expectedEpoch?: number) => void;
  notifyOrderUpdated: (order: OrderOut, expectedEpoch?: number) => void;
}

const EMPTY_CART: CartResponse = {
  restaurant: null,
  items: [],
  subtotal: 0,
  warnings: [],
  version: 0,
};

function isUncertainError(err: unknown): boolean {
  if (err instanceof ApiError) {
    return err.status === 0 || err.code === "NETWORK_ERROR" || err.status >= 500;
  }
  return false;
}

const CartContext = createContext<CartContextValue | null>(null);

export function CartProvider({ children }: { children: ReactNode }) {
  const { status, user } = useAuth();
  const isAuth = status === "authenticated" && user !== null;
  const userId = isAuth ? user.id : null;
  const profileKey = useMemo(() => {
    if (!isAuth) return "";
    const p = user.profile;
    return `${user.id}|${p.diet}|${p.city}|${p.allergens.join(",")}|${p.budget ?? ""}|${p.lat ?? ""}|${p.lng ?? ""}`;
  }, [isAuth, user]);

  const [cart, setCart] = useState<CartResponse | null>(null);
  const [loading, setLoading] = useState(false);
  const [mutating, setMutating] = useState(false);
  const [genieTurnActive, setGenieTurnActiveState] = useState(false);
  const [reconciliationPending, setReconciliationPendingState] = useState(false);
  const [pendingDishId, setPendingDishId] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [pendingConfirmation, setPendingConfirmationState] =
    useState<PendingConfirmationState | null>(null);
  const [lastOrderUpdate, setLastOrderUpdate] = useState<OrderOut | null>(null);
  const [verifiedPlacement, setVerifiedPlacement] = useState<VerifiedPlacement | null>(null);

  // Monotonic session epoch: bumps on logout, user switch, or session unmount.
  const sessionEpochRef = useRef(0);
  const readSeqRef = useRef(0);
  const queueRef = useRef<Promise<unknown>>(Promise.resolve());
  const inFlightRef = useRef(false);
  const genieTurnActiveRef = useRef(false);
  const reconciliationPendingRef = useRef(false);
  const cartRef = useRef<CartResponse | null>(null);
  const profileKeyRef = useRef(profileKey);
  const userIdRef = useRef(userId);
  const abortRef = useRef<AbortController | null>(null);

  cartRef.current = cart;
  profileKeyRef.current = profileKey;
  userIdRef.current = userId;

  const applyAuthoritativeCart = useCallback(
    (nextCart: CartResponse, meta?: ApplyCartMeta): ApplyCartResult => {
      if (meta?.expectedEpoch !== undefined && meta.expectedEpoch !== sessionEpochRef.current) {
        return "stale";
      }
      if (meta?.expectedUserId !== undefined && meta.expectedUserId !== userIdRef.current) {
        return "stale";
      }
      if (
        !nextCart ||
        !Array.isArray(nextCart.items) ||
        typeof nextCart.version !== "number" ||
        !Number.isInteger(nextCart.version) ||
        nextCart.version < 0
      ) {
        return "conflict";
      }
      // Reject strictly older snapshots as stale; reject conflicting equal-version snapshots as integrity conflicts.
      const current = cartRef.current;
      if (meta?.rejectOlderVersion && current !== null) {
        if (nextCart.version < current.version) {
          return "stale";
        }
        if (nextCart.version === current.version && !areCartContentsEqual(current, nextCart)) {
          return "conflict";
        }
      }
      // Supersede any older in-flight GET /api/cart so stale reads cannot revert this state.
      readSeqRef.current += 1;
      const contentChanged = current !== null && !areCartContentsEqual(current, nextCart);
      cartRef.current = nextCart;
      setCart(nextCart);
      setError(null);
      setPendingConfirmationState((prev) => {
        if (!prev) return null;
        if (prev.cartVersion !== nextCart.version || contentChanged) {
          return {
            ...prev,
            invalidatedReason:
              "Your basket changed after this order review was created. Please review your basket again.",
          };
        }
        return prev;
      });
      return "applied";
    },
    [],
  );

  const setGenieTurnActive = useCallback((active: boolean, expectedEpoch?: number) => {
    if (expectedEpoch !== undefined && expectedEpoch !== sessionEpochRef.current) {
      return;
    }
    genieTurnActiveRef.current = active;
    setGenieTurnActiveState(active);
  }, []);

  const setReconciliationPending = useCallback((pending: boolean, expectedEpoch?: number) => {
    if (expectedEpoch !== undefined && expectedEpoch !== sessionEpochRef.current) {
      return;
    }
    reconciliationPendingRef.current = pending;
    setReconciliationPendingState(pending);
  }, []);

  const refreshCart = useCallback(async (meta?: RefreshCartMeta): Promise<CartResponse | null> => {
    const activeUid = userIdRef.current;
    if (!activeUid) return null;
    if (meta?.expectedEpoch !== undefined && meta.expectedEpoch !== sessionEpochRef.current) {
      return null;
    }
    if (meta?.expectedUserId !== undefined && meta.expectedUserId !== activeUid) {
      return null;
    }
    const epoch = sessionEpochRef.current;
    const seq = ++readSeqRef.current;

    abortRef.current?.abort();
    const controller = new AbortController();
    abortRef.current = controller;
    setLoading(true);
    setError(null);

    try {
      const next = await getCartApi(controller.signal);
      if (
        epoch !== sessionEpochRef.current ||
        activeUid !== userIdRef.current ||
        seq !== readSeqRef.current ||
        controller.signal.aborted
      ) {
        return null;
      }
      if (!next || !Array.isArray(next.items)) {
        setLoading(false);
        return null;
      }
      applyAuthoritativeCart(next, { expectedEpoch: epoch, expectedUserId: activeUid });
      // An authoritative basket read resolved any pending reconciliation lock.
      reconciliationPendingRef.current = false;
      setReconciliationPendingState(false);
      setLoading(false);
      return next;
    } catch (err) {
      if (
        epoch !== sessionEpochRef.current ||
        activeUid !== userIdRef.current ||
        seq !== readSeqRef.current ||
        isAbortError(err)
      ) {
        return null;
      }
      setError(toFriendlyError(err));
      setLoading(false);
      return null;
    }
  }, [applyAuthoritativeCart]);

  // Reset cart state immediately on logout or user switch; fetch when authenticated.
  useEffect(() => {
    sessionEpochRef.current += 1;
    readSeqRef.current += 1;
    abortRef.current?.abort();
    inFlightRef.current = false;
    genieTurnActiveRef.current = false;
    reconciliationPendingRef.current = false;
    setMutating(false);
    setGenieTurnActiveState(false);
    setReconciliationPendingState(false);
    setPendingDishId(null);

    if (!userId) {
      cartRef.current = null;
      setCart(null);
      setLoading(false);
      setError(null);
      setPendingConfirmationState(null);
      setLastOrderUpdate(null);
      setVerifiedPlacement(null);
      return;
    }

    // Clear previous user's data before loading the new user's cart.
    cartRef.current = null;
    setCart(null);
    setPendingConfirmationState(null);
    setLastOrderUpdate(null);
    setVerifiedPlacement(null);
    void refreshCart();

    return () => {
      abortRef.current?.abort();
    };
  }, [userId, refreshCart]);

  // Invalidate active checkout preview whenever relevant profile attributes change.
  useEffect(() => {
    setPendingConfirmationState((prev) => {
      if (!prev) return null;
      if (prev.profileKey !== profileKey) {
        return {
          ...prev,
          invalidatedReason:
            "Your dining preferences changed after this order review was created. Please review your basket again.",
        };
      }
      return prev;
    });
  }, [profileKey]);

  const runSerialized = useCallback(
    async <T,>(
      dishId: string | null,
      fn: (epoch: number) => Promise<CartMutationResult>,
    ): Promise<CartMutationResult> => {
      if (!userIdRef.current) {
        return { ok: false, kind: "stale" };
      }
      if (genieTurnActiveRef.current || reconciliationPendingRef.current) {
        return {
          ok: false,
          kind: "error",
          code: "CONFLICT",
          message: reconciliationPendingRef.current
            ? "Refresh your basket to confirm its current state before making changes."
            : "Genie is currently working on your request. Please wait or press Stop before changing your basket.",
        };
      }
      if (inFlightRef.current) {
        return { ok: false, kind: "stale" };
      }

      // Lock synchronously before queueing so rapid clicks in the same tick cannot enqueue duplicates.
      inFlightRef.current = true;
      const epoch = sessionEpochRef.current;
      let resolveResult!: (value: CartMutationResult) => void;
      const resultPromise = new Promise<CartMutationResult>((res) => {
        resolveResult = res;
      });

      const task = async () => {
        if (epoch !== sessionEpochRef.current || !userIdRef.current) {
          resolveResult({ ok: false, kind: "stale" });
          return;
        }
        setMutating(true);
        setPendingDishId(dishId);
        try {
          const outcome = await fn(epoch);
          resolveResult(outcome);
        } finally {
          if (epoch === sessionEpochRef.current) {
            inFlightRef.current = false;
            setMutating(false);
            setPendingDishId(null);
          }
        }
      };

      queueRef.current = queueRef.current.then(task, task);
      void (null as unknown as T);
      return resultPromise;
    },
    [],
  );

  const reconcileAfterUncertain = useCallback(
    async (epoch: number, activeUid: string): Promise<void> => {
      try {
        const refreshed = await getCartApi();
        if (epoch === sessionEpochRef.current && activeUid === userIdRef.current) {
          applyAuthoritativeCart(refreshed, { expectedEpoch: epoch, expectedUserId: activeUid });
        }
      } catch {
        // Leave error notice visible; caller decides whether to retry manually.
      }
    },
    [applyAuthoritativeCart],
  );

  const addDish = useCallback(
    (params: {
      dishId: string;
      dishName: string;
      quantity?: number;
      restaurantId: string;
      restaurantName: string;
      confirmSwitch?: boolean;
    }): Promise<CartMutationResult> => {
      const qty = params.quantity ?? 1;
      return runSerialized(params.dishId, async (epoch) => {
        try {
          const updated = await addCartItemApi({
            dish_id: params.dishId,
            quantity: qty,
            confirm_switch: params.confirmSwitch ?? false,
          });
          if (epoch !== sessionEpochRef.current) return { ok: false, kind: "stale" };
          applyAuthoritativeCart(updated);
          return { ok: true, cart: updated };
        } catch (err) {
          if (epoch !== sessionEpochRef.current) return { ok: false, kind: "stale" };
          if (err instanceof ApiError && err.code === "CART_RESTAURANT_MISMATCH") {
            const currentId =
              typeof err.details.current_restaurant_id === "string"
                ? err.details.current_restaurant_id
                : cartRef.current?.restaurant?.id ?? "current";
            const requestedId =
              typeof err.details.requested_restaurant_id === "string"
                ? err.details.requested_restaurant_id
                : params.restaurantId;
            return {
              ok: false,
              kind: "mismatch",
              conflict: {
                dishId: params.dishId,
                dishName: params.dishName,
                quantity: qty,
                currentRestaurantId: currentId,
                currentRestaurantName:
                  cartRef.current?.restaurant?.name ?? `Kitchen ${currentId}`,
                requestedRestaurantId: requestedId,
                requestedRestaurantName: params.restaurantName,
                capturedCartVersion: cartRef.current?.version ?? 0,
              },
            };
          }
          if (isUncertainError(err)) {
            await reconcileAfterUncertain(epoch, userIdRef.current ?? "");
            return {
              ok: false,
              kind: "uncertain",
              message:
                "We couldn't confirm whether that item was added. Your basket has been refreshed with the latest saved state.",
            };
          }
          const code = err instanceof ApiError ? err.code : "INTERNAL_ERROR";
          return {
            ok: false,
            kind: "error",
            code,
            message: toFriendlyError(err),
          };
        }
      });
    },
    [applyAuthoritativeCart, reconcileAfterUncertain, runSerialized],
  );

  const updateQuantity = useCallback(
    (dishId: string, quantity: number): Promise<CartMutationResult> =>
      runSerialized(dishId, async (epoch) => {
        try {
          const updated = await updateCartItemApi(dishId, { quantity });
          if (epoch !== sessionEpochRef.current) return { ok: false, kind: "stale" };
          applyAuthoritativeCart(updated);
          return { ok: true, cart: updated };
        } catch (err) {
          if (epoch !== sessionEpochRef.current) return { ok: false, kind: "stale" };
          if (isUncertainError(err)) {
            await reconcileAfterUncertain(epoch, userIdRef.current ?? "");
            return {
              ok: false,
              kind: "uncertain",
              message:
                "We couldn't confirm the quantity update. Your basket has been refreshed with the latest saved state.",
            };
          }
          const code = err instanceof ApiError ? err.code : "INTERNAL_ERROR";
          return { ok: false, kind: "error", code, message: toFriendlyError(err) };
        }
      }),
    [applyAuthoritativeCart, reconcileAfterUncertain, runSerialized],
  );

  const removeItem = useCallback(
    (dishId: string): Promise<CartMutationResult> =>
      runSerialized(dishId, async (epoch) => {
        try {
          await removeCartItemApi(dishId);
          if (epoch !== sessionEpochRef.current) return { ok: false, kind: "stale" };
          const refreshed = await getCartApi();
          if (epoch !== sessionEpochRef.current) return { ok: false, kind: "stale" };
          applyAuthoritativeCart(refreshed);
          return { ok: true, cart: refreshed };
        } catch (err) {
          if (epoch !== sessionEpochRef.current) return { ok: false, kind: "stale" };
          if (isUncertainError(err)) {
            await reconcileAfterUncertain(epoch, userIdRef.current ?? "");
            return {
              ok: false,
              kind: "uncertain",
              message:
                "We couldn't confirm the item removal. Your basket has been refreshed with the latest saved state.",
            };
          }
          const code = err instanceof ApiError ? err.code : "INTERNAL_ERROR";
          return { ok: false, kind: "error", code, message: toFriendlyError(err) };
        }
      }),
    [applyAuthoritativeCart, reconcileAfterUncertain, runSerialized],
  );

  const clearBasket = useCallback(
    (): Promise<CartMutationResult> =>
      runSerialized("__clear__", async (epoch) => {
        try {
          await clearCartApi();
          if (epoch !== sessionEpochRef.current) return { ok: false, kind: "stale" };
          try {
            const refreshed = await getCartApi();
            if (epoch !== sessionEpochRef.current) return { ok: false, kind: "stale" };
            applyAuthoritativeCart(refreshed);
            return { ok: true, cart: refreshed };
          } catch {
            // 204 already succeeded; fall back to empty view until next read.
            const fallback = { ...EMPTY_CART, version: (cartRef.current?.version ?? 0) + 1 };
            applyAuthoritativeCart(fallback);
            return { ok: true, cart: fallback };
          }
        } catch (err) {
          if (epoch !== sessionEpochRef.current) return { ok: false, kind: "stale" };
          if (isUncertainError(err)) {
            await reconcileAfterUncertain(epoch, userIdRef.current ?? "");
            return {
              ok: false,
              kind: "uncertain",
              message:
                "We couldn't confirm clearing the basket. Your basket has been refreshed with the latest saved state.",
            };
          }
          const code = err instanceof ApiError ? err.code : "INTERNAL_ERROR";
          return { ok: false, kind: "error", code, message: toFriendlyError(err) };
        }
      }),
    [applyAuthoritativeCart, reconcileAfterUncertain, runSerialized],
  );

  const setPendingConfirmation = useCallback(
    (
      preview: OrderPreviewResponse | null,
      meta?: { expectedEpoch?: number; expectedProfileKey?: string },
    ) => {
      if (!preview) {
        if (meta?.expectedEpoch !== undefined && meta.expectedEpoch !== sessionEpochRef.current) {
          return;
        }
        setPendingConfirmationState(null);
        return;
      }
      if (meta?.expectedEpoch !== undefined && meta.expectedEpoch !== sessionEpochRef.current) {
        return;
      }
      if (meta?.expectedProfileKey !== undefined && meta.expectedProfileKey !== profileKeyRef.current) {
        return;
      }
      if (!userIdRef.current) return;
      setPendingConfirmationState({
        preview,
        profileKey: profileKeyRef.current,
        cartVersion: preview.cart_version,
        invalidatedReason: null,
      });
    },
    [],
  );

  const recordVerifiedPlacement = useCallback(
    (order: OrderOut, expectedEpoch?: number) => {
      if (expectedEpoch !== undefined && expectedEpoch !== sessionEpochRef.current) {
        return;
      }
      const uid = userIdRef.current;
      if (!uid) return;
      setVerifiedPlacement({ orderId: order.id, userId: uid });
      setLastOrderUpdate(order);
    },
    [],
  );

  const getSessionEpoch = useCallback(() => sessionEpochRef.current, []);
  const getActiveUserId = useCallback(() => userIdRef.current, []);
  const getProfileKey = useCallback(() => profileKeyRef.current, []);
  const isCartMutating = useCallback(() => inFlightRef.current, []);

  const invalidatePendingConfirmation = useCallback((reason: string) => {
    setPendingConfirmationState((prev) =>
      prev ? { ...prev, invalidatedReason: reason } : null,
    );
  }, []);

  const notifyOrderUpdated = useCallback((order: OrderOut, expectedEpoch?: number) => {
    if (expectedEpoch !== undefined && expectedEpoch !== sessionEpochRef.current) {
      return;
    }
    setLastOrderUpdate(order);
  }, []);

  const itemCount = useMemo(
    () => (cart && Array.isArray(cart.items) ? cart.items.reduce((sum, item) => sum + item.quantity, 0) : 0),
    [cart],
  );

  const getDishQuantity = useCallback(
    (dishId: string): number => {
      if (!cart) return 0;
      const found = cart.items.find((item) => item.dish_id === dishId);
      return found ? found.quantity : 0;
    },
    [cart],
  );

  const value = useMemo<CartContextValue>(
    () => ({
      cart,
      itemCount,
      loading,
      mutating,
      genieTurnActive: genieTurnActive || reconciliationPending,
      reconciliationPending,
      pendingDishId,
      error,
      pendingConfirmation,
      lastOrderUpdate,
      verifiedPlacement,
      getSessionEpoch,
      getActiveUserId,
      getProfileKey,
      isCartMutating,
      getDishQuantity,
      refreshCart,
      addDish,
      updateQuantity,
      removeItem,
      clearBasket,
      setGenieTurnActive,
      setReconciliationPending,
      applyAuthoritativeCart,
      setPendingConfirmation,
      invalidatePendingConfirmation,
      recordVerifiedPlacement,
      notifyOrderUpdated,
    }),
    [
      cart,
      itemCount,
      loading,
      mutating,
      genieTurnActive,
      reconciliationPending,
      pendingDishId,
      error,
      pendingConfirmation,
      lastOrderUpdate,
      verifiedPlacement,
      getSessionEpoch,
      getActiveUserId,
      getProfileKey,
      isCartMutating,
      getDishQuantity,
      refreshCart,
      addDish,
      updateQuantity,
      removeItem,
      clearBasket,
      setGenieTurnActive,
      setReconciliationPending,
      applyAuthoritativeCart,
      setPendingConfirmation,
      invalidatePendingConfirmation,
      recordVerifiedPlacement,
      notifyOrderUpdated,
    ],
  );

  return <CartContext.Provider value={value}>{children}</CartContext.Provider>;
}

export function useCart(): CartContextValue {
  const ctx = useContext(CartContext);
  if (!ctx) {
    throw new Error("useCart must be used inside CartProvider.");
  }
  return ctx;
}
