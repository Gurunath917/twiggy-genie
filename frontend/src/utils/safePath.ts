const TRUSTED_ORIGIN = "https://twiggy-genie.local";
const DISALLOWED_PATHS = new Set(["/login", "/register"]);
const CONTROL_CHAR_RE = /[\u0000-\u001f\u007f]/;

function hasUnsafeEncodedToken(raw: string): boolean {
  let current = raw;
  for (let i = 0; i < 3; i += 1) {
    if (
      CONTROL_CHAR_RE.test(current) ||
      current.includes("\\") ||
      current.startsWith("//")
    ) {
      return true;
    }
    let decoded: string;
    try {
      decoded = decodeURIComponent(current);
    } catch {
      return true;
    }
    if (decoded === current) break;
    current = decoded;
  }
  return (
    CONTROL_CHAR_RE.test(current) ||
    current.includes("\\") ||
    current.startsWith("//")
  );
}

/**
 * Sanitize post-authentication redirect targets so only safe, same-origin
 * relative application paths are permitted (prevents open redirects, control-char
 * tricks, encoded escapes, and auth redirect loops).
 */
export function getSafeRedirectPath(candidate: unknown, fallback = "/"): string {
  if (typeof candidate !== "string") return fallback;
  const trimmed = candidate.trim();
  if (!trimmed || !trimmed.startsWith("/") || trimmed.startsWith("//")) {
    return fallback;
  }
  if (hasUnsafeEncodedToken(trimmed)) {
    return fallback;
  }

  let parsed: URL;
  try {
    parsed = new URL(trimmed, TRUSTED_ORIGIN);
  } catch {
    return fallback;
  }

  if (parsed.origin !== TRUSTED_ORIGIN) return fallback;
  if (parsed.username !== "" || parsed.password !== "") return fallback;

  const normalizedPath = parsed.pathname.replace(/\/+$/, "") || "/";
  if (DISALLOWED_PATHS.has(normalizedPath)) {
    return fallback;
  }

  const safeResult = `${parsed.pathname}${parsed.search}${parsed.hash}`;
  if (
    !safeResult.startsWith("/") ||
    safeResult.startsWith("//") ||
    safeResult.includes("\\") ||
    CONTROL_CHAR_RE.test(safeResult)
  ) {
    return fallback;
  }
  return safeResult;
}
