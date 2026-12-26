import { render, screen, waitFor, within } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, describe, expect, it, vi } from "vitest";
import authCss from "../styles/auth.css?raw";
import baseCss from "../styles/base.css?raw";
import commerceCss from "../styles/commerce.css?raw";
import discoveryCss from "../styles/discovery.css?raw";
import genieCss from "../styles/genie.css?raw";
import layoutCss from "../styles/layout.css?raw";
import tokensCss from "../styles/tokens.css?raw";
import { AppRoutes } from "../App";
import type { CartResponse, UserOut } from "../api/types";
import { AuthProvider } from "../state/AuthContext";
import { ToastProvider } from "../state/ToastContext";
import { setStoredSession } from "../state/tokenStorage";

const USER_M75: UserOut = {
  id: "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb",
  username: "audit_user",
  profile: {
    diet: "veg",
    allergens: ["peanut"],
    city: "Bengaluru",
    budget: 350,
    lat: null,
    lng: null,
  },
};

const ORDER_ID = "12345678-1234-4123-8123-123456789abc";

function makeCart(qty: number): CartResponse {
  if (qty <= 0) {
    return { restaurant: null, items: [], subtotal: 0, warnings: [], version: 0 };
  }
  return {
    restaurant: { id: "R001", name: "Spice Garden", is_open: true },
    items: [
      {
        dish_id: "D0001",
        name: "Masala Dosa",
        quantity: qty,
        unit_price: 150,
        veg_type: "veg",
        allergens: [],
        violations: [],
      },
    ],
    subtotal: qty * 150,
    warnings: [],
    version: 1,
  };
}

function jsonResponse(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

function renderAt(path: string, authed = true) {
  if (authed) {
    setStoredSession("tok-audit", 3600);
  }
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

function readToken(name: string): string {
  const m = tokensCss.match(new RegExp(`${name}:\\s*(#[0-9a-fA-F]{6})\\s*;`));
  if (!m) throw new Error(`Missing token ${name}`);
  return m[1];
}

function relativeLuminance(hex: string): number {
  const clean = hex.slice(1);
  const channels = [0, 2, 4].map((idx) => parseInt(clean.slice(idx, idx + 2), 16) / 255);
  const linear = channels.map((c) => (c <= 0.03928 ? c / 12.92 : ((c + 0.055) / 1.055) ** 2.4));
  return 0.2126 * linear[0] + 0.7152 * linear[1] + 0.0722 * linear[2];
}

function contrastRatio(fg: string, bg: string): number {
  const [l1, l2] = [relativeLuminance(fg), relativeLuminance(bg)].sort((a, b) => b - a);
  return (l1 + 0.05) / (l2 + 0.05);
}

function isGuardedByFinePointerHover(css: string, selector: string): boolean {
  const escaped = selector.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
  const guarded = new RegExp(
    `@media\\s*\\(hover:\\s*hover\\)\\s*and\\s*\\(pointer:\\s*fine\\)\\s*\\{[\\s\\S]*?${escaped}\\s*\\{`,
  );
  if (!guarded.test(css)) return false;
  // Ensure there is no separate unguarded rule for the same exact selector.
  const withoutGuarded = css.replace(
    /@media\s*\(hover:\s*hover\)\s*and\s*\(pointer:\s*fine\)\s*\{(?:[^{}]*|\{[^{}]*\})*\}/g,
    "",
  );
  return !new RegExp(`^\\s*${escaped}\\s*\\{`, "m").test(withoutGuarded);
}

afterEach(() => {
  vi.restoreAllMocks();
});

describe("M7.5B.2 professional UI audit fixes", () => {
  it("announces authoritative mobile Basket item count for zero, singular, and plural counts", async () => {
    for (const [qty, expected] of [
      [0, "Basket"],
      [1, "Basket, 1 item"],
      [3, "Basket, 3 items"],
    ] as const) {
      vi.spyOn(globalThis, "fetch").mockImplementation(async (input) => {
        const url = String(input);
        if (url.endsWith("/api/me")) return jsonResponse(USER_M75);
        if (url.endsWith("/api/cart")) return jsonResponse(makeCart(qty));
        if (url.endsWith("/api/orders")) return jsonResponse({ orders: [] });
        return jsonResponse({ restaurants: [] });
      });

      const { unmount } = renderAt("/orders");
      const mobNav = await screen.findByRole("navigation", { name: "Mobile navigation" });
      await waitFor(() => {
        const basketLink = within(mobNav).getByRole("link", { name: expected });
        expect(basketLink).toHaveAttribute("href", "/basket");
        const countBadge = basketLink.querySelector(".tg-mob-count");
        if (qty > 0) {
          expect(countBadge).toHaveTextContent(String(qty));
          expect(countBadge).toHaveAttribute("aria-hidden", "true");
        } else {
          expect(countBadge).toBeNull();
        }
      });

      unmount();
      vi.restoreAllMocks();
    }
  });

  it("keeps a single Sign in CTA in header for signed-out visitors and exposes Restaurants & delivery location", async () => {
    const { unmount } = renderAt("/", false);
    const header = screen.getByRole("banner");
    const footer = screen.getByRole("contentinfo");
    const headerSignIns = within(header).getAllByRole("link", { name: "Sign in" });
    expect(headerSignIns).toHaveLength(1);
    expect(within(footer).queryByRole("link", { name: "Sign in" })).not.toBeInTheDocument();
    expect(within(footer).queryByRole("button", { name: "Sign out" })).not.toBeInTheDocument();
    expect(document.title).toBe("Twiggy Genie — Food for your table");
    unmount();

    vi.spyOn(globalThis, "fetch").mockImplementation(async (input) => {
      const url = String(input);
      if (url.endsWith("/api/me")) return jsonResponse(USER_M75);
      if (url.endsWith("/api/cart")) return jsonResponse(makeCart(0));
      return jsonResponse({ restaurants: [] });
    });

    renderAt("/restaurants");
    const primaryNav = await screen.findByRole("navigation", { name: "Primary" });
    const mobileNav = screen.getByRole("navigation", { name: "Mobile navigation" });
    expect(within(primaryNav).getByRole("link", { name: "Home" })).toHaveAttribute("href", "/");
    expect(within(primaryNav).getByRole("link", { name: "Restaurants" })).toHaveAttribute("href", "/restaurants");
    expect(within(primaryNav).getByRole("link", { name: "Ask Genie" })).toHaveAttribute("href", "/genie");
    expect(within(primaryNav).getByRole("link", { name: "My orders" })).toHaveAttribute("href", "/orders");
    expect(within(mobileNav).getByRole("link", { name: "Home" })).toHaveAttribute("href", "/");
    expect(within(mobileNav).getByRole("link", { name: "Restaurants" })).toHaveAttribute("href", "/restaurants");
    expect(within(mobileNav).getByRole("link", { name: "Ask Genie" })).toHaveAttribute("href", "/genie");
    expect(within(mobileNav).getByRole("link", { name: "Basket" })).toHaveAttribute("href", "/basket");
    expect(within(mobileNav).getByRole("link", { name: "Orders" })).toHaveAttribute("href", "/orders");
    expect(await screen.findByRole("link", { name: "Delivery location: Bengaluru. Edit delivery location" })).toBeInTheDocument();
    expect(document.title).toBe("Explore restaurants | Twiggy Genie");
  });

  it("sets clean route-specific document titles without exposing order UUIDs", async () => {
    vi.spyOn(globalThis, "fetch").mockImplementation(async (input) => {
      const url = String(input);
      if (url.endsWith("/api/me")) return jsonResponse(USER_M75);
      if (url.endsWith("/api/cart")) return jsonResponse(makeCart(0));
      if (url.endsWith(`/api/orders/${ORDER_ID}`)) {
        return jsonResponse({
          order: {
            id: ORDER_ID,
            status: "PLACED",
            restaurant_id: "R001",
            total_amount: 150,
            eta_minutes: 25,
            eta_source: "city_centroid",
            eta_is_estimated: true,
            placed_at: "2026-12-25T10:00:00Z",
          },
          events: [{ from_status: null, to_status: "PLACED", occurred_at: "2026-12-25T10:00:00Z" }],
        });
      }
      if (url.endsWith("/api/restaurants/R001")) {
        return jsonResponse({
          id: "R001",
          name: "Spice Garden",
          city: "Bengaluru",
          cuisine: "South Indian",
          rating: 4.5,
          price_band: 2,
          is_open: true,
          open_hours: "09:00-22:00",
          eta_minutes: 20,
          eta_source: "city_centroid",
          eta_is_estimated: true,
          description: "Warm dosas.",
          menu_url: "/api/restaurants/R001/menu",
        });
      }
      if (url.includes("/api/restaurants/R001/menu")) {
        return jsonResponse({
          restaurant: { id: "R001", name: "Spice Garden", is_open: true },
          dishes: [],
        });
      }
      return jsonResponse({ orders: [] });
    });

    const cases: Array<[string, boolean, string]> = [
      ["/login", false, "Sign in | Twiggy Genie"],
      ["/register", false, "Create account | Twiggy Genie"],
      ["/genie", true, "Genie Concierge | Twiggy Genie"],
      ["/basket", true, "Your basket | Twiggy Genie"],
      ["/orders", true, "Your orders | Twiggy Genie"],
      ["/preferences", true, "Dining preferences | Twiggy Genie"],
      ["/restaurants/R001", true, "Spice Garden | Twiggy Genie"],
      [`/orders/${ORDER_ID}`, true, "Order details | Twiggy Genie"],
      ["/missing-page", false, "Page not found | Twiggy Genie"],
    ];

    for (const [path, authed, expectedTitle] of cases) {
      const { unmount } = renderAt(path, authed);
      await waitFor(() => expect(document.title).toBe(expectedTitle));
      expect(document.title).not.toContain(ORDER_ID);
      unmount();
    }
  });

  it("enforces WCAG SC 1.4.11 control border contrast, tablet nav offsets, hover guards, and reduced motion in CSS", () => {
    const borderControl = readToken("--color-border-control");
    const adjacentBackgrounds = [
      "--color-surface",
      "--color-canvas",
      "--color-surface-linen",
      "--color-surface-sand",
      "--color-accent-tint",
    ].map(readToken);
    for (const bg of adjacentBackgrounds) {
      expect(contrastRatio(borderControl, bg)).toBeGreaterThanOrEqual(3.0);
    }

    // UI-01: Single 860px handoff with consistent dependent offsets (no 641–860px dead zone).
    const layout860Block = layoutCss.match(/@media \(max-width: 860px\) \{[\s\S]*?\n\}/)?.[0] ?? "";
    expect(layout860Block).toContain(".tg-desk-nav");
    expect(layout860Block).toContain(".tg-mob-nav {\n    display: grid;\n  }");
    expect(layout860Block).toContain(".tg-page");
    expect(layout860Block).toContain(".tg-footer");
    expect(layout860Block).toContain(".tg-toast-host");
    expect(commerceCss).toMatch(/@media \(max-width: 860px\) \{[\s\S]*?\.tg-mob-checkout-bar/);
    expect(genieCss).toMatch(/@media \(max-width: 860px\) \{[\s\S]*?\.tg-genie-composer-dock/);
    expect(genieCss).toContain("scroll-margin-bottom:");
    expect(genieCss).toMatch(/@media \(max-width: 340px\) \{[\s\S]*?\.tg-starter-grid/);

    // UI-04: Touch targets upgraded on coarse pointers.
    expect(commerceCss).toMatch(/@media \(pointer: coarse\) \{[\s\S]*?\.tg-qty-ctrl button[\s\S]*?44px/);
    expect(commerceCss).toMatch(/@media \(pointer: coarse\) \{[\s\S]*?\.tg-remove-link[\s\S]*?44px/);

    // UI-09: All 8 reported hover selectors guarded for fine pointers only.
    expect(isGuardedByFinePointerHover(layoutCss, ".tg-advanced-toggle:hover")).toBe(true);
    expect(isGuardedByFinePointerHover(layoutCss, ".tg-btn-quiet:hover:not(:disabled)")).toBe(true);
    expect(isGuardedByFinePointerHover(layoutCss, ".tg-icon-btn:hover:not(:disabled)")).toBe(true);
    expect(isGuardedByFinePointerHover(layoutCss, ".tg-pw-toggle:hover")).toBe(true);
    expect(isGuardedByFinePointerHover(discoveryCss, ".tg-back-link:hover")).toBe(true);
    expect(isGuardedByFinePointerHover(genieCss, ".tg-activity-toggle:hover")).toBe(true);
    expect(isGuardedByFinePointerHover(commerceCss, ".tg-remove-link:hover:not(:disabled)")).toBe(true);
    expect(isGuardedByFinePointerHover(authCss, ".tg-opt-toggle:hover")).toBe(true);

    // UI-12: Expanded reduced-motion transform overrides.
    const rmBlock = baseCss.match(/@media \(prefers-reduced-motion: reduce\) \{[\s\S]*?\n\}/)?.[0] ?? "";
    for (const sel of [
      ".tg-order-card:hover",
      ".tg-order-card:active",
      ".tg-diet-card:active",
      ".tg-allergen-chip:active",
      ".tg-f-chip:active",
      ".tg-q-pill:active",
      ".tg-pref-pill:active",
      ".tg-mob-link:active",
      ".tg-qty-ctrl button:active",
    ]) {
      expect(rmBlock).toContain(sel);
    }
  });
});
