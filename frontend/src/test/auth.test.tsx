import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, describe, expect, it, vi } from "vitest";
import { AppRoutes } from "../App";
import { AuthProvider } from "../state/AuthContext";
import { ToastProvider } from "../state/ToastContext";
import { getStoredToken, setStoredSession } from "../state/tokenStorage";

const SAMPLE_USER = {
  id: "11111111-1111-4111-8111-111111111111",
  username: "sample_diner",
  profile: {
    diet: "veg",
    allergens: ["peanut"],
    city: "Bengaluru",
    budget: 300,
    lat: null,
    lng: null,
  },
};

function renderAt(initialEntry: string) {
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

describe("Authentication flows", () => {
  afterEach(() => {
    vi.restoreAllMocks();
  });

  it("signs in successfully, fetches /api/me, and redirects to intended protected route", async () => {
    vi.spyOn(globalThis, "fetch").mockImplementation(async (input) => {
      const url = String(input);
      if (url.endsWith("/api/auth/login")) {
        return new Response(
          JSON.stringify({ token: "jwt-synthetic", token_type: "bearer", expires_in: 3600 }),
          { status: 200, headers: { "Content-Type": "application/json" } },
        );
      }
      if (url.endsWith("/api/me")) {
        return new Response(JSON.stringify(SAMPLE_USER), {
          status: 200,
          headers: { "Content-Type": "application/json" },
        });
      }
      return new Response(null, { status: 404 });
    });

    renderAt("/preferences");
    expect(await screen.findByRole("heading", { name: "Welcome back to your table." })).toBeInTheDocument();

    fireEvent.change(screen.getByLabelText("Username"), { target: { value: "sample_diner" } });
    const pwInput = screen.getByLabelText("Password");
    fireEvent.change(pwInput, { target: { value: "ExamplePass!9" } });
    fireEvent.click(screen.getByRole("button", { name: "Show password" }));
    expect(pwInput).toHaveAttribute("type", "text");
    fireEvent.click(screen.getByRole("button", { name: "Sign in" }));

    expect(await screen.findByRole("heading", { name: "Dining preferences" })).toBeInTheDocument();
    expect(getStoredToken()).toBe("jwt-synthetic");
  });

  it("shows friendly error on 401 login failure without storing a token", async () => {
    vi.spyOn(globalThis, "fetch").mockResolvedValue(
      new Response(
        JSON.stringify({ error: { code: "UNAUTHENTICATED", message: "Invalid", details: {} } }),
        { status: 401, headers: { "Content-Type": "application/json" } },
      ),
    );

    renderAt("/login");
    fireEvent.change(screen.getByLabelText("Username"), { target: { value: "bad_user" } });
    fireEvent.change(screen.getByLabelText("Password"), { target: { value: "wrongpass1" } });
    fireEvent.click(screen.getByRole("button", { name: "Sign in" }));

    expect(await screen.findByRole("alert")).toHaveTextContent(/invalid username or password/i);
    expect(getStoredToken()).toBeNull();
  });

  it("validates registration fields before calling the backend and handles 409 conflict", async () => {
    const fetchSpy = vi.spyOn(globalThis, "fetch").mockResolvedValue(
      new Response(
        JSON.stringify({ error: { code: "CONFLICT", message: "Exists", details: {} } }),
        { status: 409, headers: { "Content-Type": "application/json" } },
      ),
    );

    renderAt("/register");
    fireEvent.change(screen.getByLabelText("Username"), { target: { value: "ab" } });
    fireEvent.change(screen.getByLabelText("Password"), { target: { value: "short" } });
    fireEvent.click(screen.getByRole("button", { name: "Continue" }));

    expect(await screen.findByText(/^Use 3–64 lowercase/i)).toBeInTheDocument();
    expect(screen.getByText(/^Password must be 8–128 non-blank/i)).toBeInTheDocument();
    expect(fetchSpy).not.toHaveBeenCalled();

    fireEvent.change(screen.getByLabelText("Username"), { target: { value: "taken_user" } });
    fireEvent.change(screen.getByLabelText("Password"), { target: { value: "ValidPass!123" } });
    fireEvent.click(screen.getByRole("button", { name: "Continue" }));
    expect(await screen.findByRole("heading", { name: "What fits your plate?" })).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Continue" }));
    expect(await screen.findByRole("heading", { name: "Make it yours." })).toBeInTheDocument();
    expect(fetchSpy).not.toHaveBeenCalled();

    fireEvent.click(screen.getByRole("button", { name: "Create my account" }));

    expect(await screen.findByRole("alert")).toHaveTextContent(/already taken/i);
    expect(fetchSpy).toHaveBeenCalledTimes(1);
  });

  it("clears session on 401 during bootstrap and signs out cleanly", async () => {
    setStoredSession("stale-token", 3600);
    vi.spyOn(globalThis, "fetch").mockResolvedValue(
      new Response(
        JSON.stringify({ error: { code: "UNAUTHENTICATED", message: "Expired", details: {} } }),
        { status: 401, headers: { "Content-Type": "application/json" } },
      ),
    );

    renderAt("/preferences");
    expect(await screen.findByRole("heading", { name: "Welcome back to your table." })).toBeInTheDocument();
    await waitFor(() => expect(getStoredToken()).toBeNull());
  });
});
