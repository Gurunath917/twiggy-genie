import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, describe, expect, it, vi } from "vitest";
import { AppRoutes } from "../App";
import type { DishOut, RestaurantDetailOut, UserOut } from "../api/types";
import { AuthProvider } from "../state/AuthContext";
import { ToastProvider } from "../state/ToastContext";
import { setStoredSession } from "../state/tokenStorage";

function createDeferred<T>() {
  let resolve!: (value: T) => void;
  const promise = new Promise<T>((res) => {
    resolve = res;
  });
  return { promise, resolve };
}

const NONVEG_PROFILE_USER: UserOut = {
  id: "33333333-3333-4333-8333-333333333333",
  username: "menu_explorer",
  profile: {
    diet: "nonveg",
    allergens: ["peanut"],
    city: "Bengaluru",
    budget: 300,
    lat: null,
    lng: null,
  },
};

const CLOSED_MUMBAI_DETAIL: RestaurantDetailOut = {
  id: "R013",
  name: "Monsoon Coastal Kitchen",
  city: "Mumbai",
  cuisine: "Seafood",
  rating: 4.6,
  price_band: 3,
  is_open: false,
  open_hours: "18:00-23:00",
  eta_minutes: 24,
  eta_source: "city_centroid",
  eta_is_estimated: true,
  description: "Coastal curries <b>raw tag test</b> served in Mumbai.",
  menu_url: "/api/restaurants/R013/menu",
};

const SAMPLE_DISHES: DishOut[] = [
  {
    id: "D0101",
    name: "House Paneer Curry",
    veg_type: "veg",
    jain_friendly: false,
    spice_level: 2,
    allergens: [],
    price: 260,
    prep_minutes: 15,
    rating: 4.3,
  },
  {
    id: "D0102",
    name: "House Paneer Curry",
    veg_type: "veg",
    jain_friendly: true,
    spice_level: 4,
    allergens: ["dairy"],
    price: 380,
    prep_minutes: 18,
    rating: 4.6,
  },
  {
    id: "D0103",
    name: "Egg Roast Masala",
    veg_type: "egg",
    jain_friendly: false,
    spice_level: 3,
    allergens: ["egg"],
    price: 290,
    prep_minutes: 14,
    rating: 4.1,
  },
  {
    id: "D0104",
    name: "Fish Fry Special",
    veg_type: "nonveg",
    jain_friendly: false,
    spice_level: 5,
    allergens: ["shellfish"],
    price: 440,
    prep_minutes: 20,
    rating: 4.8,
  },
];

function renderMenu(initialEntry: string) {
  return render(
    <ToastProvider>
      <AuthProvider>
        <MemoryRouter initialEntries={[initialEntry]}>
          <AppRoutes />
        </MemoryRouter>
      </AuthProvider>
    </ToastProvider>,
  );
}

describe("Restaurant menu browsing, dietary honesty, and safety boundaries", () => {
  afterEach(() => {
    vi.restoreAllMocks();
  });

  it("renders duplicate dish names distinctly by ID, Jain strictly by flag, allergen honesty, soft budget warning, closed & cross-city notices, and zero mutations", async () => {
    setStoredSession("tok-menu", 3600);
    const fetchSpy = vi.spyOn(globalThis, "fetch").mockImplementation(async (input) => {
      const url = String(input);
      if (url.endsWith("/api/me")) {
        return new Response(JSON.stringify(NONVEG_PROFILE_USER), {
          status: 200,
          headers: { "Content-Type": "application/json" },
        });
      }
      if (url.endsWith("/api/restaurants/R013")) {
        return new Response(JSON.stringify(CLOSED_MUMBAI_DETAIL), {
          status: 200,
          headers: { "Content-Type": "application/json" },
        });
      }
      if (url.includes("/api/restaurants/R013/menu")) {
        return new Response(
          JSON.stringify({
            restaurant: { id: "R013", name: "Monsoon Coastal Kitchen", is_open: false },
            dishes: SAMPLE_DISHES,
          }),
          { status: 200, headers: { "Content-Type": "application/json" } },
        );
      }
      if (url.endsWith("/api/cart")) {
        return new Response(
          JSON.stringify({ restaurant: null, items: [], subtotal: 0, warnings: [], version: 0 }),
          { status: 200, headers: { "Content-Type": "application/json" } },
        );
      }
      return new Response(null, { status: 404 });
    });

    const { container } = renderMenu("/restaurants/R013");
    await screen.findByText("Monsoon Coastal Kitchen");
    expect(screen.getByRole("heading", { name: "Monsoon Coastal Kitchen" })).toBeInTheDocument();

    // Closed & cross-city notices + honest dietary/cross-contamination messaging (no milestone jargon).
    expect(screen.getByText(/currently closed in India time \(IST\)/i)).toBeInTheDocument();
    expect(screen.getByText(/while your saved delivery city is/i)).toBeInTheDocument();
    expect(screen.getByText(/without changing your saved dietary and allergen restrictions/i)).toBeInTheDocument();
    expect(screen.getByText(/cannot guarantee zero cross-contamination/i)).toBeInTheDocument();
    expect(container.textContent).not.toMatch(/M7\.\d|tighten-only|soft preference/i);

    // Untrusted raw restaurant description must NOT render in customer-facing menu header.
    expect(screen.queryByText(/<b>raw tag test<\/b>/i)).not.toBeInTheDocument();
    expect(container.querySelector(".tg-menu-desc")).toBeNull();

    // Duplicate dish names rendered separately via internal dish IDs without exposing IDs as visible text.
    const d1 = container.querySelector('[data-dish-id="D0101"]')!;
    const d2 = container.querySelector('[data-dish-id="D0102"]')!;
    expect(d1).toBeInTheDocument();
    expect(d2).toBeInTheDocument();
    expect(d1).toHaveTextContent("House Paneer Curry");
    expect(d2).toHaveTextContent("House Paneer Curry");
    expect(d1).not.toHaveTextContent("D0101");
    expect(d2).not.toHaveTextContent("D0102");
    expect(d1).toHaveTextContent("₹260");
    expect(d2).toHaveTextContent("₹380");

    // Jain-friendly ONLY when dish.jain_friendly === true (never inferred from veg_type === "veg").
    expect(d1).not.toHaveTextContent("Jain-friendly");
    expect(d2).toHaveTextContent("Jain-friendly");

    // Empty allergens MUST say "No allergens listed", never "allergen-free" or "verified safe".
    expect(d1).toHaveTextContent("No allergens listed");
    expect(container.textContent?.toLowerCase()).not.toContain("allergen-free");
    expect(container.textContent?.toLowerCase()).not.toContain("verified safe");

    // Soft budget warning (budget 300).
    expect(d1).not.toHaveTextContent("Above preferred budget");
    expect(d2).toHaveTextContent("Above preferred budget");

    // Diet marks for egg and nonveg.
    expect(screen.getByText("Contains egg")).toBeInTheDocument();
    expect(screen.getByText("Non-vegetarian")).toBeInTheDocument();

    // Zero fake add buttons & zero mutating requests.
    expect(screen.queryByRole("button", { name: /add to basket|add item/i })).not.toBeInTheDocument();
    expect(fetchSpy.mock.calls.every(([, init]) => (init?.method ?? "GET") === "GET")).toBe(true);
  });

  it("applies client-side dish search, server-side menu filters, spice validation, and hides profile-locked allergen checkboxes", async () => {
    setStoredSession("tok-menu-filter", 3600);
    const menuUrls: string[] = [];
    vi.spyOn(globalThis, "fetch").mockImplementation(async (input) => {
      const url = String(input);
      if (url.endsWith("/api/me")) {
        return new Response(JSON.stringify(NONVEG_PROFILE_USER), {
          status: 200,
          headers: { "Content-Type": "application/json" },
        });
      }
      if (url.endsWith("/api/restaurants/R013")) {
        return new Response(JSON.stringify({ ...CLOSED_MUMBAI_DETAIL, is_open: true }), {
          status: 200,
          headers: { "Content-Type": "application/json" },
        });
      }
      if (url.includes("/api/restaurants/R013/menu")) {
        menuUrls.push(url);
        return new Response(
          JSON.stringify({
            restaurant: { id: "R013", name: "Monsoon Coastal Kitchen", is_open: true },
            dishes: SAMPLE_DISHES,
          }),
          { status: 200, headers: { "Content-Type": "application/json" } },
        );
      }
      return new Response(null, { status: 404 });
    });

    renderMenu("/restaurants/R013");
    await screen.findByRole("heading", { name: "Monsoon Coastal Kitchen" });

    // Saved profile allergen "Peanut" must NOT be presented as an optional toggle users could uncheck.
    expect(screen.queryByLabelText("Peanut")).not.toBeInTheDocument();
    expect(screen.getByLabelText("Dairy")).toBeInTheDocument();

    // Client-side dish search narrows loaded dishes without extra server request.
    const callsBeforeSearch = menuUrls.length;
    fireEvent.change(screen.getByLabelText("Search dishes"), { target: { value: "Fish Fry" } });
    expect(await screen.findByText(/showing 1 of 4 loaded dishes/i)).toBeInTheDocument();
    expect(menuUrls.length).toBe(callsBeforeSearch);

    // Server-side filters: max price validation blocks decimal string.
    fireEvent.change(screen.getByLabelText("Max dish price (₹)"), { target: { value: "250.5" } });
    expect(await screen.findByText(/whole rupees only/i)).toBeInTheDocument();
    fireEvent.change(screen.getByLabelText("Max dish price (₹)"), { target: { value: "350" } });

    // Spice range validation prevents invalid min > max query.
    fireEvent.change(screen.getByLabelText("Min spice"), { target: { value: "4" } });
    fireEvent.change(screen.getByLabelText("Max spice"), { target: { value: "2" } });
    expect(await screen.findByText(/minimum spice cannot exceed maximum spice/i)).toBeInTheDocument();
    fireEvent.change(screen.getByLabelText("Max spice"), { target: { value: "5" } });

    // Expandable menu Filters toggle exposes accessible expanded state and active count.
    const menuFiltersToggle = screen.getByRole("button", { name: /^Filters/i });
    expect(menuFiltersToggle).toHaveAttribute("aria-expanded", "false");
    fireEvent.click(menuFiltersToggle);
    expect(menuFiltersToggle).toHaveAttribute("aria-expanded", "true");

    fireEvent.click(screen.getByRole("button", { name: "Vegetarian only" }));
    fireEvent.click(screen.getByLabelText("Dairy"));

    expect(screen.getByRole("button", { name: /Filters \(5\)/i })).toBeInTheDocument();

    await waitFor(() => {
      const last = menuUrls[menuUrls.length - 1];
      expect(last).toContain("max_price=350");
      expect(last).toContain("spice_min=4");
      expect(last).toContain("spice_max=5");
      expect(last).toContain("veg_only=true");
      expect(last).toContain("exclude_allergens=dairy");
    });
  });

  it("renders friendly not-found state on 404 restaurant", async () => {
    setStoredSession("tok-404", 3600);
    vi.spyOn(globalThis, "fetch").mockImplementation(async (input) => {
      const url = String(input);
      if (url.endsWith("/api/me")) {
        return new Response(JSON.stringify(NONVEG_PROFILE_USER), {
          status: 200,
          headers: { "Content-Type": "application/json" },
        });
      }
      return new Response(
        JSON.stringify({ error: { code: "RESTAURANT_NOT_FOUND", message: "Missing", details: {} } }),
        { status: 404, headers: { "Content-Type": "application/json" } },
      );
    });

    renderMenu("/restaurants/R999");
    expect(await screen.findByRole("heading", { name: "Kitchen not found" })).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "Explore restaurants" })).toHaveAttribute(
      "href",
      "/restaurants",
    );
  });

  it("ignores stale menu responses when filter toggles rapidly", async () => {
    setStoredSession("tok-menu-race", 3600);
    const slowDef = createDeferred<Response>();
    const fastDef = createDeferred<Response>();

    vi.spyOn(globalThis, "fetch").mockImplementation((input) => {
      const url = String(input);
      if (url.endsWith("/api/me")) {
        return Promise.resolve(
          new Response(JSON.stringify(NONVEG_PROFILE_USER), {
            status: 200,
            headers: { "Content-Type": "application/json" },
          }),
        );
      }
      if (url.endsWith("/api/restaurants/R013")) {
        return Promise.resolve(
          new Response(JSON.stringify({ ...CLOSED_MUMBAI_DETAIL, is_open: true }), {
            status: 200,
            headers: { "Content-Type": "application/json" },
          }),
        );
      }
      if (url.includes("jain_friendly=true")) return fastDef.promise;
      if (url.includes("veg_only=true")) return slowDef.promise;
      return Promise.resolve(
        new Response(
          JSON.stringify({
            restaurant: { id: "R013", name: "Monsoon Coastal Kitchen", is_open: true },
            dishes: SAMPLE_DISHES,
          }),
          { status: 200, headers: { "Content-Type": "application/json" } },
        ),
      );
    });

    renderMenu("/restaurants/R013");
    await screen.findByRole("heading", { name: "Monsoon Coastal Kitchen" });

    fireEvent.click(screen.getByRole("button", { name: "Vegetarian only" }));
    fireEvent.click(screen.getByRole("button", { name: "Jain-friendly only" }));

    await act(async () => {
      fastDef.resolve(
        new Response(
          JSON.stringify({
            restaurant: { id: "R013", name: "Monsoon Coastal Kitchen", is_open: true },
            dishes: [{ ...SAMPLE_DISHES[1], name: "Latest Jain Dish" }],
          }),
          { status: 200, headers: { "Content-Type": "application/json" } },
        ),
      );
      await Promise.resolve();
    });
    expect(await screen.findByText("Latest Jain Dish")).toBeInTheDocument();

    await act(async () => {
      slowDef.resolve(
        new Response(
          JSON.stringify({
            restaurant: { id: "R013", name: "Monsoon Coastal Kitchen", is_open: true },
            dishes: [{ ...SAMPLE_DISHES[0], name: "Stale Veg Dish" }],
          }),
          { status: 200, headers: { "Content-Type": "application/json" } },
        ),
      );
      await Promise.resolve();
    });

    expect(screen.getByText("Latest Jain Dish")).toBeInTheDocument();
    expect(screen.queryByText("Stale Veg Dish")).not.toBeInTheDocument();
  });

  it("redirects unauthenticated visitors on /restaurants/:id to Sign in", async () => {
    const fetchSpy = vi.spyOn(globalThis, "fetch");
    renderMenu("/restaurants/R001");
    expect(await screen.findByRole("heading", { name: "Welcome back to your table." })).toBeInTheDocument();
    expect(fetchSpy).not.toHaveBeenCalled();
  });
});
