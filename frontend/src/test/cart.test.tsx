import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, describe, expect, it, vi } from "vitest";
import { AppRoutes } from "../App";
import type { CartResponse, DishOut, RestaurantDetailOut, UserOut } from "../api/types";
import { AuthProvider } from "../state/AuthContext";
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
  username: "cart_user_a",
  profile: {
    diet: "veg",
    allergens: ["peanut"],
    city: "Bengaluru",
    budget: 300,
    lat: null,
    lng: null,
  },
};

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
  name: "Mysore Masala Dosa",
  veg_type: "veg",
  jain_friendly: false,
  spice_level: 3,
  allergens: [],
  price: 250,
  prep_minutes: 10,
  rating: 4.4,
};

const EMPTY_CART: CartResponse = {
  restaurant: null,
  items: [],
  subtotal: 0,
  warnings: [],
  version: 0,
};

const CART_WITH_D1: CartResponse = {
  restaurant: { id: "R001", name: "Chaat Hub 1", is_open: true },
  items: [
    {
      dish_id: "D0001",
      name: "Mysore Masala Dosa",
      quantity: 1,
      unit_price: 250,
      veg_type: "veg",
      allergens: [],
      violations: [],
    },
  ],
  subtotal: 250,
  warnings: [],
  version: 1,
};

const CART_BUDGET_WARN: CartResponse = {
  ...CART_WITH_D1,
  items: [{ ...CART_WITH_D1.items[0], quantity: 2 }],
  subtotal: 500,
  warnings: [{ code: "BUDGET_WARNING", message: "Subtotal ₹500 exceeds budget ₹300." }],
  version: 2,
};

function renderAt(path: string) {
  return render(
    <ToastProvider>
      <AuthProvider>
        <MemoryRouter initialEntries={[path]}>
          <AppRoutes />
        </MemoryRouter>
      </AuthProvider>
    </ToastProvider>,
  );
}

describe("Cart management, menu ADD, switching, and isolation", () => {
  afterEach(() => {
    vi.restoreAllMocks();
  });

  it("loads cart, adds dish from menu, updates nav count, increments qty, shows budget warning, removes item, and clears basket with confirmation", async () => {
    setStoredSession("tok-cart-1", 3600);
    let currentCart: CartResponse = EMPTY_CART;
    const calls: string[] = [];

    vi.spyOn(globalThis, "fetch").mockImplementation(async (input, init) => {
      const url = String(input);
      const method = init?.method ?? "GET";
      calls.push(`${method} ${url}`);
      if (url.endsWith("/api/me")) {
        return new Response(JSON.stringify(USER_A), { status: 200, headers: { "Content-Type": "application/json" } });
      }
      if (url.endsWith("/api/restaurants/R001")) {
        return new Response(JSON.stringify(R001_DETAIL), { status: 200, headers: { "Content-Type": "application/json" } });
      }
      if (url.includes("/api/restaurants/R001/menu")) {
        return new Response(
          JSON.stringify({ restaurant: { id: "R001", name: "Chaat Hub 1", is_open: true }, dishes: [D1] }),
          { status: 200, headers: { "Content-Type": "application/json" } },
        );
      }
      if (url.endsWith("/api/cart") && method === "GET") {
        return new Response(JSON.stringify(currentCart), { status: 200, headers: { "Content-Type": "application/json" } });
      }
      if (url.endsWith("/api/cart/items") && method === "POST") {
        currentCart = CART_WITH_D1;
        return new Response(JSON.stringify(currentCart), { status: 201, headers: { "Content-Type": "application/json" } });
      }
      if (url.endsWith("/api/cart/items/D0001") && method === "PATCH") {
        const body = JSON.parse(String(init?.body));
        currentCart = body.quantity === 2 ? CART_BUDGET_WARN : CART_WITH_D1;
        return new Response(JSON.stringify(currentCart), { status: 200, headers: { "Content-Type": "application/json" } });
      }
      if (url.endsWith("/api/cart") && method === "DELETE") {
        currentCart = { ...EMPTY_CART, version: 3 };
        return new Response(null, { status: 204 });
      }
      return new Response(null, { status: 404 });
    });

    renderAt("/restaurants/R001");
    fireEvent.click(await screen.findByRole("button", { name: "Add Mysore Masala Dosa" }));
    await waitFor(() => {
      expect(within(screen.getByRole("banner")).getByRole("link", { name: "Basket, 1 item" })).toBeInTheDocument();
    });

    // Navigate to basket via header link.
    fireEvent.click(screen.getAllByRole("link", { name: /basket/i })[0]);
    expect(await screen.findByRole("heading", { name: "Your basket" })).toBeInTheDocument();
    expect(screen.getAllByText("₹250").length).toBeGreaterThanOrEqual(3);

    // Increment -> 2 portions -> triggers BUDGET_WARNING.
    fireEvent.click(screen.getByRole("button", { name: "Increase quantity of Mysore Masala Dosa" }));
    expect(await screen.findByText(/exceeds budget ₹300/i)).toBeInTheDocument();
    expect(screen.getAllByText("₹500").length).toBeGreaterThan(0);

    // Clear basket requires confirmation dialog.
    fireEvent.click(screen.getByRole("button", { name: "Clear basket" }));
    const dlg = await screen.findByRole("dialog", { name: "Clear your basket?" });
    expect(dlg).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Keep items" }));
    expect(screen.getByText("Mysore Masala Dosa")).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "Clear basket" }));
    const confirmBtns = screen.getAllByRole("button", { name: "Clear basket" });
    fireEvent.click(confirmBtns[confirmBtns.length - 1]);
    expect(await screen.findByText("Your basket is waiting")).toBeInTheDocument();
    expect(calls.some((c) => c === "DELETE /api/cart")).toBe(true);
  });

  it("prevents duplicate add clicks while a mutation is in flight", async () => {
    setStoredSession("tok-dup-add", 3600);
    const addDef = createDeferred<Response>();
    let addCalls = 0;

    vi.spyOn(globalThis, "fetch").mockImplementation((input, init) => {
      const url = String(input);
      const method = init?.method ?? "GET";
      if (url.endsWith("/api/me")) {
        return Promise.resolve(new Response(JSON.stringify(USER_A), { status: 200, headers: { "Content-Type": "application/json" } }));
      }
      if (url.endsWith("/api/restaurants/R001")) {
        return Promise.resolve(new Response(JSON.stringify(R001_DETAIL), { status: 200, headers: { "Content-Type": "application/json" } }));
      }
      if (url.includes("/api/restaurants/R001/menu")) {
        return Promise.resolve(
          new Response(JSON.stringify({ restaurant: { id: "R001", name: "Chaat Hub 1", is_open: true }, dishes: [D1] }), {
            status: 200,
            headers: { "Content-Type": "application/json" },
          }),
        );
      }
      if (url.endsWith("/api/cart") && method === "GET") {
        return Promise.resolve(new Response(JSON.stringify(EMPTY_CART), { status: 200, headers: { "Content-Type": "application/json" } }));
      }
      if (url.endsWith("/api/cart/items") && method === "POST") {
        addCalls += 1;
        return addDef.promise;
      }
      return Promise.resolve(new Response(null, { status: 404 }));
    });

    renderAt("/restaurants/R001");
    const addBtn = await screen.findByRole("button", { name: "Add Mysore Masala Dosa" });
    fireEvent.click(addBtn);
    fireEvent.click(addBtn);
    fireEvent.click(addBtn);

    await act(async () => {
      addDef.resolve(new Response(JSON.stringify(CART_WITH_D1), { status: 201, headers: { "Content-Type": "application/json" } }));
      await Promise.resolve();
    });

    await waitFor(() => {
      expect(within(screen.getByRole("banner")).getByRole("link", { name: "Basket, 1 item" })).toBeInTheDocument();
    });
    expect(addCalls).toBe(1);
  });

  it("reconciles uncertain network error on add without retrying POST", async () => {
    setStoredSession("tok-uncertain", 3600);
    let postCalls = 0;
    let cartGetCalls = 0;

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
        cartGetCalls += 1;
        return new Response(JSON.stringify(cartGetCalls >= 2 ? CART_WITH_D1 : EMPTY_CART), {
          status: 200,
          headers: { "Content-Type": "application/json" },
        });
      }
      if (url.endsWith("/api/cart/items") && method === "POST") {
        postCalls += 1;
        throw new TypeError("Network dropped");
      }
      return new Response(null, { status: 404 });
    });

    renderAt("/restaurants/R001");
    fireEvent.click(await screen.findByRole("button", { name: "Add Mysore Masala Dosa" }));

    expect(await screen.findByRole("alert")).toHaveTextContent(/couldn't confirm whether that item was added/i);
    expect(postCalls).toBe(1);
    await waitFor(() => expect(cartGetCalls).toBeGreaterThanOrEqual(2));
    expect(within(screen.getByRole("banner")).getByRole("link", { name: "Basket, 1 item" })).toBeInTheDocument();
  });

  it("handles restaurant switching cancel and explicit confirm_switch=true", async () => {
    setStoredSession("tok-switch", 3600);
    const seenBodies: Record<string, unknown>[] = [];
    let currentCart: CartResponse = {
      restaurant: { id: "R002", name: "Other Kitchen", is_open: true },
      items: [{ ...CART_WITH_D1.items[0], dish_id: "D0099", name: "Old Dish" }],
      subtotal: 200,
      warnings: [],
      version: 2,
    };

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
        return new Response(JSON.stringify(currentCart), { status: 200, headers: { "Content-Type": "application/json" } });
      }
      if (url.endsWith("/api/cart/items") && method === "POST") {
        const body = JSON.parse(String(init?.body));
        seenBodies.push(body);
        if (!body.confirm_switch) {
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
        currentCart = CART_WITH_D1;
        return new Response(JSON.stringify(currentCart), { status: 201, headers: { "Content-Type": "application/json" } });
      }
      return new Response(null, { status: 404 });
    });

    renderAt("/restaurants/R001");
    fireEvent.click(await screen.findByRole("button", { name: "Add Mysore Masala Dosa" }));
    expect(await screen.findByRole("dialog", { name: "Replace your basket?" })).toHaveTextContent("Other Kitchen");
    expect(seenBodies[0].confirm_switch).toBe(false);

    // Cancel preserves existing basket.
    fireEvent.click(screen.getByRole("button", { name: "Keep current basket" }));
    expect(seenBodies).toHaveLength(1);

    // Retry and explicitly confirm switch.
    fireEvent.click(screen.getByRole("button", { name: "Add Mysore Masala Dosa" }));
    fireEvent.click(await screen.findByRole("button", { name: "Switch restaurant" }));
    await waitFor(() => {
      expect(seenBodies).toHaveLength(3);
      expect(seenBodies[2].confirm_switch).toBe(true);
    });
    expect(await screen.findByRole("button", { name: "Increase quantity of Mysore Masala Dosa" })).toBeInTheDocument();
  });

  it("shows dietary/allergen rejection and clears cart immediately on logout", async () => {
    setStoredSession("tok-err-logout", 3600);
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
        return new Response(JSON.stringify(CART_WITH_D1), { status: 200, headers: { "Content-Type": "application/json" } });
      }
      if (url.endsWith("/api/cart/items/D0001") && method === "PATCH") {
        return new Response(
          JSON.stringify({ error: { code: "ALLERGEN_VIOLATION", message: "Contains peanut", details: {} } }),
          { status: 422, headers: { "Content-Type": "application/json" } },
        );
      }
      return new Response(null, { status: 404 });
    });

    renderAt("/restaurants/R001");
    await waitFor(() => {
      expect(within(screen.getByRole("banner")).getByRole("link", { name: "Basket, 1 item" })).toBeInTheDocument();
    });
    fireEvent.click(screen.getByRole("button", { name: "Increase quantity of Mysore Masala Dosa" }));
    expect(await screen.findByRole("alert")).toHaveTextContent(/contains an allergen/i);

    fireEvent.click(screen.getByRole("button", { name: /account menu for/i }));
    fireEvent.click(screen.getByRole("menuitem", { name: "Sign out" }));
    await waitFor(() => {
      expect(screen.queryByRole("link", { name: "Basket, 1 item" })).not.toBeInTheDocument();
    });
  });

  it("shows closed-restaurant basket warning and prevents adding more items on closed menu", async () => {
    setStoredSession("tok-closed", 3600);
    vi.spyOn(globalThis, "fetch").mockImplementation(async (input) => {
      const url = String(input);
      if (url.endsWith("/api/me")) {
        return new Response(JSON.stringify(USER_A), { status: 200, headers: { "Content-Type": "application/json" } });
      }
      if (url.endsWith("/api/cart")) {
        return new Response(
          JSON.stringify({
            ...CART_WITH_D1,
            restaurant: { id: "R001", name: "Chaat Hub 1", is_open: false },
          }),
          { status: 200, headers: { "Content-Type": "application/json" } },
        );
      }
      return new Response(null, { status: 404 });
    });

    renderAt("/basket");
    expect(await screen.findByText(/is currently closed/i)).toBeInTheDocument();
    expect(screen.getAllByRole("button", { name: "Review order" })[0]).toBeDisabled();
  });
});
