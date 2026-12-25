import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, describe, expect, it, vi } from "vitest";
import baseCss from "../styles/base.css?raw";
import discoveryCss from "../styles/discovery.css?raw";
import genieCss from "../styles/genie.css?raw";
import tokensCss from "../styles/tokens.css?raw";
import { AppRoutes } from "../App";
import type { CartResponse, UserOut } from "../api/types";
import { AuthProvider } from "../state/AuthContext";
import { ToastProvider } from "../state/ToastContext";
import { setStoredSession } from "../state/tokenStorage";

const USER_A: UserOut = {
  id: "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa",
  username: "dyn_user_a",
  profile: { diet: "veg", allergens: ["peanut"], city: "Bengaluru", budget: 400, lat: null, lng: null },
};

const EMPTY_CART: CartResponse = {
  restaurant: null,
  items: [],
  subtotal: 0,
  warnings: [],
  version: 0,
};

const CART_V1: CartResponse = {
  restaurant: { id: "R001", name: "Spice Garden", is_open: true },
  items: [
    {
      dish_id: "D0001",
      name: "Masala Dosa",
      quantity: 1,
      unit_price: 343,
      veg_type: "veg",
      allergens: [],
      violations: [],
    },
  ],
  subtotal: 343,
  warnings: [],
  version: 1,
};

function sseBytes(events: Array<{ event: string; data: unknown }>): Uint8Array {
  return new TextEncoder().encode(
    events.map((e) => `event: ${e.event}\ndata: ${JSON.stringify(e.data)}\n\n`).join(""),
  );
}

function jsonResponse(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

function renderAt(path: string, authed = true) {
  if (authed) setStoredSession("tok-dyn", 3600);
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

afterEach(() => {
  vi.restoreAllMocks();
});

describe("Dynamic UI and micro-interaction safeguards", () => {
  it("gives all 6 Genie starters semantic hidden icons, exact names, and instant single submission", async () => {
    let chatCalls = 0;
    let streamController!: ReadableStreamDefaultController<Uint8Array>;

    vi.spyOn(globalThis, "fetch").mockImplementation(async (input) => {
      const url = String(input);
      if (url.endsWith("/api/me")) return jsonResponse(USER_A);
      if (url.endsWith("/api/cart")) return jsonResponse(EMPTY_CART);
      if (url.endsWith("/api/chat")) {
        chatCalls += 1;
        return new Response(
          new ReadableStream<Uint8Array>({
            start(controller) {
              streamController = controller;
              controller.enqueue(
                sseBytes([
                  { event: "tool_call", data: { tool: "add_to_cart", args: { dish_id: "D0001" } } },
                ]),
              );
            },
          }),
          { status: 200, headers: { "Content-Type": "text/event-stream" } },
        );
      }
      return jsonResponse({});
    });

    renderAt("/genie");
    const starters = await screen.findByRole("group", { name: "Starter meal prompts" });
    const buttons = within(starters).getAllByRole("button");
    expect(buttons).toHaveLength(6);
    for (const btn of buttons) {
      expect(btn.querySelector("svg")).toHaveAttribute("aria-hidden", "true");
    }

    // Companion rail loads authoritative empty cart and shows dining preferences ("Your table").
    const companionEmpty = screen.getByRole("complementary", { name: "Dining preferences" });
    expect(await within(companionEmpty).findByText("Your table")).toBeInTheDocument();

    // Clicking starter transitions immediately to conversation with active running indicator.
    fireEvent.click(screen.getByRole("button", { name: "Spicy dinner." }));
    expect(chatCalls).toBe(1);
    expect(screen.queryByRole("heading", { name: "What sounds delicious today?" })).not.toBeInTheDocument();
    expect(await screen.findByRole("button", { name: /Updating your basket/i })).toBeInTheDocument();
    expect(document.querySelector(".tg-activity-dot.is-running")).not.toBeNull();

    // Complete tool + authoritative cart_updated + done: indicator stops running & companion swaps to live basket.
    await act(async () => {
      streamController.enqueue(
        sseBytes([
          { event: "tool_result", data: { tool: "add_to_cart", ok: true, status: "ok", summary: { version: 1 } } },
          { event: "cart_updated", data: CART_V1 },
          { event: "message_delta", data: { text: "Added Masala Dosa." } },
          {
            event: "done",
            data: { turn_id: "t-dyn", tool_calls: 1, outcome: "final_answer", response_mode: "verified_mutation" },
          },
        ]),
      );
      streamController.close();
    });

    await waitFor(() => expect(document.querySelector(".tg-activity-dot.is-running")).toBeNull());
    const companionBasket = screen.getByRole("complementary", { name: "Current basket" });
    expect(within(companionBasket).getByText("Your basket")).toBeInTheDocument();
    expect(within(companionBasket).getAllByText("₹343").length).toBeGreaterThanOrEqual(1);
  });

  it("keeps Step 1 inputs mounted while transitioning through registration steps", () => {
    renderAt("/register", false);
    const usernameInput = screen.getByLabelText("Username") as HTMLInputElement;
    fireEvent.change(usernameInput, { target: { value: "keep_mounted" } });
    fireEvent.change(screen.getByLabelText("Password"), { target: { value: "ValidPass!9" } });
    fireEvent.click(screen.getByRole("button", { name: "Continue" }));

    expect(screen.getByRole("heading", { name: "What fits your plate?" })).toBeInTheDocument();
    // Step 1 input stays the same mounted DOM element inside hidden wrapper (autofill-safe).
    expect(usernameInput.isConnected).toBe(true);
    expect(usernameInput.value).toBe("keep_mounted");
    expect(usernameInput.closest("[hidden]")).not.toBeNull();
  });

  it("defines restrained CSS motion tokens, reduced-motion safeguards, and fine-pointer hover guards", () => {
    expect(tokensCss).toContain("--duration-btn: 140ms");
    expect(tokensCss).toContain("--duration-card: 180ms");
    expect(tokensCss).toContain("--duration-select: 170ms");
    expect(tokensCss).toContain("--duration-expand: 210ms");
    expect(tokensCss).toContain("--duration-enter: 210ms");

    expect(baseCss).toContain("@media (prefers-reduced-motion: reduce)");
    expect(baseCss).toContain("transform: none !important");
    expect(genieCss).toContain("@media (hover: hover) and (pointer: fine)");
    expect(discoveryCss).toContain("@media (hover: hover) and (pointer: fine)");
  });
});
