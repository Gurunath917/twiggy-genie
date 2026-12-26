import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, describe, expect, it, vi } from "vitest";
import { AppRoutes } from "../App";
import type {
  CartResponse,
  DishOut,
  OrderDetailResponse,
  OrderOut,
  OrderPreviewResponse,
  RestaurantDetailOut,
  UserOut,
} from "../api/types";
import { AuthProvider, useAuth } from "../state/AuthContext";
import { useCart } from "../state/CartContext";
import { ToastProvider } from "../state/ToastContext";
import { setStoredSession } from "../state/tokenStorage";

function createDeferred<T>() {
  let resolve!: (value: T) => void;
  let reject!: (reason?: unknown) => void;
  const promise = new Promise<T>((res, rej) => {
    resolve = res;
    reject = rej;
  });
  return { promise, resolve, reject };
}

const USER_A: UserOut = {
  id: "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa",
  username: "hard_user_a",
  profile: { diet: "veg", allergens: [], city: "Bengaluru", budget: 2500, lat: null, lng: null },
};

const ORDER_ID = "3d1b6c9d-321d-43ed-a1ce-01a4ad904bad";
const CONF_ID = "c9f01234-5678-4abc-9def-0123456789ab";
const FP = "b".repeat(64);

const ORDER_PLACED: OrderOut = {
  id: ORDER_ID,
  status: "PLACED",
  restaurant_id: "R001",
  total_amount: 500,
  eta_minutes: 30,
  eta_source: "city_centroid",
  eta_is_estimated: true,
  placed_at: "2026-12-25T12:00:00Z",
};

const ORDER_DETAIL: OrderDetailResponse = {
  order: ORDER_PLACED,
  events: [{ from_status: null, to_status: "PLACED", occurred_at: "2026-12-25T12:00:00Z" }],
};

function makeCart(version = 1, subtotal = 500): CartResponse {
  return {
    restaurant: { id: "R001", name: "Chaat Hub 1", is_open: true },
    items: [
      {
        dish_id: "D0001",
        name: "Masala Dosa",
        quantity: 1,
        unit_price: subtotal,
        veg_type: "veg",
        allergens: [],
        violations: [],
      },
    ],
    subtotal,
    warnings: [],
    version,
  };
}

function makePreview(total = 500, cartVersion = 1): OrderPreviewResponse {
  return {
    confirmation_id: CONF_ID,
    order_fingerprint: FP,
    consent_url: `/orders/confirm/${CONF_ID}`,
    expires_at: new Date(Date.now() + 300_000).toISOString(),
    expires_in_seconds: 300,
    restaurant: { id: "R001", name: "Chaat Hub 1" },
    items: [{ dish_id: "D0001", name: "Masala Dosa", quantity: 1, unit_price: total }],
    total_amount: total,
    eta_minutes: 30,
    eta_source: "city_centroid",
    eta_is_estimated: true,
    requires_second_confirmation: total > 2000,
    cart_version: cartVersion,
    warnings: [],
  };
}

const R001_DETAIL: RestaurantDetailOut = {
  id: "R001",
  name: "Chaat Hub 1",
  city: "Bengaluru",
  cuisine: "South Indian",
  rating: 4.7,
  price_band: 2,
  is_open: true,
  open_hours: "10:00-23:00",
  eta_minutes: 25,
  eta_source: "city_centroid",
  eta_is_estimated: true,
  description: "Crisp dosas.",
  menu_url: "/api/restaurants/R001/menu",
};

const D1: DishOut = {
  id: "D0001",
  name: "Masala Dosa",
  veg_type: "veg",
  jain_friendly: false,
  spice_level: 3,
  allergens: [],
  price: 250,
  prep_minutes: 10,
  rating: 4.4,
};

function renderWithApp(initialPath: string) {
  return render(
    <ToastProvider>
      <AuthProvider>
        <MemoryRouter initialEntries={[initialPath]}>
          <AppRoutes />
        </MemoryRouter>
      </AuthProvider>
    </ToastProvider>,
  );
}

function Harness() {
  const cart = useCart();
  const auth = useAuth();
  return (
    <div>
      <span data-testid="cart-ver">{cart.cart?.version ?? "none"}</span>
      <span data-testid="conf-inv">{cart.pendingConfirmation?.invalidatedReason ?? "valid"}</span>
      <button type="button" onClick={() => void cart.refreshCart()}>
        Start Read
      </button>
      <button type="button" onClick={() => cart.applyAuthoritativeCart(makeCart(2))}>
        Apply V2
      </button>
      <button type="button" onClick={() => cart.setPendingConfirmation(makePreview(500, 1))}>
        Save Preview
      </button>
      <button type="button" onClick={() => void auth.updateProfile({ budget: 900 })}>
        Change Budget
      </button>
      <button type="button" onClick={() => auth.logout()}>
        Logout
      </button>
    </div>
  );
}

describe("M7.3A targeted commerce hardening", () => {
  afterEach(() => {
    vi.restoreAllMocks();
    vi.useRealTimers();
  });

  it("never shows 'Order placed!' solely from ?placed=1 URL query param", async () => {
    setStoredSession("tok-spoof", 3600);
    vi.spyOn(globalThis, "fetch").mockImplementation(async (input) => {
      const url = String(input);
      if (url.endsWith("/api/me")) {
        return new Response(JSON.stringify(USER_A), { status: 200, headers: { "Content-Type": "application/json" } });
      }
      if (url.endsWith("/api/cart")) {
        return new Response(JSON.stringify({ restaurant: null, items: [], subtotal: 0, warnings: [], version: 0 }), {
          status: 200,
          headers: { "Content-Type": "application/json" },
        });
      }
      if (url.endsWith(`/api/orders/${ORDER_ID}`)) {
        return new Response(JSON.stringify(ORDER_DETAIL), { status: 200, headers: { "Content-Type": "application/json" } });
      }
      return new Response(null, { status: 404 });
    });

    renderWithApp(`/orders/${ORDER_ID}?placed=1`);
    expect(await screen.findByRole("region", { name: "Order status timeline" })).toBeInTheDocument();
    expect(screen.queryByText(/Order placed!/i)).not.toBeInTheDocument();
    expect(screen.getByRole("region", { name: "Order status timeline" })).toHaveTextContent("Order placed");
  });

  it("blocks ambiguous Step 1 and Step 2 consent without retrying or unlocking placement", async () => {
    setStoredSession("tok-ambig-consent", 3600);
    let consentCalls = 0;

    vi.spyOn(globalThis, "fetch").mockImplementation(async (input, init) => {
      const url = String(input);
      const method = init?.method ?? "GET";
      if (url.endsWith("/api/me")) {
        return new Response(JSON.stringify(USER_A), { status: 200, headers: { "Content-Type": "application/json" } });
      }
      if (url.endsWith("/api/cart")) {
        return new Response(JSON.stringify(makeCart(1, 2001)), { status: 200, headers: { "Content-Type": "application/json" } });
      }
      if (url.endsWith("/api/orders/preview")) {
        return new Response(JSON.stringify(makePreview(2001, 1)), { status: 200, headers: { "Content-Type": "application/json" } });
      }
      if (url.includes("/consent") && method === "POST") {
        consentCalls += 1;
        const body = JSON.parse(String(init?.body));
        if (body.step === 1) {
          return new Response(
            JSON.stringify({ confirmation_id: CONF_ID, step: 1, consented: true, requires_second_confirmation: true, ready_to_place: false }),
            { status: 200, headers: { "Content-Type": "application/json" } },
          );
        }
        return new Response(
          JSON.stringify({ error: { code: "INTERNAL_ERROR", message: "Server hiccup", details: {} } }),
          { status: 500, headers: { "Content-Type": "application/json" } },
        );
      }
      return new Response(null, { status: 404 });
    });

    renderWithApp("/basket");
    fireEvent.click((await screen.findAllByRole("button", { name: "Review order" }))[0]);
    fireEvent.click(await screen.findByRole("button", { name: /Approve order \(₹2,001\)/i }));
    fireEvent.click(await screen.findByRole("button", { name: /Confirm ₹2,001 & continue/i }));

    expect(await screen.findByText(/Approval status could not be confirmed/i)).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "Return to basket" })).toHaveAttribute("href", "/basket");
    expect(screen.getByRole("button", { name: /Confirm ₹2,001 & continue/i })).toBeDisabled();
    expect(screen.queryByRole("button", { name: /Place order/i })).not.toBeInTheDocument();
    expect(consentCalls).toBe(2);
  });

  it("blocks ambiguous Step 1 consent on network error without unlocking Step 2 or placement", async () => {
    setStoredSession("tok-ambig-s1", 3600);
    let consentCalls = 0;

    vi.spyOn(globalThis, "fetch").mockImplementation(async (input, init) => {
      const url = String(input);
      const method = init?.method ?? "GET";
      if (url.endsWith("/api/me")) {
        return new Response(JSON.stringify(USER_A), { status: 200, headers: { "Content-Type": "application/json" } });
      }
      if (url.endsWith("/api/cart")) {
        return new Response(JSON.stringify(makeCart(1, 500)), { status: 200, headers: { "Content-Type": "application/json" } });
      }
      if (url.endsWith("/api/orders/preview")) {
        return new Response(JSON.stringify(makePreview(500, 1)), { status: 200, headers: { "Content-Type": "application/json" } });
      }
      if (url.includes("/consent") && method === "POST") {
        consentCalls += 1;
        throw new TypeError("Dropped");
      }
      return new Response(null, { status: 404 });
    });

    renderWithApp("/basket");
    fireEvent.click((await screen.findAllByRole("button", { name: "Review order" }))[0]);
    fireEvent.click(await screen.findByRole("button", { name: /Approve order \(₹500\)/i }));

    expect(await screen.findByText(/Approval status could not be confirmed/i)).toBeInTheDocument();
    expect(screen.getByRole("button", { name: /Approve order \(₹500\)/i })).toBeDisabled();
    expect(screen.queryByRole("button", { name: /Place order/i })).not.toBeInTheDocument();
    expect(consentCalls).toBe(1);
  });

  it("prevents stale cart reads from overwriting newer state and invalidates preview on cart/profile change", async () => {
    setStoredSession("tok-seq", 3600);
    const oldReadDef = createDeferred<Response>();
    let getCartCalls = 0;

    vi.spyOn(globalThis, "fetch").mockImplementation((input, init) => {
      const url = String(input);
      const method = init?.method ?? "GET";
      if (url.endsWith("/api/me") && method === "GET") {
        return Promise.resolve(new Response(JSON.stringify(USER_A), { status: 200, headers: { "Content-Type": "application/json" } }));
      }
      if (url.endsWith("/api/me") && method === "PATCH") {
        return Promise.resolve(
          new Response(JSON.stringify({ ...USER_A, profile: { ...USER_A.profile, budget: 900 } }), {
            status: 200,
            headers: { "Content-Type": "application/json" },
          }),
        );
      }
      if (url.endsWith("/api/cart")) {
        getCartCalls += 1;
        if (getCartCalls === 1) {
          return Promise.resolve(new Response(JSON.stringify(makeCart(1)), { status: 200, headers: { "Content-Type": "application/json" } }));
        }
        return oldReadDef.promise;
      }
      return Promise.resolve(new Response(null, { status: 404 }));
    });

    const { CartProvider } = await import("../state/CartContext");
    render(
      <ToastProvider>
        <AuthProvider>
          <CartProvider>
            <Harness />
          </CartProvider>
        </AuthProvider>
      </ToastProvider>,
    );

    await waitFor(() => expect(screen.getByTestId("cart-ver")).toHaveTextContent("1"));
    fireEvent.click(screen.getByRole("button", { name: "Save Preview" }));
    expect(screen.getByTestId("conf-inv")).toHaveTextContent("valid");

    // Start slow older read, then apply newer authoritative v2 cart.
    fireEvent.click(screen.getByRole("button", { name: "Start Read" }));
    fireEvent.click(screen.getByRole("button", { name: "Apply V2" }));
    expect(screen.getByTestId("cart-ver")).toHaveTextContent("2");
    expect(screen.getByTestId("conf-inv")).toHaveTextContent(/basket changed/i);

    // Older v1 read resolves late -> MUST NOT revert cart back to v1!
    await act(async () => {
      oldReadDef.resolve(new Response(JSON.stringify(makeCart(1)), { status: 200, headers: { "Content-Type": "application/json" } }));
      await Promise.resolve();
    });
    expect(screen.getByTestId("cart-ver")).toHaveTextContent("2");

    // Save a fresh preview and change profile budget -> MUST invalidate preview!
    fireEvent.click(screen.getByRole("button", { name: "Save Preview" }));
    expect(screen.getByTestId("conf-inv")).toHaveTextContent("valid");
    fireEvent.click(screen.getByRole("button", { name: "Change Budget" }));
    await waitFor(() => expect(screen.getByTestId("conf-inv")).toHaveTextContent(/dining preferences changed/i));
  });

  it("ignores stale placement completion after logout without showing success toast or navigating", async () => {
    setStoredSession("tok-race-place", 3600);
    const placeDef = createDeferred<Response>();

    vi.spyOn(globalThis, "fetch").mockImplementation((input, init) => {
      const url = String(input);
      const method = init?.method ?? "GET";
      if (url.endsWith("/api/me")) {
        return Promise.resolve(new Response(JSON.stringify(USER_A), { status: 200, headers: { "Content-Type": "application/json" } }));
      }
      if (url.endsWith("/api/cart")) {
        return Promise.resolve(new Response(JSON.stringify(makeCart(1, 500)), { status: 200, headers: { "Content-Type": "application/json" } }));
      }
      if (url.endsWith("/api/orders/preview")) {
        return Promise.resolve(new Response(JSON.stringify(makePreview(500, 1)), { status: 200, headers: { "Content-Type": "application/json" } }));
      }
      if (url.includes("/consent")) {
        return Promise.resolve(
          new Response(
            JSON.stringify({ confirmation_id: CONF_ID, step: 1, consented: true, requires_second_confirmation: false, ready_to_place: true }),
            { status: 200, headers: { "Content-Type": "application/json" } },
          ),
        );
      }
      if (url.endsWith("/api/orders") && method === "POST") {
        return placeDef.promise;
      }
      return Promise.resolve(new Response(null, { status: 404 }));
    });

    renderWithApp("/basket");
    fireEvent.click((await screen.findAllByRole("button", { name: "Review order" }))[0]);
    fireEvent.click(await screen.findByRole("button", { name: /Approve order \(₹500\)/i }));
    fireEvent.click(await screen.findByRole("button", { name: /Place order \(₹500\)/i }));

    // Log out mid-flight via account menu -> ProtectedRoute redirects to Sign in.
    fireEvent.click(screen.getByRole("button", { name: /account menu for/i }));
    fireEvent.click(screen.getByRole("menuitem", { name: "Sign out" }));
    expect(await screen.findByRole("heading", { name: "Welcome back to your table." })).toBeInTheDocument();

    await act(async () => {
      placeDef.resolve(new Response(JSON.stringify({ order: ORDER_PLACED }), { status: 201, headers: { "Content-Type": "application/json" } }));
      await Promise.resolve();
    });

    expect(screen.queryByText(/Order placed!/i)).not.toBeInTheDocument();
    expect(screen.getByRole("heading", { name: "Welcome back to your table." })).toBeInTheDocument();
  });

  it("refuses to send confirm_switch=true when authoritative cart version drifted while switch dialog was open", async () => {
    setStoredSession("tok-drift", 3600);
    let getCartCalls = 0;
    const switchPosts: Record<string, unknown>[] = [];

    vi.spyOn(globalThis, "fetch").mockImplementation(async (input, init) => {
      const url = String(input);
      const method = init?.method ?? "GET";
      if (url.endsWith("/api/me")) {
        return new Response(JSON.stringify(USER_A), { status: 200, headers: { "Content-Type": "application/json" } });
      }
      if (url.endsWith("/api/restaurants/R001")) {
        return new Response(JSON.stringify(R001_DETAIL), { status: 200, headers: { "Content-Type": "application/json" } });
      }
      if (url.includes("/api/restaurants/R001/menu")) {
        return new Response(JSON.stringify({ restaurant: { id: "R001", name: "Chaat Hub 1", is_open: true }, dishes: [D1] }), {
          status: 200,
          headers: { "Content-Type": "application/json" },
        });
      }
      if (url.endsWith("/api/cart") && method === "GET") {
        getCartCalls += 1;
        const ver = getCartCalls === 1 ? 2 : 5; // drifted to v5 in another tab!
        return new Response(
          JSON.stringify({
            restaurant: { id: "R002", name: "Other Kitchen", is_open: true },
            items: [{ dish_id: "D0099", name: "Old Dish", quantity: 1, unit_price: 200, veg_type: "veg", allergens: [], violations: [] }],
            subtotal: 200,
            warnings: [],
            version: ver,
          }),
          { status: 200, headers: { "Content-Type": "application/json" } },
        );
      }
      if (url.endsWith("/api/cart/items") && method === "POST") {
        const body = JSON.parse(String(init?.body));
        switchPosts.push(body);
        return new Response(
          JSON.stringify({
            error: {
              code: "CART_RESTAURANT_MISMATCH",
              message: "Mismatch",
              details: { current_restaurant_id: "R002", requested_restaurant_id: "R001" },
            },
          }),
          { status: 409, headers: { "Content-Type": "application/json" } },
        );
      }
      return new Response(null, { status: 404 });
    });

    renderWithApp("/restaurants/R001");
    fireEvent.click(await screen.findByRole("button", { name: "Add Masala Dosa" }));
    expect(await screen.findByRole("dialog", { name: "Replace your basket?" })).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "Switch restaurant" }));
    expect(await screen.findByText(/your basket changed while this dialog was open/i)).toBeInTheDocument();
    expect(switchPosts).toHaveLength(1);
    expect(switchPosts[0].confirm_switch).toBe(false);
  });

  it("blocks duplicate cancellation on ambiguous error, pauses polling, and stops polling on DELIVERED", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    setStoredSession("tok-cancel-ambig", 3600);
    let cancelCalls = 0;
    let detailCalls = 0;
    let delivered = false;

    vi.spyOn(globalThis, "fetch").mockImplementation(async (input, init) => {
      const url = String(input);
      const method = init?.method ?? "GET";
      if (url.endsWith("/api/me")) {
        return new Response(JSON.stringify(USER_A), { status: 200, headers: { "Content-Type": "application/json" } });
      }
      if (url.endsWith("/api/cart")) {
        return new Response(JSON.stringify({ restaurant: null, items: [], subtotal: 0, warnings: [], version: 0 }), {
          status: 200,
          headers: { "Content-Type": "application/json" },
        });
      }
      if (url.endsWith(`/api/orders/${ORDER_ID}/cancel`) && method === "POST") {
        cancelCalls += 1;
        throw new TypeError("Network dropped");
      }
      if (url.endsWith(`/api/orders/${ORDER_ID}`)) {
        detailCalls += 1;
        return new Response(
          JSON.stringify(
            delivered
              ? { order: { ...ORDER_PLACED, status: "DELIVERED" }, events: ORDER_DETAIL.events }
              : ORDER_DETAIL,
          ),
          { status: 200, headers: { "Content-Type": "application/json" } },
        );
      }
      return new Response(null, { status: 404 });
    });

    renderWithApp(`/orders/${ORDER_ID}`);
    fireEvent.click(await screen.findByRole("button", { name: "Cancel order" }));
    fireEvent.click(await screen.findByRole("button", { name: "Confirm cancellation" }));

    expect(await screen.findByText(/couldn't confirm whether your cancellation went through/i)).toBeInTheDocument();
    expect(cancelCalls).toBe(1);
    expect(screen.queryByRole("button", { name: "Cancel order" })).not.toBeInTheDocument();

    // Polling paused while uncertain.
    const callsWhilePaused = detailCalls;
    await act(async () => {
      vi.advanceTimersByTime(30_000);
      await Promise.resolve();
    });
    expect(detailCalls).toBe(callsWhilePaused);

    // Explicit Refresh returns DELIVERED -> polling stays stopped!
    delivered = true;
    fireEvent.click(screen.getByRole("button", { name: "Refresh status" }));
    expect(await screen.findByText("Delivered")).toBeInTheDocument();
    const callsWhenDelivered = detailCalls;
    await act(async () => {
      vi.advanceTimersByTime(30_000);
      await Promise.resolve();
    });
    expect(detailCalls).toBe(callsWhenDelivered);
  });
});
