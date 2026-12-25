import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, describe, expect, it, vi } from "vitest";
import { AppRoutes } from "../App";
import type {
  CartResponse,
  OrderDetailResponse,
  OrderOut,
  OrderPreviewResponse,
  UserOut,
} from "../api/types";
import { AuthProvider } from "../state/AuthContext";
import { ToastProvider } from "../state/ToastContext";
import { setStoredSession } from "../state/tokenStorage";

const USER: UserOut = {
  id: "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb",
  username: "checkout_diner",
  profile: {
    diet: "veg",
    allergens: [],
    city: "Bengaluru",
    budget: 2500,
    lat: null,
    lng: null,
  },
};

const FP = "a".repeat(64);
const CONF_ID = "c9f01234-5678-4abc-9def-0123456789ab";
const ORDER_ID = "3d1b6c9d-321d-43ed-a1ce-01a4ad904bad";

function makeCart(subtotal: number, version = 1): CartResponse {
  return {
    restaurant: { id: "R001", name: "Chaat Hub 1", is_open: true },
    items: [
      {
        dish_id: "D0001",
        name: "Family Dosa Combo",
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

function makePreview(total: number, expiresOffsetMs = 300_000): OrderPreviewResponse {
  return {
    confirmation_id: CONF_ID,
    order_fingerprint: FP,
    consent_url: `/orders/confirm/${CONF_ID}`,
    expires_at: new Date(Date.now() + expiresOffsetMs).toISOString(),
    expires_in_seconds: Math.max(0, Math.round(expiresOffsetMs / 1000)),
    restaurant: { id: "R001", name: "Chaat Hub 1" },
    items: [{ dish_id: "D0001", name: "Family Dosa Combo", quantity: 1, unit_price: total }],
    total_amount: total,
    eta_minutes: 37,
    eta_source: "city_centroid",
    eta_is_estimated: true,
    requires_second_confirmation: total > 2000,
    cart_version: 1,
    warnings: [],
  };
}

const PLACED_ORDER: OrderOut = {
  id: ORDER_ID,
  status: "PLACED",
  restaurant_id: "R001",
  total_amount: 2000,
  eta_minutes: 37,
  eta_source: "city_centroid",
  eta_is_estimated: true,
  placed_at: "2026-12-25T12:00:00Z",
};

const PLACED_DETAIL: OrderDetailResponse = {
  order: PLACED_ORDER,
  events: [{ from_status: null, to_status: "PLACED", occurred_at: "2026-12-25T12:00:00Z" }],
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

describe("Checkout preview, explicit consent, ₹2,000 threshold, and orders", () => {
  afterEach(() => {
    vi.restoreAllMocks();
    vi.useRealTimers();
  });

  it("handles exact ₹2,000 threshold with single consent step, no auto-consent, and verified order placement", async () => {
    setStoredSession("tok-2000", 3600);
    const consentSteps: number[] = [];
    let placeCalls = 0;

    vi.spyOn(globalThis, "fetch").mockImplementation(async (input, init) => {
      const url = String(input);
      const method = init?.method ?? "GET";
      if (url.endsWith("/api/me")) {
        return new Response(JSON.stringify(USER), { status: 200, headers: { "Content-Type": "application/json" } });
      }
      if (url.endsWith("/api/cart") && method === "GET") {
        return new Response(JSON.stringify(placeCalls > 0 ? { restaurant: null, items: [], subtotal: 0, warnings: [], version: 2 } : makeCart(2000)), {
          status: 200,
          headers: { "Content-Type": "application/json" },
        });
      }
      if (url.endsWith("/api/orders/preview") && method === "POST") {
        return new Response(JSON.stringify(makePreview(2000)), { status: 200, headers: { "Content-Type": "application/json" } });
      }
      if (url.includes("/consent") && method === "POST") {
        const body = JSON.parse(String(init?.body));
        consentSteps.push(body.step);
        expect(body.order_fingerprint).toBe(FP);
        expect(body.total_amount).toBe(2000);
        return new Response(
          JSON.stringify({ confirmation_id: CONF_ID, step: 1, consented: true, requires_second_confirmation: false, ready_to_place: true }),
          { status: 200, headers: { "Content-Type": "application/json" } },
        );
      }
      if (url.endsWith("/api/orders") && method === "POST") {
        placeCalls += 1;
        expect(JSON.parse(String(init?.body))).toEqual({ confirmation_id: CONF_ID });
        return new Response(JSON.stringify({ order: PLACED_ORDER }), { status: 201, headers: { "Content-Type": "application/json" } });
      }
      if (url.endsWith(`/api/orders/${ORDER_ID}`)) {
        return new Response(JSON.stringify(PLACED_DETAIL), { status: 200, headers: { "Content-Type": "application/json" } });
      }
      return new Response(null, { status: 404 });
    });

    renderAt("/basket");
    fireEvent.click((await screen.findAllByRole("button", { name: "Review order" }))[0]);
    expect(await screen.findByRole("heading", { name: "Review & approve your order" })).toBeInTheDocument();

    // Preview alone never consents or places.
    expect(consentSteps).toEqual([]);
    expect(placeCalls).toBe(0);
    expect(screen.queryByRole("button", { name: /place order/i })).not.toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: /Approve order \(₹2,000\)/i }));
    expect(await screen.findByRole("button", { name: /Place order \(₹2,000\)/i })).toBeInTheDocument();
    expect(consentSteps).toEqual([1]);
    expect(placeCalls).toBe(0);

    fireEvent.click(screen.getByRole("button", { name: /Place order \(₹2,000\)/i }));
    expect(await screen.findByText(/Order placed!/i)).toBeInTheDocument();
    expect(placeCalls).toBe(1);
  });

  it("requires separate second explicit consent for totals above ₹2,000", async () => {
    setStoredSession("tok-2001", 3600);
    const consentSteps: number[] = [];

    vi.spyOn(globalThis, "fetch").mockImplementation(async (input, init) => {
      const url = String(input);
      const method = init?.method ?? "GET";
      if (url.endsWith("/api/me")) {
        return new Response(JSON.stringify(USER), { status: 200, headers: { "Content-Type": "application/json" } });
      }
      if (url.endsWith("/api/cart") && method === "GET") {
        return new Response(JSON.stringify(makeCart(2001)), { status: 200, headers: { "Content-Type": "application/json" } });
      }
      if (url.endsWith("/api/orders/preview") && method === "POST") {
        return new Response(JSON.stringify(makePreview(2001)), { status: 200, headers: { "Content-Type": "application/json" } });
      }
      if (url.includes("/consent") && method === "POST") {
        const body = JSON.parse(String(init?.body));
        consentSteps.push(body.step);
        return new Response(
          JSON.stringify({
            confirmation_id: CONF_ID,
            step: body.step,
            consented: true,
            requires_second_confirmation: true,
            ready_to_place: body.step === 2,
          }),
          { status: 200, headers: { "Content-Type": "application/json" } },
        );
      }
      return new Response(null, { status: 404 });
    });

    renderAt("/basket");
    fireEvent.click((await screen.findAllByRole("button", { name: "Review order" }))[0]);
    fireEvent.click(await screen.findByRole("button", { name: /Approve order \(₹2,001\)/i }));

    expect(await screen.findByRole("region", { name: "Second confirmation required" })).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /place order/i })).not.toBeInTheDocument();
    expect(consentSteps).toEqual([1]);

    fireEvent.click(screen.getByRole("button", { name: /Confirm ₹2,001 & continue/i }));
    expect(await screen.findByRole("button", { name: /Place order \(₹2,001\)/i })).toBeInTheDocument();
    expect(consentSteps).toEqual([1, 2]);
  });

  it("blocks expired previews and handles ambiguous placement outcome without retrying", async () => {
    setStoredSession("tok-ambig", 3600);
    let placeCalls = 0;

    vi.spyOn(globalThis, "fetch").mockImplementation(async (input, init) => {
      const url = String(input);
      const method = init?.method ?? "GET";
      if (url.endsWith("/api/me")) {
        return new Response(JSON.stringify(USER), { status: 200, headers: { "Content-Type": "application/json" } });
      }
      if (url.endsWith("/api/cart") && method === "GET") {
        return new Response(JSON.stringify(makeCart(500)), { status: 200, headers: { "Content-Type": "application/json" } });
      }
      if (url.endsWith("/api/orders/preview") && method === "POST") {
        return new Response(JSON.stringify(makePreview(500)), { status: 200, headers: { "Content-Type": "application/json" } });
      }
      if (url.includes("/consent") && method === "POST") {
        return new Response(
          JSON.stringify({ confirmation_id: CONF_ID, step: 1, consented: true, requires_second_confirmation: false, ready_to_place: true }),
          { status: 200, headers: { "Content-Type": "application/json" } },
        );
      }
      if (url.endsWith("/api/orders") && method === "POST") {
        placeCalls += 1;
        throw new TypeError("Connection lost");
      }
      return new Response(null, { status: 404 });
    });

    renderAt("/basket");
    fireEvent.click((await screen.findAllByRole("button", { name: "Review order" }))[0]);
    fireEvent.click(await screen.findByRole("button", { name: /Approve order \(₹500\)/i }));
    fireEvent.click(await screen.findByRole("button", { name: /Place order \(₹500\)/i }));

    expect(await screen.findByText(/Outcome could not be confirmed/i)).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "Check order history" })).toHaveAttribute("href", "/orders");
    expect(screen.getByRole("button", { name: /Place order \(₹500\)/i })).toBeDisabled();
    expect(placeCalls).toBe(1);
  });

  it("shows honest session-only fallback on direct reload of /orders/confirm/:id", async () => {
    setStoredSession("tok-reload", 3600);
    vi.spyOn(globalThis, "fetch").mockImplementation(async (input) => {
      const url = String(input);
      if (url.endsWith("/api/me")) {
        return new Response(JSON.stringify(USER), { status: 200, headers: { "Content-Type": "application/json" } });
      }
      return new Response(JSON.stringify(makeCart(500)), { status: 200, headers: { "Content-Type": "application/json" } });
    });

    renderAt(`/orders/confirm/${CONF_ID}`);
    expect(await screen.findByText("No active order review found")).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "Back to basket" })).toHaveAttribute("href", "/basket");
  });

  it("blocks actions on an already expired preview", async () => {
    setStoredSession("tok-exp", 3600);
    vi.spyOn(globalThis, "fetch").mockImplementation(async (input, init) => {
      const url = String(input);
      const method = init?.method ?? "GET";
      if (url.endsWith("/api/me")) {
        return new Response(JSON.stringify(USER), { status: 200, headers: { "Content-Type": "application/json" } });
      }
      if (url.endsWith("/api/cart") && method === "GET") {
        return new Response(JSON.stringify(makeCart(500)), { status: 200, headers: { "Content-Type": "application/json" } });
      }
      if (url.endsWith("/api/orders/preview") && method === "POST") {
        return new Response(JSON.stringify(makePreview(500, -10_000)), { status: 200, headers: { "Content-Type": "application/json" } });
      }
      return new Response(null, { status: 404 });
    });

    renderAt("/basket");
    fireEvent.click((await screen.findAllByRole("button", { name: "Review order" }))[0]);
    expect(await screen.findByText("Review expired")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: /Approve order/i })).toBeDisabled();
  });

  it("renders order history, detail timeline, eligible cancellation, and stops polling on terminal status", async () => {
    setStoredSession("tok-orders", 3600);
    let currentDetail: OrderDetailResponse = PLACED_DETAIL;
    let cancelReasonSeen: string | undefined;

    vi.spyOn(globalThis, "fetch").mockImplementation(async (input, init) => {
      const url = String(input);
      const method = init?.method ?? "GET";
      if (url.endsWith("/api/me")) {
        return new Response(JSON.stringify(USER), { status: 200, headers: { "Content-Type": "application/json" } });
      }
      if (url.endsWith("/api/cart")) {
        return new Response(JSON.stringify({ restaurant: null, items: [], subtotal: 0, warnings: [], version: 0 }), {
          status: 200,
          headers: { "Content-Type": "application/json" },
        });
      }
      if (url.endsWith("/api/orders") && method === "GET") {
        return new Response(JSON.stringify({ orders: [currentDetail.order] }), {
          status: 200,
          headers: { "Content-Type": "application/json" },
        });
      }
      if (url.endsWith(`/api/orders/${ORDER_ID}/cancel`) && method === "POST") {
        const body = JSON.parse(String(init?.body ?? "{}"));
        cancelReasonSeen = body.reason;
        currentDetail = {
          order: { ...PLACED_ORDER, status: "CANCELLED" },
          events: [
            ...PLACED_DETAIL.events,
            { from_status: "PLACED", to_status: "CANCELLED", occurred_at: "2026-12-25T12:05:00Z" },
          ],
        };
        return new Response(JSON.stringify({ order: currentDetail.order }), {
          status: 200,
          headers: { "Content-Type": "application/json" },
        });
      }
      if (url.endsWith(`/api/orders/${ORDER_ID}`)) {
        return new Response(JSON.stringify(currentDetail), {
          status: 200,
          headers: { "Content-Type": "application/json" },
        });
      }
      return new Response(null, { status: 404 });
    });

    renderAt("/orders");
    expect(await screen.findByText(`Order #${ORDER_ID.slice(0, 8)}`)).toBeInTheDocument();
    fireEvent.click(screen.getByRole("link", { name: new RegExp(ORDER_ID.slice(0, 8)) }));

    expect(await screen.findByRole("region", { name: "Order status timeline" })).toHaveTextContent("Order placed");
    fireEvent.click(screen.getByRole("button", { name: "Cancel order" }));
    expect(await screen.findByRole("dialog", { name: "Cancel this order?" })).toBeInTheDocument();
    fireEvent.change(screen.getByLabelText("Reason (optional)"), { target: { value: "Plans changed" } });
    fireEvent.click(screen.getByRole("button", { name: "Confirm cancellation" }));

    await waitFor(() => {
      expect(cancelReasonSeen).toBe("Plans changed");
    });
    expect(await screen.findByRole("region", { name: "Order status timeline" })).toHaveTextContent("Cancelled");
    expect(screen.queryByRole("button", { name: "Cancel order" })).not.toBeInTheDocument();
  });

  it("hides cancel button for non-cancellable orders (PREPARING) and cleans up polling timer on unmount", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    setStoredSession("tok-poll", 3600);
    let detailCalls = 0;

    vi.spyOn(globalThis, "fetch").mockImplementation(async (input) => {
      const url = String(input);
      if (url.endsWith("/api/me")) {
        return new Response(JSON.stringify(USER), { status: 200, headers: { "Content-Type": "application/json" } });
      }
      if (url.endsWith("/api/cart")) {
        return new Response(JSON.stringify({ restaurant: null, items: [], subtotal: 0, warnings: [], version: 0 }), {
          status: 200,
          headers: { "Content-Type": "application/json" },
        });
      }
      if (url.endsWith(`/api/orders/${ORDER_ID}`)) {
        detailCalls += 1;
        return new Response(
          JSON.stringify({
            order: { ...PLACED_ORDER, status: "PREPARING" },
            events: [
              ...PLACED_DETAIL.events,
              { from_status: "PLACED", to_status: "PREPARING", occurred_at: "2026-12-25T12:10:00Z" },
            ],
          }),
          { status: 200, headers: { "Content-Type": "application/json" } },
        );
      }
      return new Response(null, { status: 404 });
    });

    const view = renderAt(`/orders/${ORDER_ID}`);
    await waitFor(() =>
      expect(screen.getByRole("region", { name: "Order status timeline" })).toHaveTextContent(
        "Being prepared",
      ),
    );
    expect(screen.queryByRole("button", { name: "Cancel order" })).not.toBeInTheDocument();

    const callsBeforePoll = detailCalls;
    await act(async () => {
      vi.advanceTimersByTime(15_500);
      await Promise.resolve();
    });
    expect(detailCalls).toBe(callsBeforePoll + 1);

    view.unmount();
    const callsAfterUnmount = detailCalls;
    await act(async () => {
      vi.advanceTimersByTime(30_000);
      await Promise.resolve();
    });
    expect(detailCalls).toBe(callsAfterUnmount);
  });
});
