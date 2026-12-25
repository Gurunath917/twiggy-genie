import { afterEach, describe, expect, it, vi } from "vitest";
import { apiRequest, registerUnauthorizedHandler } from "../api/client";
import { ApiError, getConsumerErrorMessage, parseApiError } from "../api/errors";
import {
  clearStoredSession,
  getStoredToken,
  setStoredSession,
} from "../state/tokenStorage";

describe("API client and error normalization", () => {
  afterEach(() => {
    vi.restoreAllMocks();
    registerUnauthorizedHandler(null);
    clearStoredSession();
  });

  it("attaches bearer authorization header when a session token exists", async () => {
    setStoredSession("synthetic-test-token", 3600);
    const fetchSpy = vi.spyOn(globalThis, "fetch").mockResolvedValue(
      new Response(JSON.stringify({ ok: true }), {
        status: 200,
        headers: { "Content-Type": "application/json" },
      }),
    );

    const res = await apiRequest<{ ok: boolean }>("/api/me");
    expect(res).toEqual({ ok: true });
    expect(fetchSpy).toHaveBeenCalledTimes(1);
    const init = fetchSpy.mock.calls[0][1] as RequestInit;
    expect((init.headers as Record<string, string>)["Authorization"]).toBe(
      "Bearer synthetic-test-token",
    );
  });

  it("omits authorization header for auth=false calls", async () => {
    setStoredSession("synthetic-test-token", 3600);
    const fetchSpy = vi.spyOn(globalThis, "fetch").mockResolvedValue(
      new Response(JSON.stringify({ token: "t", token_type: "bearer", expires_in: 3600 }), {
        status: 200,
        headers: { "Content-Type": "application/json" },
      }),
    );

    await apiRequest("/api/auth/login", {
      method: "POST",
      body: { username: "u", password: "password123" },
      auth: false,
    });
    const init = fetchSpy.mock.calls[0][1] as RequestInit;
    expect((init.headers as Record<string, string>)["Authorization"]).toBeUndefined();
  });

  it("never retries failed mutations automatically", async () => {
    const fetchSpy = vi.spyOn(globalThis, "fetch").mockRejectedValue(new TypeError("Failed to fetch"));
    await expect(
      apiRequest("/api/me", { method: "PATCH", body: { budget: 400 } }),
    ).rejects.toMatchObject({ code: "NETWORK_ERROR", status: 0 });
    expect(fetchSpy).toHaveBeenCalledTimes(1);
  });

  it("triggers unauthorized handler on 401 when auth is enabled", async () => {
    const onUnauthorized = vi.fn();
    registerUnauthorizedHandler(onUnauthorized);
    setStoredSession("expired-token", 3600);
    vi.spyOn(globalThis, "fetch").mockResolvedValue(
      new Response(
        JSON.stringify({ error: { code: "UNAUTHENTICATED", message: "Token expired.", details: {} } }),
        { status: 401, headers: { "Content-Type": "application/json" } },
      ),
    );

    await expect(apiRequest("/api/me")).rejects.toBeInstanceOf(ApiError);
    expect(onUnauthorized).toHaveBeenCalledTimes(1);
  });

  it("propagates AbortError cleanly without wrapping as NETWORK_ERROR", async () => {
    const abortErr = new DOMException("Aborted", "AbortError");
    vi.spyOn(globalThis, "fetch").mockRejectedValue(abortErr);
    const controller = new AbortController();
    controller.abort();

    await expect(apiRequest("/api/me", { signal: controller.signal })).rejects.toBe(abortErr);
  });

  it("parses error envelopes and maps consumer-friendly messages", () => {
    const parsed = parseApiError(429, {
      error: { code: "RATE_LIMITED", message: "Too many", details: {} },
    });
    expect(parsed.status).toBe(429);
    expect(parsed.code).toBe("RATE_LIMITED");
    expect(getConsumerErrorMessage("BUDGET_WARNING")).toContain("preferred budget");
    expect(getConsumerErrorMessage("ALLERGEN_VIOLATION")).toContain("allergen");
    expect(getConsumerErrorMessage("RESTAURANT_CLOSED")).toContain("closed");
  });

  it("expires stored session tokens automatically once TTL passes", () => {
    vi.useFakeTimers();
    try {
      setStoredSession("short-lived", 60);
      expect(getStoredToken()).toBe("short-lived");
      vi.advanceTimersByTime(61_000);
      expect(getStoredToken()).toBeNull();
    } finally {
      vi.useRealTimers();
    }
  });
});
