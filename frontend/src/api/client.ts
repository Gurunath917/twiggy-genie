import { ApiError, isAbortError, parseApiError } from "./errors";
import { getStoredToken } from "../state/tokenStorage";

export interface RequestOptions {
  method?: "GET" | "POST" | "PATCH" | "DELETE";
  body?: unknown;
  signal?: AbortSignal;
  /** Attach bearer token from storage when true (default: true). */
  auth?: boolean;
  /** Explicit token override for post-login verification without mutating storage first. */
  token?: string | null;
  headers?: Record<string, string>;
}

type UnauthorizedHandler = (failedToken: string | null) => void;

let unauthorizedHandler: UnauthorizedHandler | null = null;

export function registerUnauthorizedHandler(handler: UnauthorizedHandler | null): void {
  unauthorizedHandler = handler;
}

export function notifyUnauthorized(failedToken: string | null): void {
  if (unauthorizedHandler) {
    unauthorizedHandler(failedToken);
  }
}

export function getApiBaseUrl(): string {
  const configured = import.meta.env.VITE_API_BASE_URL;
  if (typeof configured === "string" && configured.trim()) {
    return configured.trim().replace(/\/+$/, "");
  }
  return "";
}

function buildUrl(path: string): string {
  const normalized = path.startsWith("/") ? path : `/${path}`;
  return `${getApiBaseUrl()}${normalized}`;
}

/**
 * Centralized typed Fetch client.
 * - Never logs credentials, authorization headers, or raw tokens.
 * - Never retries requests automatically (protects non-idempotent mutations).
 * - Never fabricates fallback responses on errors.
 */
export async function apiRequest<T>(path: string, options: RequestOptions = {}): Promise<T> {
  const method = options.method ?? "GET";
  const authEnabled = options.auth ?? true;
  const headers: Record<string, string> = {
    Accept: "application/json",
    ...(options.headers ?? {}),
  };

  if (options.body !== undefined) {
    headers["Content-Type"] = "application/json";
  }

  const token = options.token !== undefined ? options.token : authEnabled ? getStoredToken() : null;
  if (token) {
    headers["Authorization"] = `Bearer ${token}`;
  }

  let response: Response;
  try {
    response = await fetch(buildUrl(path), {
      method,
      headers,
      body: options.body !== undefined ? JSON.stringify(options.body) : undefined,
      signal: options.signal,
    });
  } catch (err) {
    if (isAbortError(err)) {
      throw err;
    }
    throw new ApiError(0, "NETWORK_ERROR", "Unable to reach the server. Please check your connection.");
  }

  if (response.status === 204) {
    return undefined as T;
  }

  let data: unknown = null;
  const contentType = response.headers.get("content-type") ?? "";
  if (contentType.includes("application/json")) {
    try {
      data = await response.json();
    } catch {
      data = null;
    }
  }

  if (!response.ok) {
    const apiErr = parseApiError(response.status, data);
    if (response.status === 401 && authEnabled && unauthorizedHandler && options.token === undefined) {
      unauthorizedHandler(token);
    }
    throw apiErr;
  }

  return data as T;
}
