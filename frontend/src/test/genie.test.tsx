import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, describe, expect, it, vi } from "vitest";
import { AppRoutes } from "../App";
import type { McpPreviewResult } from "../api/chat";
import type { CartResponse, OrderOut, OrderPreviewResponse, UserOut } from "../api/types";
import { AuthProvider, useAuth } from "../state/AuthContext";
import { ToastProvider } from "../state/ToastContext";
import { setStoredSession } from "../state/tokenStorage";

const USER_A: UserOut = {
  id: "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa",
  username: "genie_user_a",
  profile: {
    diet: "veg",
    allergens: ["peanut"],
    city: "Bengaluru",
    budget: 350,
    lat: null,
    lng: null,
  },
};

const USER_B: UserOut = {
  id: "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb",
  username: "genie_user_b",
  profile: {
    diet: "nonveg",
    allergens: [],
    city: "Mumbai",
    budget: 800,
    lat: null,
    lng: null,
  },
};

const CONF_MCP_ID = "11111111-1111-4111-8111-111111111111";
const CONF_REST_ID = "22222222-2222-4222-8222-222222222222";
const ORDER_ID = "33333333-3333-4333-8333-333333333333";
const FP_HEX = "a".repeat(64);
const FP_REST = "c".repeat(64);

const EMPTY_CART: CartResponse = {
  restaurant: null,
  items: [],
  subtotal: 0,
  warnings: [],
  version: 0,
};

function makeCart(version: number, subtotal = 343): CartResponse {
  return {
    restaurant: { id: "R001", name: "Spice Garden", is_open: true },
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

function makeMcpPreview(total = 2400): McpPreviewResult {
  return {
    confirmation_id: CONF_MCP_ID,
    order_fingerprint: FP_HEX,
    consent_url: `/orders/confirm/${CONF_MCP_ID}`,
    expires_at: new Date(Date.now() + 300_000).toISOString(),
    expires_in_seconds: 300,
    total_amount: total,
    eta_minutes: 32,
    eta_source: "city_centroid",
    eta_is_estimated: true,
    items: [{ dish_id: "D0001", quantity: 1, unit_price: total }],
    requires_second_confirmation: total > 2000,
    warnings:
      total > 350
        ? [{ code: "BUDGET_WARNING", message: `Cart subtotal (${total}) exceeds effective budget (350).` }]
        : [],
  };
}

function makeRestPreview(total = 2400, cartVersion = 3): OrderPreviewResponse {
  return {
    confirmation_id: CONF_REST_ID,
    order_fingerprint: FP_REST,
    consent_url: `/orders/confirm/${CONF_REST_ID}`,
    expires_at: new Date(Date.now() + 300_000).toISOString(),
    expires_in_seconds: 300,
    restaurant: { id: "R001", name: "Spice Garden" },
    items: [{ dish_id: "D0001", name: "Masala Dosa", quantity: 1, unit_price: total }],
    total_amount: total,
    eta_minutes: 32,
    eta_source: "city_centroid",
    eta_is_estimated: true,
    requires_second_confirmation: total > 2000,
    cart_version: cartVersion,
    warnings: [],
  };
}

const ORDER_SAMPLE: OrderOut = {
  id: ORDER_ID,
  status: "PREPARING",
  restaurant_id: "R001",
  total_amount: 343,
  eta_minutes: 25,
  eta_source: "user_coordinates",
  eta_is_estimated: false,
  placed_at: "2026-12-25T12:00:00Z",
};

function sseBytes(events: Array<{ event: string; data: unknown }>): Uint8Array {
  const text = events
    .map((e) => `event: ${e.event}\ndata: ${JSON.stringify(e.data)}\n\n`)
    .join("");
  return new TextEncoder().encode(text);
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

function renderWithAuth(initialPath: string, extra?: React.ReactNode) {
  setStoredSession("fake-jwt-token", 3600);
  return render(
    <ToastProvider>
      <AuthProvider>
        <MemoryRouter initialEntries={[initialPath]}>
          <AppRoutes />
          {extra}
        </MemoryRouter>
      </AuthProvider>
    </ToastProvider>,
  );
}

function TestControls({
  onSwitchToB,
  onLogout,
}: {
  onSwitchToB?: () => void;
  onLogout?: () => void;
}) {
  const { logout, login } = useAuth();
  return (
    <div>
      {onLogout && (
        <button
          type="button"
          onClick={() => {
            logout();
            onLogout();
          }}
        >
          TriggerLogout
        </button>
      )}
      {onSwitchToB && (
        <button
          type="button"
          onClick={() => {
            void login({ username: "genie_user_b", password: "synthetic-password" }).then(() =>
              onSwitchToB(),
            );
          }}
        >
          TriggerSwitchB
        </button>
      )}
    </div>
  );
}

afterEach(() => {
  vi.restoreAllMocks();
});

describe("M7.4 Live Genie Concierge integration", () => {
  it("renders welcome heading, 6 starters, and submits exact POST /api/chat payload with Bearer auth", async () => {
    const fetchSpy = vi.spyOn(globalThis, "fetch").mockImplementation(async (input, init) => {
      const url = String(input);
      if (url.endsWith("/api/me")) return jsonResponse(USER_A);
      if (url.endsWith("/api/cart")) return jsonResponse(EMPTY_CART);
      if (url.includes("/api/chat")) {
        expect(url).toBe("/api/chat");
        expect(url).not.toContain("fake-jwt-token");
        expect(init?.method).toBe("POST");
        const headers = new Headers(init?.headers);
        expect(headers.get("Authorization")).toBe("Bearer fake-jwt-token");
        expect(headers.get("Accept")).toBe("text/event-stream");
        expect(JSON.parse(String(init?.body))).toEqual({ message: "Spicy dinner." });
        return makeSseResponse([
          { event: "message_delta", data: { text: "Here are spicy vegetarian options." } },
          {
            event: "done",
            data: { turn_id: "t1", tool_calls: 0, outcome: "final_answer", response_mode: "general" },
          },
        ]);
      }
      return jsonResponse({});
    });

    renderWithAuth("/genie");
    expect(await screen.findByRole("heading", { name: "What are you craving today?" })).toBeInTheDocument();
    expect(screen.getByText("Spicy dinner.")).toBeInTheDocument();
    expect(screen.getByText("Vegetarian meals under ₹300.")).toBeInTheDocument();
    expect(screen.getByText("Jain-friendly lunch.")).toBeInTheDocument();
    expect(screen.getByText("Quick meals.")).toBeInTheDocument();
    expect(screen.getByText("Something sweet.")).toBeInTheDocument();
    expect(screen.getByText("Help me choose.")).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "Spicy dinner." }));
    expect(await screen.findByText("Here are spicy vegetarian options.")).toBeInTheDocument();
    expect(fetchSpy.mock.calls.filter(([u]) => String(u).includes("/api/chat"))).toHaveLength(1);
  });

  it("transfers homepage craving into composer without auto-submitting or replaying", async () => {
    const fetchSpy = vi.spyOn(globalThis, "fetch").mockImplementation(async (input) => {
      const url = String(input);
      if (url.endsWith("/api/me")) return jsonResponse(USER_A);
      if (url.endsWith("/api/cart")) return jsonResponse(EMPTY_CART);
      if (url.startsWith("/api/restaurants")) return jsonResponse({ restaurants: [] });
      return jsonResponse({});
    });

    renderWithAuth("/");
    const cravingInput = await screen.findByLabelText("Describe what you feel like eating");
    fireEvent.change(cravingInput, { target: { value: "Crispy masala dosa" } });
    fireEvent.click(screen.getByRole("button", { name: "Ask Genie" }));

    const composer = (await screen.findByLabelText(
      "Ask Genie about food, menus, your basket, or orders",
    )) as HTMLTextAreaElement;
    await waitFor(() => expect(composer.value).toBe("Crispy masala dosa"));
    expect(fetchSpy.mock.calls.filter(([u]) => String(u).includes("/api/chat"))).toHaveLength(0);
  });

  it("validates blank/length limits, respects IME composition, and prevents duplicate sends", async () => {
    let releaseStream!: () => void;
    let chatCalls = 0;
    vi.spyOn(globalThis, "fetch").mockImplementation(async (input) => {
      const url = String(input);
      if (url.endsWith("/api/me")) return jsonResponse(USER_A);
      if (url.endsWith("/api/cart")) return jsonResponse(EMPTY_CART);
      if (url.endsWith("/api/chat")) {
        chatCalls += 1;
        const stream = new ReadableStream<Uint8Array>({
          start(controller) {
            releaseStream = () => {
              controller.enqueue(
                sseBytes([
                  { event: "message_delta", data: { text: "Done replying." } },
                  {
                    event: "done",
                    data: { turn_id: "t1", tool_calls: 0, outcome: "final_answer", response_mode: "general" },
                  },
                ]),
              );
              controller.close();
            };
          },
        });
        return new Response(stream, {
          status: 200,
          headers: { "Content-Type": "text/event-stream" },
        });
      }
      return jsonResponse({});
    });

    renderWithAuth("/genie");
    const composer = await screen.findByLabelText("Ask Genie about food, menus, your basket, or orders");

    // Over-limit (> 2000 chars) shows alert and never calls POST /api/chat.
    fireEvent.change(composer, { target: { value: "a".repeat(2001) } });
    expect(screen.getByRole("alert")).toHaveTextContent(/2,000 characters/i);
    fireEvent.keyDown(composer, { key: "Enter" });
    expect(chatCalls).toBe(0);

    // IME composition Enter must not submit.
    fireEvent.change(composer, { target: { value: "Paneer tikka" } });
    fireEvent.keyDown(composer, { key: "Enter", isComposing: true });
    expect(chatCalls).toBe(0);

    // Shift+Enter does not submit.
    fireEvent.keyDown(composer, { key: "Enter", shiftKey: true });
    expect(chatCalls).toBe(0);

    // Rapid double submit sends strictly 1 request.
    fireEvent.keyDown(composer, { key: "Enter" });
    fireEvent.keyDown(composer, { key: "Enter" });
    expect(chatCalls).toBe(1);

    await act(async () => {
      releaseStream();
    });
    expect(await screen.findByText("Done replying.")).toBeInTheDocument();
  });

  it("renders tool activity safely, escapes HTML/links in prose, and shows verified kitchen summary", async () => {
    vi.spyOn(globalThis, "fetch").mockImplementation(async (input) => {
      const url = String(input);
      if (url.endsWith("/api/me")) return jsonResponse(USER_A);
      if (url.endsWith("/api/cart")) return jsonResponse(EMPTY_CART);
      if (url.endsWith("/api/chat")) {
        return makeSseResponse([
          { event: "tool_call", data: { tool: "get_menu", args: { restaurant_id: "R001", secret_arg: "hidden-val" } } },
          {
            event: "tool_result",
            data: {
              tool: "get_menu",
              ok: true,
              status: "ok",
              summary: { restaurant_id: "R001", is_open: true, count: 4, returned: 4, truncated: false },
            },
          },
          {
            event: "message_delta",
            data: { text: "Try <script>window.__xss=1</script> and [bad](javascript:alert(1))." },
          },
          {
            event: "done",
            data: { turn_id: "t2", tool_calls: 1, outcome: "final_answer", response_mode: "read_only" },
          },
        ]);
      }
      return jsonResponse({});
    });

    renderWithAuth("/genie");
    const composer = await screen.findByLabelText("Ask Genie about food, menus, your basket, or orders");
    fireEvent.change(composer, { target: { value: "Show kitchens" } });
    fireEvent.click(screen.getByRole("button", { name: "Send message" }));

    expect(await screen.findByText(/<script>window\.__xss=1<\/script>/)).toBeInTheDocument();
    expect(screen.queryByRole("link", { name: "bad" })).not.toBeInTheDocument();
    expect(document.body.textContent).not.toContain("hidden-val");

    const toggle = screen.getByRole("button", { name: /checking available dishes/i });
    fireEvent.click(toggle);
    expect(screen.getByText("Completed")).toBeInTheDocument();

    const menuLink = screen.getByRole("link", { name: "View menu" });
    expect(menuLink).toHaveAttribute("href", "/restaurants/R001");
    expect(screen.getByText("4 compatible dishes on menu")).toBeInTheDocument();
  });

  it("handles pre-stream and provider errors without automatic retry", async () => {
    let chatCalls = 0;
    vi.spyOn(globalThis, "fetch").mockImplementation(async (input) => {
      const url = String(input);
      if (url.endsWith("/api/me")) return jsonResponse(USER_A);
      if (url.endsWith("/api/cart")) return jsonResponse(EMPTY_CART);
      if (url.endsWith("/api/chat")) {
        chatCalls += 1;
        if (chatCalls === 1) {
          return jsonResponse(
            { error: { code: "CONFLICT", message: "A chat turn is already in progress." } },
            409,
          );
        }
        return makeSseResponse([
          {
            event: "error",
            data: { error: { code: "MISSING_CONFIGURATION", message: "GROQ_API_KEY raw detail", details: {} } },
          },
          {
            event: "done",
            data: { turn_id: "t-err", tool_calls: 0, outcome: "provider_error", response_mode: "general" },
          },
        ]);
      }
      return jsonResponse({});
    });

    renderWithAuth("/genie");
    const composer = await screen.findByLabelText("Ask Genie about food, menus, your basket, or orders");
    fireEvent.change(composer, { target: { value: "First try" } });
    fireEvent.click(screen.getByRole("button", { name: "Send message" }));

    expect(await screen.findByRole("alert")).toHaveTextContent(/already in progress/i);
    expect(chatCalls).toBe(1);

    fireEvent.change(composer, { target: { value: "Second try" } });
    fireEvent.click(screen.getByRole("button", { name: "Send message" }));

    expect(await screen.findByText(/Genie isn't configured right now/i)).toBeInTheDocument();
    expect(document.body.textContent).not.toContain("GROQ_API_KEY");
    expect(chatCalls).toBe(2);
  });

  it("synchronizes authoritative cart_updated, rejects older snapshots, and never replays REST add", async () => {
    let postCartCalls = 0;
    vi.spyOn(globalThis, "fetch").mockImplementation(async (input, init) => {
      const url = String(input);
      if (url.endsWith("/api/me")) return jsonResponse(USER_A);
      if (url.endsWith("/api/cart")) return jsonResponse(EMPTY_CART);
      if (url.includes("/api/cart/items") && init?.method === "POST") {
        postCartCalls += 1;
        return jsonResponse(makeCart(4));
      }
      if (url.endsWith("/api/chat")) {
        return makeSseResponse([
          { event: "tool_call", data: { tool: "add_to_cart", args: { dish_id: "D0001" } } },
          { event: "tool_result", data: { tool: "add_to_cart", ok: true, status: "ok", summary: { version: 3 } } },
          { event: "cart_updated", data: makeCart(3, 343) },
          // Stale older snapshot (version 2 < 3) must be ignored.
          { event: "cart_updated", data: makeCart(2, 111) },
          { event: "message_delta", data: { text: "Added Masala Dosa." } },
          {
            event: "done",
            data: { turn_id: "t-cart", tool_calls: 1, outcome: "final_answer", response_mode: "verified_mutation" },
          },
        ]);
      }
      return jsonResponse({});
    });

    renderWithAuth("/genie");
    const composer = await screen.findByLabelText("Ask Genie about food, menus, your basket, or orders");
    fireEvent.change(composer, { target: { value: "Add masala dosa" } });
    fireEvent.click(screen.getByRole("button", { name: "Send message" }));

    expect(await screen.findByText("Verified update")).toBeInTheDocument();
    expect(postCartCalls).toBe(0);
    expect(within(screen.getByRole("banner")).getByRole("link", { name: "Basket, 1 item" })).toBeInTheDocument();
    expect(screen.getAllByText("₹343").length).toBeGreaterThanOrEqual(1);
    expect(screen.queryByText("₹111")).not.toBeInTheDocument();
  });

  it("handles Stop mid-turn, missing done event, and uncertain mutation reconciliation", async () => {
    let cartGetCalls = 0;
    let streamController!: ReadableStreamDefaultController<Uint8Array>;
    let chatCalls = 0;
    vi.spyOn(globalThis, "fetch").mockImplementation(async (input) => {
      const url = String(input);
      if (url.endsWith("/api/me")) return jsonResponse(USER_A);
      if (url.endsWith("/api/cart")) {
        cartGetCalls += 1;
        return jsonResponse(cartGetCalls > 1 ? makeCart(2, 343) : EMPTY_CART);
      }
      if (url.endsWith("/api/chat")) {
        chatCalls += 1;
        if (chatCalls === 1) {
          const stream = new ReadableStream<Uint8Array>({
            start(controller) {
              streamController = controller;
              controller.enqueue(
                sseBytes([
                  { event: "tool_call", data: { tool: "add_to_cart", args: { dish_id: "D0001" } } },
                  { event: "cart_updated", data: makeCart(1, 343) },
                ]),
              );
            },
          });
          return new Response(stream, { status: 200, headers: { "Content-Type": "text/event-stream" } });
        }
        // Second turn ends EOF without `done`
        return makeSseResponse([
          { event: "tool_call", data: { tool: "add_to_cart", args: { dish_id: "D0001" } } },
          { event: "message_delta", data: { text: "Checking..." } },
        ]);
      }
      return jsonResponse({});
    });

    renderWithAuth("/genie");
    const composer = await screen.findByLabelText("Ask Genie about food, menus, your basket, or orders");
    fireEvent.change(composer, { target: { value: "Add dosa" } });
    fireEvent.click(screen.getByRole("button", { name: "Send message" }));

    const stopBtn = await screen.findByRole("button", { name: "Stop response" });
    await waitFor(() => expect(screen.getByText("Basket updated")).toBeInTheDocument());
    fireEvent.click(stopBtn);
    expect(streamController).toBeDefined();

    expect(await screen.findByText(/were not automatically undone/i)).toBeInTheDocument();
    await waitFor(() => expect(cartGetCalls).toBeGreaterThanOrEqual(2));

    // Stream missing done event after mutation-capable tool call -> incomplete/uncertain
    fireEvent.change(composer, { target: { value: "Add again" } });
    fireEvent.click(screen.getByRole("button", { name: "Send message" }));
    expect(await screen.findByText(/connection ended before Genie completed cleanly/i)).toBeInTheDocument();
    expect(chatCalls).toBe(2);
  });

  it("handles MCP confirmation_created without fabricating fields, blocks chat consent, and hands off via fresh REST preview", async () => {
    let consentCalls = 0;
    let placeCalls = 0;
    let restPreviewCalls = 0;
    vi.spyOn(globalThis, "fetch").mockImplementation(async (input, init) => {
      const url = String(input);
      if (url.endsWith("/api/me")) return jsonResponse(USER_A);
      if (url.endsWith("/api/cart")) return jsonResponse(makeCart(3, 2400));
      if (url.includes("/consent")) {
        consentCalls += 1;
        return jsonResponse({});
      }
      if (url.endsWith("/api/orders") && init?.method === "POST") {
        placeCalls += 1;
        return jsonResponse({});
      }
      if (url.endsWith("/api/orders/preview") && init?.method === "POST") {
        restPreviewCalls += 1;
        return jsonResponse(makeRestPreview(2400, 3));
      }
      if (url.endsWith("/api/chat")) {
        const body = JSON.parse(String(init?.body)) as { message: string };
        if (body.message === "Preview my order") {
          return makeSseResponse([
            { event: "tool_call", data: { tool: "preview_order", args: {} } },
            {
              event: "tool_result",
              data: {
                tool: "preview_order",
                ok: true,
                status: "ok",
                summary: { confirmation_id: CONF_MCP_ID, total_amount: 2400 },
              },
            },
            { event: "confirmation_created", data: makeMcpPreview(2400) },
            {
              event: "done",
              data: { turn_id: "t-prev", tool_calls: 1, outcome: "final_answer", response_mode: "verified_mutation" },
            },
          ]);
        }
        return makeSseResponse([
          { event: "message_delta", data: { text: "Please approve explicitly in checkout." } },
          {
            event: "done",
            data: { turn_id: "t-yes", tool_calls: 0, outcome: "final_answer", response_mode: "unverified_action" },
          },
        ]);
      }
      return jsonResponse({});
    });

    renderWithAuth("/genie");
    const composer = await screen.findByLabelText("Ask Genie about food, menus, your basket, or orders");
    fireEvent.change(composer, { target: { value: "Preview my order" } });
    fireEvent.click(screen.getByRole("button", { name: "Send message" }));

    const card = await screen.findByRole("region", { name: "Order review ready" });
    expect(within(card).getAllByText("₹2,400").length).toBeGreaterThanOrEqual(1);
    expect(within(card).getByText(/two separate explicit confirmation steps/i)).toBeInTheDocument();
    expect(within(card).getByText(/1 × D0001/)).toBeInTheDocument();
    // MCP PreviewResult omits restaurant name & item names: must NOT fabricate them inside this card.
    expect(within(card).queryByText("Spice Garden")).not.toBeInTheDocument();
    expect(within(card).queryByText("Masala Dosa")).not.toBeInTheDocument();

    // Updated copy guides users to reply "Yes" in chat OR approve in checkout;
    // client-side Genie UI never calls REST consent/place endpoints on its own.
    expect(screen.getByText(/Reply “Yes” to confirm an active preview/i)).toBeInTheDocument();
    expect(within(card).getByText(/in chat to confirm, or approve explicitly in checkout/i)).toBeInTheDocument();
    expect(within(card).getByText(/in two separate messages, or complete both steps in checkout/i)).toBeInTheDocument();
    fireEvent.change(composer, { target: { value: "yes confirm place my order go ahead" } });
    fireEvent.click(screen.getByRole("button", { name: "Send message" }));
    expect(await screen.findByText(/Please approve explicitly in checkout/i)).toBeInTheDocument();
    expect(consentCalls).toBe(0);
    expect(placeCalls).toBe(0);

    // Clicking checkout handoff verifies cart + creates fresh REST preview + opens Step 1/Step 2 checkout.
    fireEvent.click(within(card).getByRole("button", { name: /Review & approve in checkout/i }));
    expect(await screen.findByRole("heading", { name: "Review & approve your order" })).toBeInTheDocument();
    expect(restPreviewCalls).toBe(1);
    expect(screen.getByRole("heading", { name: /Step 1: Approve order details/i })).toBeInTheDocument();
    expect(consentCalls).toBe(0);
    expect(placeCalls).toBe(0);
  });

  it("shows verified order_updated without claiming placement and rejects unverified prose claims", async () => {
    vi.spyOn(globalThis, "fetch").mockImplementation(async (input) => {
      const url = String(input);
      if (url.endsWith("/api/me")) return jsonResponse(USER_A);
      if (url.endsWith("/api/cart")) return jsonResponse(EMPTY_CART);
      if (url.endsWith("/api/chat")) {
        const isFirst = !screen.queryByText("Order status updated");
        if (isFirst) {
          return makeSseResponse([
            { event: "order_updated", data: ORDER_SAMPLE },
            {
              event: "done",
              data: { turn_id: "t-ord", tool_calls: 0, outcome: "final_answer", response_mode: "general" },
            },
          ]);
        }
        return makeSseResponse([
          { event: "message_delta", data: { text: "Your order is placed and paid successfully!" } },
          {
            event: "done",
            data: { turn_id: "t-fake", tool_calls: 0, outcome: "final_answer", response_mode: "unverified_action" },
          },
        ]);
      }
      return jsonResponse({});
    });

    renderWithAuth("/genie");
    const composer = await screen.findByLabelText("Ask Genie about food, menus, your basket, or orders");
    fireEvent.change(composer, { target: { value: "Check order" } });
    fireEvent.click(screen.getByRole("button", { name: "Send message" }));

    expect(await screen.findByText("Order status updated")).toBeInTheDocument();
    expect(screen.queryByText("Order confirmed")).not.toBeInTheDocument();
    expect(screen.getByRole("link", { name: "View order" })).toHaveAttribute(
      "href",
      `/orders/${ORDER_ID}`,
    );

    fireEvent.change(composer, { target: { value: "Did it go through?" } });
    fireEvent.click(screen.getByRole("button", { name: "Send message" }));
    expect(await screen.findByText("No action performed")).toBeInTheDocument();
  });

  it("isolates chat state across logout/user switch and ignores stale events from prior session", async () => {
    let releaseOldStream!: () => void;
    let meUser = USER_A;

    vi.spyOn(globalThis, "fetch").mockImplementation(async (input) => {
      const url = String(input);
      if (url.endsWith("/api/auth/login")) {
        meUser = USER_B;
        return jsonResponse({ token: "token-user-b", token_type: "bearer", expires_in: 3600 });
      }
      if (url.endsWith("/api/me")) return jsonResponse(meUser);
      if (url.endsWith("/api/cart")) return jsonResponse(EMPTY_CART);
      if (url.endsWith("/api/chat")) {
        const stream = new ReadableStream<Uint8Array>({
          start(controller) {
            releaseOldStream = () => {
              try {
                controller.enqueue(
                  sseBytes([
                    { event: "cart_updated", data: makeCart(9, 999) },
                    { event: "message_delta", data: { text: "LEAKED_USER_A_TEXT" } },
                    {
                      event: "done",
                      data: { turn_id: "t-a", tool_calls: 1, outcome: "final_answer", response_mode: "verified_mutation" },
                    },
                  ]),
                );
                controller.close();
              } catch {
                // Expected if aborted
              }
            };
          },
        });
        return new Response(stream, { status: 200, headers: { "Content-Type": "text/event-stream" } });
      }
      return jsonResponse({});
    });

    const onSwitchToB = vi.fn();
    renderWithAuth("/genie", <TestControls onSwitchToB={onSwitchToB} />);

    const composer = await screen.findByLabelText("Ask Genie about food, menus, your basket, or orders");
    fireEvent.change(composer, { target: { value: "User A secret craving" } });
    fireEvent.click(screen.getByRole("button", { name: "Send message" }));
    await waitFor(() => expect(releaseOldStream).toBeDefined());

    fireEvent.click(screen.getByRole("button", { name: "TriggerSwitchB" }));
    await waitFor(() => expect(onSwitchToB).toHaveBeenCalled());

    await act(async () => {
      releaseOldStream();
    });

    expect(screen.queryByText("User A secret craving")).not.toBeInTheDocument();
    expect(screen.queryByText("LEAKED_USER_A_TEXT")).not.toBeInTheDocument();
    expect(screen.queryByText("₹999")).not.toBeInTheDocument();
    expect(screen.queryByLabelText("1 items in basket")).not.toBeInTheDocument();
    expect(localStorage.length).toBe(0);
  });

  it("sends unique Idempotency-Key, single-use X-Approval-Challenge, and rotates X-Genie-Thread-Id on Clear", async () => {
    const capturedHeaders: Array<{ idem: string | null; thread: string | null; challenge: string | null }> = [];
    const CH_ID = "44444444-4444-4444-8444-444444444444";
    vi.spyOn(globalThis, "fetch").mockImplementation(async (input, init) => {
      const url = String(input);
      if (url.endsWith("/api/me")) return jsonResponse(USER_A);
      if (url.endsWith("/api/cart")) return jsonResponse(EMPTY_CART);
      if (url.endsWith("/api/chat")) {
        const h = new Headers(init?.headers);
        capturedHeaders.push({
          idem: h.get("Idempotency-Key"),
          thread: h.get("X-Genie-Thread-Id"),
          challenge: h.get("X-Approval-Challenge"),
        });
        const idx = capturedHeaders.length;
        return makeSseResponse([
          { event: "message_delta", data: { text: `Reply ${idx}` } },
          {
            event: "done",
            data:
              idx === 1
                ? {
                    turn_id: `t-${idx}`,
                    tool_calls: 1,
                    outcome: "final_answer",
                    response_mode: "verified_mutation",
                    approval_challenge_id: CH_ID,
                  }
                : {
                    turn_id: `t-${idx}`,
                    tool_calls: 0,
                    outcome: "final_answer",
                    response_mode: "general",
                  },
          },
        ]);
      }
      return jsonResponse({});
    });

    renderWithAuth("/genie");
    const composer = await screen.findByLabelText("Ask Genie about food, menus, your basket, or orders");

    fireEvent.change(composer, { target: { value: "Preview my order" } });
    fireEvent.click(screen.getByRole("button", { name: "Send message" }));
    expect(await screen.findByText("Reply 1")).toBeInTheDocument();

    fireEvent.change(composer, { target: { value: "Yes" } });
    fireEvent.click(screen.getByRole("button", { name: "Send message" }));
    expect(await screen.findByText("Reply 2")).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: /Clear/i }));
    fireEvent.change(composer, { target: { value: "Yes" } });
    fireEvent.click(screen.getByRole("button", { name: "Send message" }));
    expect(await screen.findByText("Reply 3")).toBeInTheDocument();

    expect(capturedHeaders).toHaveLength(3);
    expect(capturedHeaders[0].idem).toBeTruthy();
    expect(capturedHeaders[1].idem).toBeTruthy();
    expect(capturedHeaders[2].idem).toBeTruthy();
    expect(new Set(capturedHeaders.map((h) => h.idem)).size).toBe(3);

    expect(capturedHeaders[0].challenge).toBeNull();
    expect(capturedHeaders[1].challenge).toBe(CH_ID);
    expect(capturedHeaders[2].challenge).toBeNull();

    expect(capturedHeaders[0].thread).toBeTruthy();
    expect(capturedHeaders[1].thread).toBe(capturedHeaders[0].thread);
    expect(capturedHeaders[2].thread).not.toBe(capturedHeaders[0].thread);
  });
});
