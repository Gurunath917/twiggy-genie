import { render, screen } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { describe, expect, it } from "vitest";
import { AppRoutes } from "../App";
import { AuthProvider } from "../state/AuthContext";
import { ToastProvider } from "../state/ToastContext";
import { getSafeRedirectPath } from "../utils/safePath";

function renderPath(path: string) {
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

describe("Application shell, navigation, and safe routing", () => {
  it("renders editorial home storefront with 8 cuisines, skip link, and clean wording", () => {
    renderPath("/");
    expect(screen.getByRole("link", { name: "Skip to main content" })).toBeInTheDocument();
    expect(screen.getByRole("navigation", { name: "Primary" })).toBeInTheDocument();
    expect(screen.getByRole("navigation", { name: "Mobile navigation" })).toBeInTheDocument();
    expect(screen.getByRole("heading", { name: /good food, tailored to your table/i })).toBeInTheDocument();
    expect(screen.getByRole("heading", { name: "Matched to your preferences" })).toBeInTheDocument();
    expect(screen.queryByText(/safe quick picks/i)).not.toBeInTheDocument();
    expect(screen.queryByText(/illustrative prototype/i)).not.toBeInTheDocument();
    expect(screen.getAllByRole("img").length).toBeGreaterThanOrEqual(9);
  });

  it("renders honest placeholder on upcoming Genie route without simulating AI or milestone jargon", () => {
    renderPath("/genie");
    expect(screen.getByRole("heading", { name: "Genie Concierge" })).toBeInTheDocument();
    expect(screen.getByText(/coming soon\./i)).toBeInTheDocument();
    expect(document.body.textContent).not.toMatch(/M7\.\d/);
  });

  it("exposes accessible preferences/account control on header", () => {
    renderPath("/");
    expect(
      screen.getByRole("link", { name: /account and dining preferences/i }),
    ).toBeInTheDocument();
  });

  it("renders 404 not-found page on unknown routes", () => {
    renderPath("/does-not-exist");
    expect(screen.getByRole("heading", { name: "Page not found" })).toBeInTheDocument();
  });

  it("blocks open redirects, control characters, encoded escapes, and auth loops", () => {
    expect(getSafeRedirectPath("https://evil.example")).toBe("/");
    expect(getSafeRedirectPath("//evil.example")).toBe("/");
    expect(getSafeRedirectPath("/\\evil")).toBe("/");
    expect(getSafeRedirectPath("/\t/evil.example")).toBe("/");
    expect(getSafeRedirectPath("/orders\r\nLocation: https://evil.example")).toBe("/");
    expect(getSafeRedirectPath("/orders\u0000/bad")).toBe("/");
    expect(getSafeRedirectPath("/%5cevil.example")).toBe("/");
    expect(getSafeRedirectPath("/%09//evil.example")).toBe("/");
    expect(getSafeRedirectPath("/%2f%2fevil.example")).toBe("/");
    expect(getSafeRedirectPath("/%255cevil.example")).toBe("/");
    expect(getSafeRedirectPath("/%E0%A4%A")).toBe("/");
    expect(getSafeRedirectPath("/login")).toBe("/");
    expect(getSafeRedirectPath("/login/")).toBe("/");
    expect(getSafeRedirectPath("/register?next=/orders")).toBe("/");
    expect(getSafeRedirectPath("/orders?tab=active")).toBe("/orders?tab=active");
    expect(getSafeRedirectPath("/restaurants/R001?open_only=true#menu")).toBe(
      "/restaurants/R001?open_only=true#menu",
    );
    expect(getSafeRedirectPath("/orders/confirm/c9f01234-5678-4abc-9def-0123456789ab")).toBe(
      "/orders/confirm/c9f01234-5678-4abc-9def-0123456789ab",
    );
  });

  it("redirects unauthenticated access on protected routes to Sign in", async () => {
    renderPath("/orders");
    expect(await screen.findByRole("heading", { name: "Welcome back to your table." })).toBeInTheDocument();
  });
});
