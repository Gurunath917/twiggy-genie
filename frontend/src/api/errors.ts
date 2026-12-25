export class ApiError extends Error {
  readonly status: number;
  readonly code: string;
  readonly details: Record<string, unknown>;

  constructor(
    status: number,
    code: string,
    message: string,
    details: Record<string, unknown> = {},
  ) {
    super(message);
    this.name = "ApiError";
    this.status = status;
    this.code = code;
    this.details = details;
  }
}

export function isAbortError(err: unknown): boolean {
  return err instanceof DOMException
    ? err.name === "AbortError"
    : err instanceof Error && err.name === "AbortError";
}

export function parseApiError(status: number, body: unknown): ApiError {
  if (
    body &&
    typeof body === "object" &&
    "error" in body &&
    body.error &&
    typeof body.error === "object"
  ) {
    const env = body.error as {
      code?: unknown;
      message?: unknown;
      details?: unknown;
    };
    const code = typeof env.code === "string" ? env.code : "INTERNAL_ERROR";
    const message =
      typeof env.message === "string" && env.message.trim()
        ? env.message
        : getConsumerErrorMessage(code, status);
    const details =
      env.details && typeof env.details === "object" && !Array.isArray(env.details)
        ? (env.details as Record<string, unknown>)
        : {};
    return new ApiError(status, code, message, details);
  }

  return new ApiError(status, status === 401 ? "UNAUTHENTICATED" : "INTERNAL_ERROR", getConsumerErrorMessage("", status));
}

export function getConsumerErrorMessage(code: string, status?: number): string {
  switch (code) {
    case "UNAUTHENTICATED":
      return "Your session has expired or those credentials didn't match. Please sign in again.";
    case "FORBIDDEN":
      return "You don't have permission to access this resource.";
    case "CONFLICT":
      return "That username is already taken. Try a different username.";
    case "RATE_LIMITED":
      return "Too many attempts in a short time. Please wait a minute and try again.";
    case "VALIDATION":
      return "Please check the highlighted fields and try again.";
    case "DATABASE_UNAVAILABLE":
      return "We're having trouble reaching the kitchen service right now. Please try again shortly.";
    case "NETWORK_ERROR":
      return "Unable to connect right now. Check your connection and try again.";
    case "BUDGET_WARNING":
      return "This selection is above your preferred budget.";
    case "ALLERGEN_VIOLATION":
      return "This dish contains an allergen you've selected.";
    case "DIET_VIOLATION":
      return "This dish doesn't match your dietary preferences.";
    case "RESTAURANT_CLOSED":
      return "This kitchen is currently closed.";
    case "RESTAURANT_NOT_FOUND":
      return "We couldn't find that kitchen. It may no longer be listed.";
    case "DISH_NOT_FOUND":
      return "We couldn't find that dish. It may have been removed.";
    case "ORDER_NOT_FOUND":
      return "We couldn't find that order.";
    case "CART_RESTAURANT_MISMATCH":
      return "Your basket currently has items from another kitchen.";
    case "EMPTY_CART":
      return "Your basket is empty. Add a dish before checking out.";
    case "QUANTITY_LIMIT":
      return "You can order up to 50 portions of a single dish.";
    case "CONFIRMATION_INVALID":
      return "This order review is no longer valid. Please review your basket again.";
    case "CONFIRMATION_EXPIRED":
      return "This order review has expired. Please review your basket to get an updated total.";
    case "CONFIRMATION_REPLAYED":
      return "This order review has already been used. Check your orders before trying again.";
    case "CONFIRMATION_STALE":
      return "Prices, preferences, or basket details changed. Please review your basket again.";
    case "CART_CHANGED":
      return "Your basket changed after this review was created. Please review your basket again.";
    case "CONSENT_REQUIRED":
      return "Please confirm your order details before placing the order.";
    case "SECOND_CONSENT_REQUIRED":
      return "Please complete the second confirmation for orders above ₹2,000.";
    case "CONSENT_ALREADY_RECORDED":
      return "This confirmation step has already been recorded.";
    case "INVALID_STATE_TRANSITION":
      return "This order can no longer be cancelled because its status has changed.";
    case "NOT_FOUND":
      return "We couldn't find what you were looking for.";
    default:
      if (status === 401) {
        return "Your session has expired. Please sign in again.";
      }
      if (status === 429) {
        return "Too many attempts in a short time. Please wait a minute and try again.";
      }
      if (status === 503) {
        return "We're having trouble reaching the kitchen service right now. Please try again shortly.";
      }
      return "Something went wrong on our side. Please try again.";
  }
}

export function toFriendlyError(err: unknown): string {
  if (err instanceof ApiError) {
    if (err.code === "CONFLICT") {
      return "That username is already taken. Try a different username.";
    }
    if (err.code === "UNAUTHENTICATED" && err.status === 401) {
      return "Invalid username or password, or your session has expired.";
    }
    return getConsumerErrorMessage(err.code, err.status) || err.message;
  }
  if (err instanceof Error && err.message) {
    return getConsumerErrorMessage("NETWORK_ERROR");
  }
  return "Something went wrong on our side. Please try again.";
}
