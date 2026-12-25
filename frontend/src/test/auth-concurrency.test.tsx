import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, describe, expect, it, vi } from "vitest";
import { AppRoutes } from "../App";
import { apiRequest } from "../api/client";
import {
  AccountCreatedSignInFailedError,
  AuthProvider,
  useAuth,
} from "../state/AuthContext";
import { ToastProvider } from "../state/ToastContext";
import { getStoredToken, setStoredSession } from "../state/tokenStorage";

function createDeferred<T>() {
  let resolve!: (value: T) => void;
  let reject!: (reason?: unknown) => void;
  const promise = new Promise<T>((res, rej) => {
    resolve = res;
    reject = rej;
  });
  return { promise, resolve, reject };
}

const USER_A = {
  id: "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa",
  username: "user_a",
  profile: { diet: "veg" as const, allergens: [], city: "Bengaluru" as const, budget: 300, lat: null, lng: null },
};

const USER_B = {
  id: "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb",
  username: "user_b",
  profile: { diet: "jain" as const, allergens: ["peanut" as const], city: "Pune" as const, budget: 500, lat: null, lng: null },
};

function AuthProbe() {
  const auth = useAuth();
  return (
    <div>
      <span data-testid="status">{auth.status}</span>
      <span data-testid="username">{auth.user?.username ?? "none"}</span>
      <span data-testid="city">{auth.user?.profile.city ?? "none"}</span>
      <button type="button" onClick={() => auth.logout()}>
        Logout Now
      </button>
      <button
        type="button"
        onClick={() => {
          auth.login({ username: "user_a", password: "Password!1" }).catch(() => {});
        }}
      >
        Login A
      </button>
      <button
        type="button"
        onClick={() => {
          auth.login({ username: "user_b", password: "Password!2" }).catch(() => {});
        }}
      >
        Login B
      </button>
      <button
        type="button"
        onClick={() => {
          auth.updateProfile({ city: "Delhi" }).catch(() => {});
        }}
      >
        Update Delhi
      </button>
      <button
        type="button"
        onClick={() => {
          auth.refreshProfile().catch(() => {});
        }}
      >
        Refresh Profile
      </button>
    </div>
  );
}

describe("Authentication concurrency and stale-session hardening", () => {
  afterEach(() => {
    vi.restoreAllMocks();
  });

  it("does not restore session or write token when logout happens during pending login", async () => {
    const loginDef = createDeferred<Response>();
    vi.spyOn(globalThis, "fetch").mockImplementation((input) => {
      const url = String(input);
      if (url.endsWith("/api/auth/login")) return loginDef.promise;
      return Promise.resolve(new Response(JSON.stringify(USER_A), { status: 200, headers: { "Content-Type": "application/json" } }));
    });

    render(
      <ToastProvider>
        <AuthProvider>
          <AuthProbe />
        </AuthProvider>
      </ToastProvider>,
    );

    fireEvent.click(screen.getByRole("button", { name: "Login A" }));
    fireEvent.click(screen.getByRole("button", { name: "Logout Now" }));

    await act(async () => {
      loginDef.resolve(
        new Response(
          JSON.stringify({ token: "late-token-a", token_type: "bearer", expires_in: 3600 }),
          { status: 200, headers: { "Content-Type": "application/json" } },
        ),
      );
      await Promise.resolve();
    });

    await waitFor(() => {
      expect(screen.getByTestId("status")).toHaveTextContent("unauthenticated");
      expect(screen.getByTestId("username")).toHaveTextContent("none");
      expect(getStoredToken()).toBeNull();
    });
  });

  it("does not restore authenticated state when logout happens during pending profile load", async () => {
    setStoredSession("boot-token", 3600);
    const bootDef = createDeferred<Response>();
    vi.spyOn(globalThis, "fetch").mockReturnValue(bootDef.promise);

    render(
      <ToastProvider>
        <AuthProvider>
          <AuthProbe />
        </AuthProvider>
      </ToastProvider>,
    );

    expect(screen.getByTestId("status")).toHaveTextContent("initializing");
    fireEvent.click(screen.getByRole("button", { name: "Logout Now" }));

    await act(async () => {
      bootDef.resolve(
        new Response(JSON.stringify(USER_A), {
          status: 200,
          headers: { "Content-Type": "application/json" },
        }),
      );
      await Promise.resolve();
    });

    expect(screen.getByTestId("status")).toHaveTextContent("unauthenticated");
    expect(screen.getByTestId("username")).toHaveTextContent("none");
    expect(getStoredToken()).toBeNull();
  });

  it("does not repopulate user when logout happens during pending profile update", async () => {
    setStoredSession("active-token", 3600);
    const patchDef = createDeferred<Response>();
    vi.spyOn(globalThis, "fetch").mockImplementation((_input, init) => {
      if (init?.method === "PATCH") return patchDef.promise;
      return Promise.resolve(
        new Response(JSON.stringify(USER_A), {
          status: 200,
          headers: { "Content-Type": "application/json" },
        }),
      );
    });

    render(
      <ToastProvider>
        <AuthProvider>
          <AuthProbe />
        </AuthProvider>
      </ToastProvider>,
    );

    await waitFor(() => expect(screen.getByTestId("username")).toHaveTextContent("user_a"));
    fireEvent.click(screen.getByRole("button", { name: "Update Delhi" }));
    fireEvent.click(screen.getByRole("button", { name: "Logout Now" }));

    await act(async () => {
      patchDef.resolve(
        new Response(
          JSON.stringify({ ...USER_A, profile: { ...USER_A.profile, city: "Delhi" } }),
          { status: 200, headers: { "Content-Type": "application/json" } },
        ),
      );
      await Promise.resolve();
    });

    expect(screen.getByTestId("status")).toHaveTextContent("unauthenticated");
    expect(screen.getByTestId("username")).toHaveTextContent("none");
    expect(screen.getByTestId("city")).toHaveTextContent("none");
  });

  it("keeps the newer session when an old authenticated request returns 401 after a new login", async () => {
    const oldReqDef = createDeferred<Response>();
    setStoredSession("old-token", 3600);

    vi.spyOn(globalThis, "fetch").mockImplementation((input, init) => {
      const url = String(input);
      const authHeader = (init?.headers as Record<string, string> | undefined)?.Authorization;
      if (url.endsWith("/api/stale-check")) {
        return oldReqDef.promise;
      }
      if (url.endsWith("/api/me") && authHeader === "Bearer old-token") {
        return Promise.resolve(new Response(JSON.stringify(USER_A), { status: 200, headers: { "Content-Type": "application/json" } }));
      }
      if (url.endsWith("/api/auth/login")) {
        return Promise.resolve(new Response(JSON.stringify({ token: "new-token-b", token_type: "bearer", expires_in: 3600 }), { status: 200, headers: { "Content-Type": "application/json" } }));
      }
      if (url.endsWith("/api/me") && authHeader === "Bearer new-token-b") {
        return Promise.resolve(new Response(JSON.stringify(USER_B), { status: 200, headers: { "Content-Type": "application/json" } }));
      }
      return Promise.resolve(new Response(null, { status: 404 }));
    });

    render(
      <ToastProvider>
        <AuthProvider>
          <AuthProbe />
        </AuthProvider>
      </ToastProvider>,
    );

    await waitFor(() => expect(screen.getByTestId("username")).toHaveTextContent("user_a"));
    // Start an authenticated request tied to old-token
    const stalePromise = apiRequest("/api/stale-check");
    // Switch to User B
    fireEvent.click(screen.getByRole("button", { name: "Login B" }));
    await waitFor(() => {
      expect(screen.getByTestId("username")).toHaveTextContent("user_b");
      expect(getStoredToken()).toBe("new-token-b");
    });

    // Now the old request returns 401
    await act(async () => {
      oldReqDef.resolve(
        new Response(
          JSON.stringify({ error: { code: "UNAUTHENTICATED", message: "Old token expired", details: {} } }),
          { status: 401, headers: { "Content-Type": "application/json" } },
        ),
      );
      await expect(stalePromise).rejects.toThrow();
    });

    expect(screen.getByTestId("status")).toHaveTextContent("authenticated");
    expect(screen.getByTestId("username")).toHaveTextContent("user_b");
    expect(getStoredToken()).toBe("new-token-b");
  });

  it("lets the newer concurrent login win and discards the slower earlier login", async () => {
    const loginADef = createDeferred<Response>();
    const loginBDef = createDeferred<Response>();

    vi.spyOn(globalThis, "fetch").mockImplementation((input, init) => {
      const url = String(input);
      if (url.endsWith("/api/auth/login")) {
        const body = JSON.parse(String(init?.body ?? "{}"));
        return body.username === "user_a" ? loginADef.promise : loginBDef.promise;
      }
      const authHeader = (init?.headers as Record<string, string> | undefined)?.Authorization;
      if (url.endsWith("/api/me")) {
        const payload = authHeader === "Bearer tok-a" ? USER_A : USER_B;
        return Promise.resolve(new Response(JSON.stringify(payload), { status: 200, headers: { "Content-Type": "application/json" } }));
      }
      return Promise.resolve(new Response(null, { status: 404 }));
    });

    render(
      <ToastProvider>
        <AuthProvider>
          <AuthProbe />
        </AuthProvider>
      </ToastProvider>,
    );

    fireEvent.click(screen.getByRole("button", { name: "Login A" }));
    fireEvent.click(screen.getByRole("button", { name: "Login B" }));

    await act(async () => {
      loginBDef.resolve(
        new Response(JSON.stringify({ token: "tok-b", token_type: "bearer", expires_in: 3600 }), { status: 200, headers: { "Content-Type": "application/json" } }),
      );
      await Promise.resolve();
    });
    await waitFor(() => expect(screen.getByTestId("username")).toHaveTextContent("user_b"));

    await act(async () => {
      loginADef.resolve(
        new Response(JSON.stringify({ token: "tok-a", token_type: "bearer", expires_in: 3600 }), { status: 200, headers: { "Content-Type": "application/json" } }),
      );
      await Promise.resolve();
    });

    expect(screen.getByTestId("username")).toHaveTextContent("user_b");
    expect(getStoredToken()).toBe("tok-b");
  });

  it("handles successful registration followed by failed automatic login without retrying register", async () => {
    const fetchSpy = vi.spyOn(globalThis, "fetch").mockImplementation((input) => {
      const url = String(input);
      if (url.endsWith("/api/auth/register")) {
        return Promise.resolve(new Response(JSON.stringify({ user: USER_A }), { status: 201, headers: { "Content-Type": "application/json" } }));
      }
      if (url.endsWith("/api/auth/login")) {
        return Promise.resolve(
          new Response(
            JSON.stringify({ error: { code: "RATE_LIMITED", message: "Too many logins", details: {} } }),
            { status: 429, headers: { "Content-Type": "application/json" } },
          ),
        );
      }
      return Promise.resolve(new Response(null, { status: 404 }));
    });

    render(
      <ToastProvider>
        <AuthProvider>
          <MemoryRouter initialEntries={["/register"]}>
            <AppRoutes />
          </MemoryRouter>
        </AuthProvider>
      </ToastProvider>,
    );

    fireEvent.change(screen.getByLabelText("Username"), { target: { value: "new_diner" } });
    fireEvent.change(screen.getByLabelText("Password"), { target: { value: "ValidPass!123" } });
    fireEvent.click(screen.getByRole("button", { name: "Continue" }));
    expect(await screen.findByRole("heading", { name: "What fits your plate?" })).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Continue" }));
    expect(await screen.findByRole("heading", { name: "Make it yours." })).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Create my account" }));

    expect(await screen.findByText(/your account was created/i)).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "Go to Sign in" })).toHaveAttribute("href", "/login");
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
    expect(getStoredToken()).toBeNull();
    const regCalls = fetchSpy.mock.calls.filter(([u]) => String(u).endsWith("/api/auth/register"));
    expect(regCalls).toHaveLength(1);
    expect(new AccountCreatedSignInFailedError(null).name).toBe("AccountCreatedSignInFailedError");
  });
});
