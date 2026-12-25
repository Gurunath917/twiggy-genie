import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, describe, expect, it, vi } from "vitest";
import { AppRoutes } from "../App";
import { AuthProvider } from "../state/AuthContext";
import { ToastProvider } from "../state/ToastContext";

function createDeferred<T>() {
  let resolve!: (value: T) => void;
  const promise = new Promise<T>((res) => {
    resolve = res;
  });
  return { promise, resolve };
}

function renderRegister() {
  return render(
    <ToastProvider>
      <AuthProvider>
        <MemoryRouter initialEntries={["/register"]}>
          <AppRoutes />
        </MemoryRouter>
      </AuthProvider>
    </ToastProvider>,
  );
}

describe("Three-step registration onboarding and editorial login", () => {
  afterEach(() => {
    vi.restoreAllMocks();
  });

  it("blocks Step 1 progression on invalid input, preserves values across Back/Continue, sends exact payload once, and never stores plaintext password", async () => {
    let submittedBody: Record<string, unknown> | null = null;
    const fetchSpy = vi.spyOn(globalThis, "fetch").mockImplementation(async (input, init) => {
      const url = String(input);
      if (url.endsWith("/api/auth/register")) {
        submittedBody = JSON.parse(String(init?.body));
        return new Response(
          JSON.stringify({
            user: {
              id: "44444444-4444-4444-8444-444444444444",
              username: "ananya_pune",
              profile: {
                diet: "jain",
                allergens: ["dairy", "peanut"],
                city: "Pune",
                budget: 450,
                lat: null,
                lng: null,
              },
            },
          }),
          { status: 201, headers: { "Content-Type": "application/json" } },
        );
      }
      if (url.endsWith("/api/auth/login")) {
        return new Response(
          JSON.stringify({ token: "onboarding-jwt", token_type: "bearer", expires_in: 3600 }),
          { status: 200, headers: { "Content-Type": "application/json" } },
        );
      }
      if (url.endsWith("/api/me")) {
        return new Response(
          JSON.stringify({
            id: "44444444-4444-4444-8444-444444444444",
            username: "ananya_pune",
            profile: {
              diet: "jain",
              allergens: ["dairy", "peanut"],
              city: "Pune",
              budget: 450,
              lat: null,
              lng: null,
            },
          }),
          { status: 200, headers: { "Content-Type": "application/json" } },
        );
      }
      return new Response(null, { status: 404 });
    });

    renderRegister();

    // Step 1 heading & subtitle + invalid input stays on Step 1 with zero API calls.
    expect(screen.getByRole("heading", { name: "Welcome to your table." })).toBeInTheDocument();
    expect(screen.getByText("A little about you. A lot more delicious.")).toBeInTheDocument();

    fireEvent.change(screen.getByLabelText("Username"), { target: { value: "not@valid" } });
    fireEvent.change(screen.getByLabelText("Password"), { target: { value: "   " } });
    fireEvent.click(screen.getByRole("button", { name: "Continue" }));
    expect(await screen.findByText(/^Use 3–64 lowercase/i)).toBeInTheDocument();
    expect(fetchSpy).not.toHaveBeenCalled();
    expect(screen.queryByRole("navigation", { name: "Primary" })).not.toBeInTheDocument();

    // Valid Step 1 -> Step 2 (with password toggle check).
    fireEvent.change(screen.getByLabelText("Username"), { target: { value: "Ananya_Pune" } });
    const pwInput = screen.getByLabelText("Password");
    fireEvent.change(pwInput, { target: { value: "SecretOnboarding!9" } });
    fireEvent.click(screen.getByRole("button", { name: "Show password" }));
    expect(pwInput).toHaveAttribute("type", "text");
    fireEvent.click(screen.getByRole("button", { name: "Continue" }));

    // Step 2: dietary visual cards + city selector + announcement.
    expect(await screen.findByRole("heading", { name: "What fits your plate?" })).toBeInTheDocument();
    expect(screen.getByRole("status")).toHaveTextContent(/Step 2 of 3/i);
    const jainRadio = screen.getByRole("radio", { name: /Jain/i });
    fireEvent.click(jainRadio);
    expect(jainRadio).toBeChecked();
    fireEvent.change(screen.getByLabelText("City"), { target: { value: "Pune" } });
    expect(fetchSpy).not.toHaveBeenCalled();

    // Back -> Step 1 preserves username & password -> forward preserves Jain & Pune.
    fireEvent.click(screen.getByRole("button", { name: "Back" }));
    expect(await screen.findByRole("heading", { name: "Welcome to your table." })).toBeInTheDocument();
    expect(screen.getByLabelText("Username")).toHaveValue("Ananya_Pune");
    expect(screen.getByLabelText("Password")).toHaveValue("SecretOnboarding!9");
    fireEvent.click(screen.getByRole("button", { name: "Continue" }));
    expect(screen.getByRole("radio", { name: /Jain/i })).toBeChecked();
    expect(screen.getByLabelText("City")).toHaveValue("Pune");

    // Step 3: allergens, budget validation, collapsible address preserving value, summary, and safety disclosure.
    fireEvent.click(screen.getByRole("button", { name: "Continue" }));
    expect(await screen.findByRole("heading", { name: "Make it yours." })).toBeInTheDocument();
    expect(screen.getByText(/cannot guarantee zero cross-contamination/i)).toBeInTheDocument();
    expect(screen.getByText(/budget is a flexible preference/i)).toBeInTheDocument();
    expect(fetchSpy).not.toHaveBeenCalled();

    fireEvent.click(screen.getByLabelText("Peanut"));
    fireEvent.click(screen.getByLabelText("Dairy"));
    fireEvent.change(screen.getByLabelText("Preferred budget (optional)"), { target: { value: "450.5" } });
    fireEvent.click(screen.getByRole("button", { name: "Create my account" }));
    expect(await screen.findByText(/whole-rupee amount/i)).toBeInTheDocument();
    expect(fetchSpy).not.toHaveBeenCalled();

    fireEvent.change(screen.getByLabelText("Preferred budget (optional)"), { target: { value: "450" } });
    const addrToggle = screen.getByRole("button", { name: /add a delivery address/i });
    expect(addrToggle).toHaveAttribute("aria-expanded", "false");
    fireEvent.click(addrToggle);
    expect(addrToggle).toHaveAttribute("aria-expanded", "true");
    fireEvent.change(screen.getByLabelText("Delivery address (optional)"), {
      target: { value: "FC Road, Pune" },
    });
    // Collapse again -> entered address MUST be preserved for submission.
    fireEvent.click(screen.getByRole("button", { name: /edit delivery address/i }));
    expect(screen.getByRole("button", { name: /edit delivery address/i })).toHaveAttribute(
      "aria-expanded",
      "false",
    );

    // Summary reflects live selections.
    const summary = screen.getByRole("region", { name: "Your account summary" });
    expect(summary).toHaveTextContent("ananya_pune");
    expect(summary).toHaveTextContent("Pune");
    expect(summary).toHaveTextContent("Jain");
    expect(summary).toHaveTextContent("₹450");
    expect(summary).toHaveTextContent("Peanut, Dairy");

    // Submit once -> exact payload + auto-login -> redirect to /preferences.
    fireEvent.click(screen.getByRole("button", { name: "Create my account" }));
    expect(await screen.findByRole("heading", { name: "Dining preferences" })).toBeInTheDocument();

    const regCalls = fetchSpy.mock.calls.filter(([u]) => String(u).endsWith("/api/auth/register"));
    expect(regCalls).toHaveLength(1);
    expect(submittedBody).toEqual({
      username: "ananya_pune",
      password: "SecretOnboarding!9",
      diet: "jain",
      city: "Pune",
      allergens: ["peanut", "dairy"],
      budget: 450,
      address_line: "FC Road, Pune",
    });

    // Never persist plaintext password in web storage.
    expect(JSON.stringify(Object.entries(sessionStorage))).not.toContain("SecretOnboarding!9");
    expect(JSON.stringify(Object.entries(localStorage))).not.toContain("SecretOnboarding!9");
  });

  it("prevents duplicate registration requests when submitting rapidly", async () => {
    const regDef = createDeferred<Response>();
    const fetchSpy = vi.spyOn(globalThis, "fetch").mockImplementation((input) => {
      const url = String(input);
      if (url.endsWith("/api/auth/register")) return regDef.promise;
      if (url.endsWith("/api/auth/login")) {
        return Promise.resolve(
          new Response(JSON.stringify({ token: "dup-jwt", token_type: "bearer", expires_in: 3600 }), {
            status: 200,
            headers: { "Content-Type": "application/json" },
          }),
        );
      }
      if (url.endsWith("/api/me")) {
        return Promise.resolve(
          new Response(
            JSON.stringify({
              id: "55555555-5555-4555-8555-555555555555",
              username: "once_user",
              profile: { diet: "veg", allergens: [], city: "Bengaluru", budget: null, lat: null, lng: null },
            }),
            { status: 200, headers: { "Content-Type": "application/json" } },
          ),
        );
      }
      return Promise.resolve(new Response(null, { status: 404 }));
    });

    renderRegister();
    fireEvent.change(screen.getByLabelText("Username"), { target: { value: "once_user" } });
    fireEvent.change(screen.getByLabelText("Password"), { target: { value: "ValidPass!123" } });
    fireEvent.click(screen.getByRole("button", { name: "Continue" }));
    fireEvent.click(screen.getByRole("button", { name: "Continue" }));

    const form = screen.getByRole("button", { name: "Create my account" }).closest("form")!;
    fireEvent.submit(form);
    fireEvent.submit(form);
    fireEvent.click(screen.getByRole("button", { name: "Create my account" }));

    await act(async () => {
      regDef.resolve(
        new Response(
          JSON.stringify({
            user: {
              id: "55555555-5555-4555-8555-555555555555",
              username: "once_user",
              profile: { diet: "veg", allergens: [], city: "Bengaluru", budget: null, lat: null, lng: null },
            },
          }),
          { status: 201, headers: { "Content-Type": "application/json" } },
        ),
      );
      await Promise.resolve();
    });

    await waitFor(() => {
      expect(screen.getByRole("heading", { name: "Dining preferences" })).toBeInTheDocument();
    });
    const regCalls = fetchSpy.mock.calls.filter(([u]) => String(u).endsWith("/api/auth/register"));
    expect(regCalls).toHaveLength(1);
  });

  it("renders editorial login without unsupported auth mechanisms", () => {
    render(
      <ToastProvider>
        <AuthProvider>
          <MemoryRouter initialEntries={["/login"]}>
            <AppRoutes />
          </MemoryRouter>
        </AuthProvider>
      </ToastProvider>,
    );
    expect(screen.getByRole("heading", { name: "Welcome back to your table." })).toBeInTheDocument();
    expect(screen.getByLabelText("Username")).toHaveAttribute("autocomplete", "username");
    expect(screen.getByLabelText("Password")).toHaveAttribute("autocomplete", "current-password");
    expect(screen.getByRole("link", { name: "Create an account" })).toHaveAttribute("href", "/register");
    expect(screen.queryByText(/google|otp|forgot password/i)).not.toBeInTheDocument();
  });
});
