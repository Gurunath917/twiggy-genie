import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { MemoryRouter, useLocation } from "react-router-dom";
import { afterEach, describe, expect, it, vi } from "vitest";
import { AppRoutes } from "../App";
import { streamChatTurn, type GenieSseEvent, type McpPreviewResult } from "../api/chat";
import type { CartResponse, OrderOut, OrderPreviewResponse, UserOut } from "../api/types";
import { AuthProvider, useAuth } from "../state/AuthContext";
import { ToastProvider } from "../state/ToastContext";
import { setStoredSession } from "../state/tokenStorage";

const USER_A: UserOut = {
  id: "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa",
  username: "hard_genie_a",
  profile: { diet: "veg", allergens: ["peanut"], city: "Bengaluru", budget: 500, lat: null, lng: null },
};

const USER_B: UserOut = {
  id: "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb",
  username: "hard_genie_b",
  profile: { diet: "nonveg", allergens: [], city: "Delhi", budget: 900, lat: null, lng: null },
};

const ORDER_A = "11111111-1111-4111-8111-111111111111";
const ORDER_B = "22222222-2222-4222-8222-222222222222";
const CONF_MCP = "33333333-3333-4333-8333-333333333333";
const CONF_REST = "44444444-4444-4444-8444-444444444444";
const FP_A = "a".repeat(64);
const FP_B = "b".repeat(64);

const EMPTY_CART: CartResponse = {
  restaurant: null,
  items: [],
  subtotal: 0,
  warnings: [],
  version: 0,
};

function makeCart(version: number, subtotal = 343, qty = 1): CartResponse {
  return {
    restaurant: { id: "R001", name: "Spice Garden", is_open: true },
    items: [
      {
        dish_id: "D0001",
        name: "Masala Dosa",
        quantity: qty,
        unit_price: Math.round(subtotal / qty),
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

function makeMcpPreview(total = 343, expiresOffsetMs = 300_000): McpPreviewResult {
  return {
    confirmation_id: CONF_MCP,
    order_fingerprint: FP_A,
    consent_url: `/orders/confirm/${CONF_MCP}`,
    expires_at: new Date(Date.now() + expiresOffsetMs).toISOString(),
    expires_in_seconds: Math.round(expiresOffsetMs / 1000),
    total_amount: total,
    eta_minutes: 30,
    eta_source: "city_centroid",
    eta_is_estimated: true,
    items: [{ dish_id: "D0001", quantity: 1, unit_price: total }],
    requires_second_confirmation: total > 2000,
    warnings: [],
  };
}

function makeRestPreview(total = 686, cartVersion = 2, qty = 2): OrderPreviewResponse {
  return {
    confirmation_id: CONF_REST,
    order_fingerprint: FP_B,
    consent_url: `/orders/confirm/${CONF_REST}`,
    expires_at: new Date(Date.now() + 300_000).toISOString(),
    expires_in_seconds: 300,
    restaurant: { id: "R001", name: "Spice Garden" },
    items: [{ dish_id: "D0001", name: "Masala Dosa", quantity: qty, unit_price: Math.round(total / qty) }],
    total_amount: total,
    eta_minutes: 30,
    eta_source: "city_centroid",
    eta_is_estimated: true,
    requires_second_confirmation: total > 2000,
    cart_version: cartVersion,
    warnings: [],
  };
}

function makeOrder(id: string, status: OrderOut["status"]): OrderOut {
  return {
    id,
    status,
    restaurant_id: "R001",
    total_amount: 343,
    eta_minutes: 28,
    eta_source: "city_centroid",
    eta_is_estimated: true,
    placed_at: "2026-12-25T12:00:00Z",
  };
}

function sseBytes(events: Array<{ event: string; data: unknown }>): Uint8Array {
  return new TextEncoder().encode(
    events
      .map((e) => `event: ${e.event}\ndata: ${typeof e.data === "string" ? e.data : JSON.stringify(e.data)}\n\n`)
      .join(""),
  );
}

function makeSseResponse(events: Array<{ event: string; data: unknown }>): Response {
  const stream = new ReadableStream<Uint8Array>({
    start(controller) {
      controller.enqueue(sseBytes(events));
      controller.close();
    },
  });
  return new Response(stream, {
    status: 200,
    headers: { "Content-Type": "text/event-stream" },
  });
}

function jsonResponse(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

function LocationProbe() {
  const loc = useLocation();
  return (
    <div data-testid="loc-probe">
      {`${loc.pathname}${loc.search}|${JSON.stringify(loc.state ?? null)}`}
    </div>
  );
}

function SwitchControl({ onDone }: { onDone: () => void }) {
  const { login } = useAuth();
  return (
    <button
      type="button"
      onClick={() => {
        void login({ username: "hard_genie_b", password: "synthetic-password" }).then(onDone);
      }}
    >
      SwitchToUserB
    </button>
  );
}

function renderApp(initialPath: string, authed = true, extra?: React.ReactNode) {
  if (authed) {
    setStoredSession("tok-hard-a", 3600);
  }
  return render(
    <ToastProvider>
      <AuthProvider>
        <MemoryRouter initialEntries={[initialPath]}>
          <AppRoutes />
          <LocationProbe />
          {extra}
        </MemoryRouter>
      </AuthProvider>
    </ToastProvider>,
  );
}

afterEach(() => {
  vi.restoreAllMocks();
});

describe("M7.4A targeted Genie integration hardening", () => {
  it("ignores post-terminal events and rejects valid done after malformed terminal done", async () => {
    setStoredSession("tok-stream", 3600);
    const seen: GenieSseEvent[] = [];
    vi.spyOn(globalThis, "fetch").mockResolvedValueOnce(
      makeSseResponse([
        { event: "message_delta", data: { text: "Hello" } },
        { event: "done", data: { turn_id: "t1", tool_calls: 0, outcome: "final_answer", response_mode: "general" } },
        // Everything after first valid `done` must be dropped.
        { event: "cart_updated", data: makeCart(9, 999) },
        { event: "order_updated", data: makeOrder(ORDER_A, "PLACED") },
        { event: "message_delta", data: { text: "GHOST" } },
        { event: "done", data: { turn_id: "t2", tool_calls: 1, outcome: "final_answer", response_mode: "verified_mutation" } },
      ]),
    );

    const res1 = await streamChatTurn("Hi", {
      signal: new AbortController().signal,
      onEvent: (ev) => seen.push(ev),
    });
    expect(res1.sawDone).toBe(true);
    expect(res1.sawPostTerminalEvent).toBe(true);
    expect(seen.map((e) => e.type)).toEqual(["message_delta", "done"]);

    // Malformed `done` followed by valid `done` must NOT establish completion.
    const seen2: GenieSseEvent[] = [];
    vi.spyOn(globalThis, "fetch").mockResolvedValueOnce(
      makeSseResponse([
        { event: "done", data: "{broken" },
        { event: "done", data: { turn_id: "t3", tool_calls: 0, outcome: "final_answer", response_mode: "general" } },
      ]),
    );
    const res2 = await streamChatTurn("Hi again", {
      signal: new AbortController().signal,
      onEvent: (ev) => seen2.push(ev),
    });
    expect(res2.sawDone).toBe(false);
    expect(res2.sawMalformedTerminal).toBe(true);
    expect(seen2).toEqual([]);
  });

  it("treats Stop before any tool_call as uncertain, reconciles cart, and keeps manual writes locked while reconciliation fails", async () => {
    let cartGetCalls = 0;
    let failNextCartGet = true;
    let patchCartCalls = 0;
    vi.spyOn(globalThis, "fetch").mockImplementation(async (input, init) => {
      const url = String(input);
      if (url.endsWith("/api/me")) return jsonResponse(USER_A);
      if (url.endsWith("/api/cart") && (init?.method ?? "GET") === "GET") {
        cartGetCalls += 1;
        if (cartGetCalls === 1) return jsonResponse(makeCart(1, 343));
        if (failNextCartGet) {
          return jsonResponse({ error: { code: "DATABASE_UNAVAILABLE", message: "Down" } }, 503);
        }
        return jsonResponse(makeCart(2, 686, 2));
      }
      if (url.includes("/api/cart/items")) {
        patchCartCalls += 1;
        return jsonResponse(makeCart(3, 686, 2));
      }
      if (url.endsWith("/api/chat")) {
        // Never emits tool_call before user presses Stop.
        return new Response(new ReadableStream<Uint8Array>({ start() {} }), {
          status: 200,
          headers: { "Content-Type": "text/event-stream" },
        });
      }
      return jsonResponse({});
    });

    renderApp("/genie");
    const composer = await screen.findByLabelText("Ask Genie about food, menus, your basket, or orders");
    fireEvent.change(composer, { target: { value: "Maybe add something" } });
    fireEvent.click(screen.getByRole("button", { name: "Send message" }));
    fireEvent.click(await screen.findByRole("button", { name: "Stop response" }));

    expect(
      await screen.findByText(/couldn't confirm whether the action finished/i),
    ).toBeInTheDocument();
    expect(
      screen.getByText(/refresh may not show an action that is still processing/i),
    ).toBeInTheDocument();
    await waitFor(() => expect(cartGetCalls).toBe(2));

    // While reconciliation failed, navigate to /basket and confirm manual edits stay locked.
    fireEvent.click(within(screen.getByRole("banner")).getByRole("link", { name: /Basket/i }));
    expect(await screen.findByText(/Genie is currently working|Refresh your basket/i)).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Increase quantity of Masala Dosa" })).toBeDisabled();
    expect(patchCartCalls).toBe(0);

    // Once authoritative GET /api/cart succeeds, manual controls unlock cleanly.
    failNextCartGet = false;
    fireEvent.click(within(screen.getByRole("navigation", { name: "Primary" })).getByRole("link", { name: "Ask Genie" }));
    fireEvent.click(await screen.findByRole("button", { name: "Refresh basket" }));
    await waitFor(() => expect(cartGetCalls).toBe(3));
    fireEvent.click(within(screen.getByRole("banner")).getByRole("link", { name: /Basket/i }));
    await waitFor(() =>
      expect(screen.getByRole("button", { name: "Increase quantity of Masala Dosa" })).not.toBeDisabled(),
    );
  });

  it("rejects conflicting equal-version SSE cart_updated and reconciles with GET /api/cart", async () => {
    let cartGetCalls = 0;
    vi.spyOn(globalThis, "fetch").mockImplementation(async (input) => {
      const url = String(input);
      if (url.endsWith("/api/me")) return jsonResponse(USER_A);
      if (url.endsWith("/api/cart")) {
        cartGetCalls += 1;
        return jsonResponse(makeCart(3, 343));
      }
      if (url.endsWith("/api/chat")) {
        return makeSseResponse([
          // Same version=3, conflicting subtotal=999 must be rejected!
          { event: "cart_updated", data: makeCart(3, 999) },
          {
            event: "done",
            data: { turn_id: "t-eq", tool_calls: 1, outcome: "final_answer", response_mode: "verified_mutation" },
          },
        ]);
      }
      return jsonResponse({});
    });

    renderApp("/genie");
    const composer = await screen.findByLabelText("Ask Genie about food, menus, your basket, or orders");
    fireEvent.change(composer, { target: { value: "View cart" } });
    fireEvent.click(screen.getByRole("button", { name: "Send message" }));

    expect(await screen.findByText("Unconfirmed action")).toBeInTheDocument();
    expect(screen.queryByText("₹999")).not.toBeInTheDocument();
    await waitFor(() => expect(cartGetCalls).toBeGreaterThanOrEqual(2));
  });

  it("blocks Genie handoff double-clicks, flags expired/changed previews, and shows total-change notice before consent", async () => {
    let restPreviewCalls = 0;
    let currentCart = makeCart(1, 343, 1);
    let restPreviewVersion = 2;
    vi.spyOn(globalThis, "fetch").mockImplementation(async (input, init) => {
      const url = String(input);
      if (url.endsWith("/api/me")) return jsonResponse(USER_A);
      if (url.endsWith("/api/cart")) return jsonResponse(currentCart);
      if (url.endsWith("/api/orders/preview") && init?.method === "POST") {
        restPreviewCalls += 1;
        return jsonResponse(makeRestPreview(686, restPreviewVersion, 2));
      }
      if (url.endsWith("/api/chat")) {
        return makeSseResponse([
          { event: "confirmation_created", data: makeMcpPreview(343, -5_000) },
          // Simulate cart changing after the MCP preview was created.
          { event: "cart_updated", data: makeCart(2, 686, 2) },
          {
            event: "done",
            data: { turn_id: "t-exp", tool_calls: 1, outcome: "final_answer", response_mode: "verified_mutation" },
          },
        ]);
      }
      return jsonResponse({});
    });

    renderApp("/genie");
    const composer = await screen.findByLabelText("Ask Genie about food, menus, your basket, or orders");
    fireEvent.change(composer, { target: { value: "Preview" } });
    fireEvent.click(screen.getByRole("button", { name: "Send message" }));

    const card = await screen.findByRole("region", { name: "Order review ready" });
    expect(within(card).getByText("Preview expired")).toBeInTheDocument();
    const freshBtn = within(card).getByRole("button", { name: "Generate fresh order review" });

    // Cart now holds v2 (₹686); rapid double-click must create strictly ONE fresh REST preview.
    currentCart = makeCart(2, 686, 2);
    fireEvent.click(freshBtn);
    fireEvent.click(freshBtn);

    expect(await screen.findByRole("heading", { name: "Review & approve your order" })).toBeInTheDocument();
    expect(restPreviewCalls).toBe(1);
    expect(within(screen.getByRole("main")).getByText(/Total changed from ₹343 to ₹686/i)).toBeInTheDocument();
    expect(screen.getByRole("heading", { name: /Step 1: Approve order details/i })).toBeInTheDocument();

    // Prevent unused warning
    expect(restPreviewVersion).toBe(2);
  });

  it("attributes order_updated strictly by matching order_id and status, keeping ambiguous/mismatched updates neutral", async () => {
    vi.spyOn(globalThis, "fetch").mockImplementation(async (input) => {
      const url = String(input);
      if (url.endsWith("/api/me")) return jsonResponse(USER_A);
      if (url.endsWith("/api/cart")) return jsonResponse(EMPTY_CART);
      if (url.endsWith("/api/chat")) {
        return makeSseResponse([
          // place_order succeeded for ORDER_A, then order_updated arrives for ORDER_B -> must stay neutral!
          {
            event: "tool_result",
            data: { tool: "place_order", ok: true, status: "ok", summary: { order_id: ORDER_A, status: "PLACED" } },
          },
          { event: "order_updated", data: makeOrder(ORDER_B, "PLACED") },
          // Ambiguous: both place_order and cancel_order succeeded for ORDER_A in one turn -> neutral!
          {
            event: "tool_result",
            data: { tool: "cancel_order", ok: true, status: "ok", summary: { order_id: ORDER_A, status: "CANCELLED" } },
          },
          { event: "order_updated", data: makeOrder(ORDER_A, "CANCELLED") },
          {
            event: "done",
            data: { turn_id: "t-ord-attr", tool_calls: 2, outcome: "final_answer", response_mode: "verified_mutation" },
          },
        ]);
      }
      return jsonResponse({});
    });

    renderApp("/genie");
    const composer = await screen.findByLabelText("Ask Genie about food, menus, your basket, or orders");
    fireEvent.change(composer, { target: { value: "Check orders" } });
    fireEvent.click(screen.getByRole("button", { name: "Send message" }));

    const neutralHeadings = await screen.findAllByText("Order status updated");
    expect(neutralHeadings).toHaveLength(2);
    expect(screen.queryByText("Order confirmed")).not.toBeInTheDocument();
    expect(screen.queryByText("Order cancelled")).not.toBeInTheDocument();
  });

  it("keeps homepage craving out of URL/history/login redirects and ignores stale legacy ?q=", async () => {
    let chatCalls = 0;
    vi.spyOn(globalThis, "fetch").mockImplementation(async (input) => {
      const url = String(input);
      if (url.endsWith("/api/auth/login")) {
        return jsonResponse({ token: "tok-after-login", token_type: "bearer", expires_in: 3600 });
      }
      if (url.endsWith("/api/me")) return jsonResponse(USER_A);
      if (url.endsWith("/api/cart")) return jsonResponse(EMPTY_CART);
      if (url.endsWith("/api/chat")) {
        chatCalls += 1;
        return makeSseResponse([]);
      }
      return jsonResponse({});
    });

    // Signed-out Ask Genie flow must not leak craving text into URL or login redirect state.
    renderApp("/", false);
    const input = await screen.findByLabelText("Describe what you feel like eating");
    fireEvent.change(input, { target: { value: "Low spice Jain khichdi" } });
    fireEvent.click(screen.getByRole("button", { name: "Ask Genie" }));

    expect(await screen.findByRole("heading", { name: "Welcome back to your table." })).toBeInTheDocument();
    const locText = screen.getByTestId("loc-probe").textContent ?? "";
    expect(locText).not.toContain("khichdi");
    expect(locText).not.toContain("?q=");

    fireEvent.change(screen.getByLabelText("Username"), { target: { value: "hard_genie_a" } });
    fireEvent.change(screen.getByLabelText("Password"), { target: { value: "synthetic-password" } });
    fireEvent.click(screen.getByRole("button", { name: "Sign in" }));

    const composer = (await screen.findByLabelText(
      "Ask Genie about food, menus, your basket, or orders",
    )) as HTMLTextAreaElement;
    await waitFor(() => expect(composer.value).toBe("Low spice Jain khichdi"));
    expect(chatCalls).toBe(0);
    expect(localStorage.length).toBe(0);
    expect(screen.getByTestId("loc-probe").textContent).toMatch(/^\/genie\|/);
  });

  it("drops stale legacy ?q= parameter without placing it into composer or calling chat", async () => {
    let chatCalls = 0;
    vi.spyOn(globalThis, "fetch").mockImplementation(async (input) => {
      const url = String(input);
      if (url.endsWith("/api/me")) return jsonResponse(USER_A);
      if (url.endsWith("/api/cart")) return jsonResponse(EMPTY_CART);
      if (url.endsWith("/api/chat")) {
        chatCalls += 1;
        return makeSseResponse([]);
      }
      return jsonResponse({});
    });

    renderApp("/genie?q=injected-url-craving");
    const composer = (await screen.findByLabelText(
      "Ask Genie about food, menus, your basket, or orders",
    )) as HTMLTextAreaElement;
    expect(composer.value).toBe("");
    await waitFor(() => expect(screen.getByTestId("loc-probe").textContent).not.toContain("?q="));
    expect(chatCalls).toBe(0);
  });

  it("prevents stale reconciliation GET /api/cart from overwriting a newly switched user's cart", async () => {
    let resolveOldCartGet!: (res: Response) => void;
    let meUser = USER_A;
    let cartGetCount = 0;

    vi.spyOn(globalThis, "fetch").mockImplementation(async (input) => {
      const url = String(input);
      if (url.endsWith("/api/auth/login")) {
        meUser = USER_B;
        return jsonResponse({ token: "tok-b", token_type: "bearer", expires_in: 3600 });
      }
      if (url.endsWith("/api/me")) return jsonResponse(meUser);
      if (url.endsWith("/api/cart")) {
        cartGetCount += 1;
        if (cartGetCount === 2) {
          // User A's reconciliation GET hangs until after switching to User B.
          return new Promise<Response>((resolve) => {
            resolveOldCartGet = resolve;
          });
        }
        return jsonResponse(EMPTY_CART);
      }
      if (url.endsWith("/api/chat")) {
        return new Response(new ReadableStream<Uint8Array>({ start() {} }), {
          status: 200,
          headers: { "Content-Type": "text/event-stream" },
        });
      }
      return jsonResponse({});
    });

    const onDone = vi.fn();
    renderApp("/genie", true, <SwitchControl onDone={onDone} />);
    const composer = await screen.findByLabelText("Ask Genie about food, menus, your basket, or orders");
    fireEvent.change(composer, { target: { value: "Trigger stop" } });
    fireEvent.click(screen.getByRole("button", { name: "Send message" }));
    fireEvent.click(await screen.findByRole("button", { name: "Stop response" }));
    await waitFor(() => expect(resolveOldCartGet).toBeDefined());

    fireEvent.click(screen.getByRole("button", { name: "SwitchToUserB" }));
    await waitFor(() => expect(onDone).toHaveBeenCalled());

    await act(async () => {
      resolveOldCartGet(jsonResponse(makeCart(7, 777)));
      await Promise.resolve();
    });

    expect(screen.queryByText("₹777")).not.toBeInTheDocument();
    expect(screen.queryByLabelText("1 items in basket")).not.toBeInTheDocument();
  });

  it("classifies verified pre-stream 404 NOT_FOUND and 405 METHOD_NOT_ALLOWED as normal errors without basket reconciliation", async () => {
    for (const [status, code] of [
      [404, "NOT_FOUND"],
      [405, "METHOD_NOT_ALLOWED"],
    ] as const) {
      let cartCalls = 0;
      vi.spyOn(globalThis, "fetch").mockImplementation(async (input) => {
        const url = String(input);
        if (url.endsWith("/api/me")) return jsonResponse(USER_A);
        if (url.endsWith("/api/cart")) {
          cartCalls += 1;
          return jsonResponse(EMPTY_CART);
        }
        if (url.endsWith("/api/chat")) {
          return jsonResponse(
            { error: { code, message: "Route error.", details: {} } },
            status,
          );
        }
        return jsonResponse({});
      });

      const { unmount } = renderApp("/genie");
      const composer = await screen.findByLabelText("Ask Genie about food, menus, your basket, or orders");
      await waitFor(() => expect(cartCalls).toBe(1));
      fireEvent.change(composer, { target: { value: "Vegetarian meals under ₹300." } });
      fireEvent.click(screen.getByRole("button", { name: "Send message" }));

      expect(await screen.findByText("Could not finish")).toBeInTheDocument();
      expect(screen.queryByText("Unconfirmed action")).not.toBeInTheDocument();
      expect(
        within(screen.getByRole("alert")).getByText(
          "Genie is temporarily unavailable. You can still browse kitchens and manage your basket.",
        ),
      ).toBeInTheDocument();
      expect(
        screen.queryByText(/couldn't confirm whether the action finished/i),
      ).not.toBeInTheDocument();
      // Must NOT issue extra GET /api/cart reconciliation after a verified route rejection.
      expect(cartCalls).toBe(1);

      unmount();
      vi.restoreAllMocks();
    }
  });

  it("keeps ambiguous 404/405 responses and unexpected 500/502/network errors conservatively uncertain", async () => {
    const cases: Array<() => Response | Promise<Response>> = [
      () =>
        jsonResponse(
          { error: { code: "INTERNAL_ERROR", message: "Unexpected 404.", details: {} } },
          404,
        ),
      () => new Response("Not Found", { status: 404, headers: { "Content-Type": "text/plain" } }),
      () =>
        jsonResponse(
          { error: { code: "UNEXPECTED_CODE", message: "Ambiguous 405.", details: {} } },
          405,
        ),
      () =>
        jsonResponse(
          { error: { code: "INTERNAL_ERROR", message: "Init error.", details: {} } },
          500,
        ),
      () =>
        jsonResponse(
          { error: { code: "BAD_GATEWAY", message: "Proxy error.", details: {} } },
          502,
        ),
    ];

    for (const makeChatResponse of cases) {
      vi.spyOn(globalThis, "fetch").mockImplementation(async (input) => {
        const url = String(input);
        if (url.endsWith("/api/me")) return jsonResponse(USER_A);
        if (url.endsWith("/api/cart")) return jsonResponse(EMPTY_CART);
        if (url.endsWith("/api/chat")) return makeChatResponse();
        return jsonResponse({});
      });

      const { unmount } = renderApp("/genie");
      const composer = await screen.findByLabelText("Ask Genie about food, menus, your basket, or orders");
      fireEvent.change(composer, { target: { value: "Vegetarian meals under ₹300." } });
      fireEvent.click(screen.getByRole("button", { name: "Send message" }));

      expect(await screen.findByText("Unconfirmed action")).toBeInTheDocument();
      expect(screen.queryByText("Could not finish")).not.toBeInTheDocument();

      unmount();
      vi.restoreAllMocks();
    }
  });
});
