/**
 * Session token storage helper.
 *
 * Security trade-off (documented explicitly in M7.1 report):
 * The backend currently issues HS256 bearer JWTs (default TTL 3600s) with no
 * HttpOnly refresh cookie or server logout endpoint. Storing the access token
 * in `sessionStorage` keeps it tab-scoped and cleared on browser-tab close
 * (safer than `localStorage`), while still surviving refreshes within the tab.
 * Memory-only fallback handles environments where `sessionStorage` is blocked.
 * Note: Any JavaScript running on the same origin (XSS) can still read
 * `sessionStorage`, so strict output escaping and minimal dependencies remain essential.
 */
const STORAGE_KEY = "tg_access_token";
const EXPIRY_KEY = "tg_access_expires_at";

let memoryToken: string | null = null;
let memoryExpiresAt: number | null = null;

function safeSessionStorage(): Storage | null {
  try {
    return typeof window !== "undefined" ? window.sessionStorage : null;
  } catch {
    return null;
  }
}

export function setStoredSession(token: string, expiresInSeconds: number): void {
  const expiresAt = Date.now() + Math.max(0, expiresInSeconds) * 1000;
  memoryToken = token;
  memoryExpiresAt = expiresAt;
  const store = safeSessionStorage();
  if (!store) return;
  try {
    store.setItem(STORAGE_KEY, token);
    store.setItem(EXPIRY_KEY, String(expiresAt));
  } catch {
    // Ignore storage quota / privacy mode errors; in-memory fallback remains active.
  }
}

export function getStoredToken(): string | null {
  const store = safeSessionStorage();
  let token = memoryToken;
  let expiresAt = memoryExpiresAt;

  if (store) {
    try {
      const storedToken = store.getItem(STORAGE_KEY);
      const storedExp = store.getItem(EXPIRY_KEY);
      if (storedToken) {
        token = storedToken;
        expiresAt = storedExp ? Number(storedExp) : null;
        memoryToken = token;
        memoryExpiresAt = expiresAt;
      }
    } catch {
      // Fall back to in-memory copy.
    }
  }

  if (!token) return null;
  if (expiresAt !== null && Number.isFinite(expiresAt) && Date.now() >= expiresAt) {
    clearStoredSession();
    return null;
  }
  return token;
}

export function clearStoredSession(): void {
  memoryToken = null;
  memoryExpiresAt = null;
  const store = safeSessionStorage();
  if (!store) return;
  try {
    store.removeItem(STORAGE_KEY);
    store.removeItem(EXPIRY_KEY);
  } catch {
    // Ignore storage removal errors.
  }
}
