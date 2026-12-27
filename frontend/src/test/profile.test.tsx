import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, describe, expect, it, vi } from "vitest";
import { AppRoutes } from "../App";
import { AuthProvider } from "../state/AuthContext";
import { ToastProvider } from "../state/ToastContext";
import { setStoredSession } from "../state/tokenStorage";

const INITIAL_USER = {
  id: "22222222-2222-4222-8222-222222222222",
  username: "priya_blr",
  profile: {
    diet: "veg",
    allergens: ["peanut"],
    city: "Bengaluru",
    budget: 300,
    lat: null,
    lng: null,
  },
};

function renderPrefs() {
  setStoredSession("synthetic-jwt", 3600);
  return render(
    <ToastProvider>
      <AuthProvider>
        <MemoryRouter initialEntries={["/preferences"]}>
          <AppRoutes />
        </MemoryRouter>
      </AuthProvider>
    </ToastProvider>,
  );
}

describe("Dining preferences integration", () => {
  afterEach(() => {
    vi.restoreAllMocks();
  });

  it("loads profile, labels preferred budget cleanly, validates paired coordinates, and patches updates", async () => {
    const fetchSpy = vi.spyOn(globalThis, "fetch").mockImplementation(async (input, init) => {
      const url = String(input);
      if (url.endsWith("/api/me") && (!init || init.method === "GET")) {
        return new Response(JSON.stringify(INITIAL_USER), {
          status: 200,
          headers: { "Content-Type": "application/json" },
        });
      }
      if (url.endsWith("/api/me") && init?.method === "PATCH") {
        const body = JSON.parse(String(init.body));
        return new Response(
          JSON.stringify({
            ...INITIAL_USER,
            profile: {
              diet: body.diet,
              allergens: body.allergens,
              city: body.city,
              budget: body.budget,
              lat: body.lat ?? null,
              lng: body.lng ?? null,
            },
          }),
          { status: 200, headers: { "Content-Type": "application/json" } },
        );
      }
      return new Response(null, { status: 404 });
    });

    renderPrefs();
    expect(await screen.findByRole("heading", { name: "Dining preferences" })).toBeInTheDocument();
    expect(screen.queryByText(/soft cap/i)).not.toBeInTheDocument();
    expect(screen.getAllByText(/preferred budget/i).length).toBeGreaterThan(0);

    // Expand precise location (optional) and reject single latitude without longitude
    const advBtn = screen.getByRole("button", { name: /precise location \(optional\)/i });
    expect(advBtn).toHaveAttribute("aria-expanded", "false");
    fireEvent.click(advBtn);
    expect(advBtn).toHaveAttribute("aria-expanded", "true");
    fireEvent.change(screen.getByLabelText("Latitude"), { target: { value: "12.97" } });
    fireEvent.click(screen.getByRole("button", { name: "Save changes" }));
    expect(await screen.findByText(/both latitude and longitude/i)).toBeInTheDocument();

    // Clear lat and submit valid update
    fireEvent.change(screen.getByLabelText("Latitude"), { target: { value: "" } });
    fireEvent.change(screen.getByLabelText("Delivery city"), { target: { value: "Pune" } });
    fireEvent.change(screen.getByLabelText("Preferred budget (₹)"), { target: { value: "450" } });
    fireEvent.click(screen.getByLabelText("Dairy"));
    fireEvent.click(screen.getByRole("button", { name: "Save changes" }));

    await waitFor(() => {
      const patchCall = fetchSpy.mock.calls.find(([, init]) => init?.method === "PATCH");
      expect(patchCall).toBeDefined();
      const body = JSON.parse(String(patchCall?.[1]?.body));
      expect(body.city).toBe("Pune");
      expect(body.budget).toBe(450);
      expect(body.allergens).toEqual(["peanut", "dairy"]);
    });
    expect(await screen.findByRole("heading", { name: "Picked for your preferences" })).toBeInTheDocument();
    expect(screen.getByText(/Preferred budget ₹450/)).toBeInTheDocument();
  });

  it("keeps edited preferences visible when saving fails", async () => {
    vi.spyOn(globalThis, "fetch").mockImplementation(async (input, init) => {
      if (String(input).endsWith("/api/me")) {
        if (init?.method === "PATCH") return new Response(null, { status: 500 });
        return Response.json(INITIAL_USER);
      }
      return new Response(null, { status: 404 });
    });
    renderPrefs();
    const budget = await screen.findByLabelText("Preferred budget (\u20b9)");
    fireEvent.change(budget, { target: { value: "450" } });
    fireEvent.click(screen.getByRole("button", { name: "Save changes" }));
    expect(await screen.findByRole("alert")).toBeInTheDocument();
    expect(screen.getByLabelText("Preferred budget (\u20b9)")).toHaveValue("450");
  });

  it("preserves existing saved coordinates when Advanced location settings stays collapsed", async () => {
    setStoredSession("synthetic-coords-jwt", 3600);
    let patchedBody: Record<string, unknown> | null = null;
    vi.spyOn(globalThis, "fetch").mockImplementation(async (input, init) => {
      const url = String(input);
      if (url.endsWith("/api/me") && (!init || init.method === "GET")) {
        return new Response(
          JSON.stringify({
            ...INITIAL_USER,
            profile: { ...INITIAL_USER.profile, lat: 12.9716, lng: 77.5946 },
          }),
          { status: 200, headers: { "Content-Type": "application/json" } },
        );
      }
      if (url.endsWith("/api/me") && init?.method === "PATCH") {
        patchedBody = JSON.parse(String(init.body));
        return new Response(
          JSON.stringify({
            ...INITIAL_USER,
            profile: {
              ...INITIAL_USER.profile,
              budget: (patchedBody as { budget: number }).budget,
              lat: 12.9716,
              lng: 77.5946,
            },
          }),
          { status: 200, headers: { "Content-Type": "application/json" } },
        );
      }
      return new Response(null, { status: 404 });
    });

    render(
      <ToastProvider>
        <AuthProvider>
          <MemoryRouter initialEntries={["/preferences"]}>
            <AppRoutes />
          </MemoryRouter>
        </AuthProvider>
      </ToastProvider>,
    );

    expect(await screen.findByRole("heading", { name: "Dining preferences" })).toBeInTheDocument();
    const advBtn = screen.getByRole("button", { name: /precise location \(optional\)/i });
    expect(advBtn).toHaveAttribute("aria-expanded", "false");
    expect(advBtn).toHaveTextContent(/saved coordinates active/i);

    fireEvent.change(screen.getByLabelText("Preferred budget (₹)"), { target: { value: "500" } });
    fireEvent.click(screen.getByRole("button", { name: "Save changes" }));

    await waitFor(() => {
      expect(patchedBody).not.toBeNull();
      expect(patchedBody?.budget).toBe(500);
      expect(patchedBody?.lat).toBe(12.9716);
      expect(patchedBody?.lng).toBe(77.5946);
    });
  });
});
