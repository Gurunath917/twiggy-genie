/**
 * Typed client and strict runtime payload validators for POST /api/chat (SSE).
 *
 * Contract source of truth:
 * - backend/app/api/routes/chat.py
 * - backend/app/schemas/chat.py
 * - backend/app/agent/orchestrator.py
 * - backend/app/mcp/tools.py (PreviewResult)
 * - backend/app/schemas/cart.py (CartResponse)
 * - backend/app/schemas/order.py (OrderOut)
 *
 * Never uses native EventSource (POST + Authorization header required).
 * Never puts JWTs in URLs. Never retries failed or interrupted turns.
 * Never blindly casts arbitrary JSON into authoritative commerce objects.
 */

import { getApiBaseUrl, notifyUnauthorized } from "./client";
import { ApiError, isAbortError, parseApiError } from "./errors";
import { consumeSseStream, SseProtocolError, type RawSseFrame } from "./sse";
import type {
  CartItemOut,
  CartResponse,
  CartRestaurantOut,
  CartViolationOut,
  CartWarningOut,
  EtaSource,
  OrderOut,
  OrderStatus,
  VegType,
} from "./types";
import { getStoredToken } from "../state/tokenStorage";

export const MAX_CHAT_MESSAGE_CHARS = 2_000;

export const GENIE_TOOL_NAMES = [
  "search_restaurants",
  "get_menu",
  "add_to_cart",
  "view_cart",
  "preview_order",
  "place_order",
  "track_order",
  "cancel_order",
] as const;

export type GenieToolName = (typeof GENIE_TOOL_NAMES)[number];

export type ChatOutcome =
  | "final_answer"
  | "max_iterations"
  | "provider_error"
  | "uncertain_mutation";

export type ResponseMode =
  | "general"
  | "read_only"
  | "verified_mutation"
  | "rejected_mutation"
  | "unknown_mutation"
  | "unverified_action";

export type ToolStatus = "ok" | "rejected" | "unknown";

/** Exact MCP PreviewResult (omits restaurant, items[].name, and cart_version). */
export interface McpPreviewItem {
  dish_id: string;
  quantity: number;
  unit_price: number;
}

export interface McpPreviewResult {
  confirmation_id: string;
  order_fingerprint: string;
  consent_url: string;
  expires_at: string;
  expires_in_seconds: number;
  total_amount: number;
  eta_minutes: number;
  eta_source: EtaSource;
  eta_is_estimated: boolean;
  items: McpPreviewItem[];
  requires_second_confirmation: boolean;
  warnings: CartWarningOut[];
}

export interface ToolCallPayload {
  tool: string;
  args: Record<string, unknown>;
}

export interface ToolResultPayload {
  tool: string;
  ok: boolean;
  status: ToolStatus;
  summary: Record<string, unknown>;
  error_code?: string;
}

export interface MessageDeltaPayload {
  text: string;
}

export interface ChatErrorPayload {
  error: {
    code: string;
    message: string;
    details: Record<string, unknown>;
  };
}

export interface ChatDonePayload {
  turn_id: string;
  tool_calls: number;
  outcome: ChatOutcome;
  response_mode: ResponseMode;
  approval_challenge_id?: string;
}

export type GenieSseEvent =
  | { type: "tool_call"; data: ToolCallPayload }
  | { type: "tool_result"; data: ToolResultPayload }
  | { type: "cart_updated"; data: CartResponse }
  | { type: "confirmation_created"; data: McpPreviewResult }
  | { type: "order_updated"; data: OrderOut }
  | { type: "message_delta"; data: MessageDeltaPayload }
  | { type: "error"; data: ChatErrorPayload }
  | { type: "done"; data: ChatDonePayload };

export type ParsedSseEventResult =
  | { kind: "event"; event: GenieSseEvent }
  | { kind: "unknown"; eventName: string }
  | { kind: "invalid"; eventName: string; reason: "malformed_json" | "invalid_payload" };

const UUID_RE = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;
const RESTAURANT_ID_RE = /^R\d{3}$/;
const DISH_ID_RE = /^D\d{4}$/;
const HEX64_RE = /^[0-9a-f]{64}$/;

const VEG_TYPES = new Set<string>(["veg", "egg", "nonveg"]);
const ETA_SOURCES = new Set<string>(["user_coordinates", "city_centroid"]);
const ORDER_STATUSES = new Set<string>([
  "PLACED",
  "ACCEPTED",
  "PREPARING",
  "OUT_FOR_DELIVERY",
  "DELIVERED",
  "CANCELLED",
]);
const TOOL_STATUSES = new Set<string>(["ok", "rejected", "unknown"]);
const OUTCOMES = new Set<string>([
  "final_answer",
  "max_iterations",
  "provider_error",
  "uncertain_mutation",
]);
const RESPONSE_MODES = new Set<string>([
  "general",
  "read_only",
  "verified_mutation",
  "rejected_mutation",
  "unknown_mutation",
  "unverified_action",
]);

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

function isInt(value: unknown): value is number {
  return typeof value === "number" && Number.isInteger(value) && Number.isFinite(value);
}

function isNonNegInt(value: unknown): value is number {
  return isInt(value) && value >= 0;
}

function isNonEmptyString(value: unknown): value is string {
  return typeof value === "string" && value.length > 0;
}

export function isValidRestaurantId(value: unknown): value is string {
  return typeof value === "string" && RESTAURANT_ID_RE.test(value);
}

export function isValidDishId(value: unknown): value is string {
  return typeof value === "string" && DISH_ID_RE.test(value);
}

export function isValidUuid(value: unknown): value is string {
  return typeof value === "string" && UUID_RE.test(value);
}

function parseWarnings(raw: unknown): CartWarningOut[] | null {
  if (!Array.isArray(raw)) return null;
  const warnings: CartWarningOut[] = [];
  for (const item of raw) {
    if (!isRecord(item) || typeof item.code !== "string" || typeof item.message !== "string") {
      return null;
    }
    warnings.push({ code: item.code, message: item.message });
  }
  return warnings;
}

function parseViolations(raw: unknown): CartViolationOut[] | null {
  if (!Array.isArray(raw)) return null;
  const out: CartViolationOut[] = [];
  for (const item of raw) {
    if (
      !isRecord(item) ||
      typeof item.code !== "string" ||
      typeof item.message !== "string" ||
      !isRecord(item.details)
    ) {
      return null;
    }
    out.push({ code: item.code, message: item.message, details: item.details });
  }
  return out;
}

function parseCartRestaurant(raw: unknown): CartRestaurantOut | null | undefined {
  if (raw === null) return null;
  if (
    !isRecord(raw) ||
    !isValidRestaurantId(raw.id) ||
    !isNonEmptyString(raw.name) ||
    typeof raw.is_open !== "boolean"
  ) {
    return undefined;
  }
  return { id: raw.id, name: raw.name, is_open: raw.is_open };
}

function parseCartItem(raw: unknown): CartItemOut | null {
  if (
    !isRecord(raw) ||
    !isValidDishId(raw.dish_id) ||
    !isNonEmptyString(raw.name) ||
    !isNonNegInt(raw.quantity) ||
    raw.quantity < 1 ||
    !isNonNegInt(raw.unit_price) ||
    typeof raw.veg_type !== "string" ||
    !VEG_TYPES.has(raw.veg_type) ||
    !Array.isArray(raw.allergens) ||
    !raw.allergens.every((a) => typeof a === "string")
  ) {
    return null;
  }
  const violations = parseViolations(raw.violations);
  if (violations === null) return null;
  return {
    dish_id: raw.dish_id,
    name: raw.name,
    quantity: raw.quantity,
    unit_price: raw.unit_price,
    veg_type: raw.veg_type as VegType,
    allergens: raw.allergens as string[],
    violations,
  };
}

export function validateCartResponse(raw: unknown): CartResponse | null {
  if (!isRecord(raw)) return null;
  const restaurant = parseCartRestaurant(raw.restaurant);
  if (restaurant === undefined) return null;
  if (!Array.isArray(raw.items)) return null;
  const items: CartItemOut[] = [];
  for (const item of raw.items) {
    const parsed = parseCartItem(item);
    if (!parsed) return null;
    items.push(parsed);
  }
  const warnings = parseWarnings(raw.warnings);
  if (warnings === null) return null;
  if (!isNonNegInt(raw.subtotal) || !isNonNegInt(raw.version)) return null;
  return {
    restaurant,
    items,
    subtotal: raw.subtotal,
    warnings,
    version: raw.version,
  };
}

export function validateMcpPreviewResult(raw: unknown): McpPreviewResult | null {
  if (!isRecord(raw)) return null;
  if (
    !isValidUuid(raw.confirmation_id) ||
    typeof raw.order_fingerprint !== "string" ||
    !HEX64_RE.test(raw.order_fingerprint) ||
    !isNonEmptyString(raw.consent_url) ||
    !isNonEmptyString(raw.expires_at) ||
    Number.isNaN(Date.parse(raw.expires_at)) ||
    !isInt(raw.expires_in_seconds) ||
    !isNonNegInt(raw.total_amount) ||
    !isNonNegInt(raw.eta_minutes) ||
    typeof raw.eta_source !== "string" ||
    !ETA_SOURCES.has(raw.eta_source) ||
    typeof raw.eta_is_estimated !== "boolean" ||
    typeof raw.requires_second_confirmation !== "boolean" ||
    !Array.isArray(raw.items)
  ) {
    return null;
  }
  const items: McpPreviewItem[] = [];
  for (const item of raw.items) {
    if (
      !isRecord(item) ||
      !isValidDishId(item.dish_id) ||
      !isNonNegInt(item.quantity) ||
      item.quantity < 1 ||
      !isNonNegInt(item.unit_price)
    ) {
      return null;
    }
    items.push({
      dish_id: item.dish_id,
      quantity: item.quantity,
      unit_price: item.unit_price,
    });
  }
  const warnings = parseWarnings(raw.warnings);
  if (warnings === null) return null;
  return {
    confirmation_id: raw.confirmation_id,
    order_fingerprint: raw.order_fingerprint,
    consent_url: raw.consent_url,
    expires_at: raw.expires_at,
    expires_in_seconds: raw.expires_in_seconds,
    total_amount: raw.total_amount,
    eta_minutes: raw.eta_minutes,
    eta_source: raw.eta_source as EtaSource,
    eta_is_estimated: raw.eta_is_estimated,
    items,
    requires_second_confirmation: raw.requires_second_confirmation,
    warnings,
  };
}

export function validateOrderOut(raw: unknown): OrderOut | null {
  if (!isRecord(raw)) return null;
  if (
    !isValidUuid(raw.id) ||
    typeof raw.status !== "string" ||
    !ORDER_STATUSES.has(raw.status) ||
    !isValidRestaurantId(raw.restaurant_id) ||
    !isNonNegInt(raw.total_amount) ||
    !isNonNegInt(raw.eta_minutes) ||
    typeof raw.eta_source !== "string" ||
    !ETA_SOURCES.has(raw.eta_source) ||
    typeof raw.eta_is_estimated !== "boolean" ||
    !isNonEmptyString(raw.placed_at) ||
    Number.isNaN(Date.parse(raw.placed_at))
  ) {
    return null;
  }
  return {
    id: raw.id,
    status: raw.status as OrderStatus,
    restaurant_id: raw.restaurant_id,
    total_amount: raw.total_amount,
    eta_minutes: raw.eta_minutes,
    eta_source: raw.eta_source as EtaSource,
    eta_is_estimated: raw.eta_is_estimated,
    placed_at: raw.placed_at,
  };
}

export function parseGenieSseFrame(frame: RawSseFrame): ParsedSseEventResult {
  const known =
    frame.event === "tool_call" ||
    frame.event === "tool_result" ||
    frame.event === "cart_updated" ||
    frame.event === "confirmation_created" ||
    frame.event === "order_updated" ||
    frame.event === "message_delta" ||
    frame.event === "error" ||
    frame.event === "done";

  if (!known) {
    return { kind: "unknown", eventName: frame.event };
  }

  let parsed: unknown;
  try {
    parsed = JSON.parse(frame.data);
  } catch {
    return { kind: "invalid", eventName: frame.event, reason: "malformed_json" };
  }

  if (!isRecord(parsed)) {
    return { kind: "invalid", eventName: frame.event, reason: "invalid_payload" };
  }

  switch (frame.event) {
    case "tool_call": {
      if (!isNonEmptyString(parsed.tool) || !isRecord(parsed.args)) {
        return { kind: "invalid", eventName: frame.event, reason: "invalid_payload" };
      }
      return {
        kind: "event",
        event: { type: "tool_call", data: { tool: parsed.tool, args: parsed.args } },
      };
    }
    case "tool_result": {
      if (
        !isNonEmptyString(parsed.tool) ||
        typeof parsed.ok !== "boolean" ||
        typeof parsed.status !== "string" ||
        !TOOL_STATUSES.has(parsed.status) ||
        !isRecord(parsed.summary) ||
        (parsed.error_code !== undefined && typeof parsed.error_code !== "string")
      ) {
        return { kind: "invalid", eventName: frame.event, reason: "invalid_payload" };
      }
      const data: ToolResultPayload = {
        tool: parsed.tool,
        ok: parsed.ok,
        status: parsed.status as ToolStatus,
        summary: parsed.summary,
      };
      if (typeof parsed.error_code === "string") {
        data.error_code = parsed.error_code;
      }
      return { kind: "event", event: { type: "tool_result", data } };
    }
    case "cart_updated": {
      const cart = validateCartResponse(parsed);
      if (!cart) {
        return { kind: "invalid", eventName: frame.event, reason: "invalid_payload" };
      }
      return { kind: "event", event: { type: "cart_updated", data: cart } };
    }
    case "confirmation_created": {
      const preview = validateMcpPreviewResult(parsed);
      if (!preview) {
        return { kind: "invalid", eventName: frame.event, reason: "invalid_payload" };
      }
      return { kind: "event", event: { type: "confirmation_created", data: preview } };
    }
    case "order_updated": {
      const order = validateOrderOut(parsed);
      if (!order) {
        return { kind: "invalid", eventName: frame.event, reason: "invalid_payload" };
      }
      return { kind: "event", event: { type: "order_updated", data: order } };
    }
    case "message_delta": {
      if (typeof parsed.text !== "string") {
        return { kind: "invalid", eventName: frame.event, reason: "invalid_payload" };
      }
      return { kind: "event", event: { type: "message_delta", data: { text: parsed.text } } };
    }
    case "error": {
      const env = parsed.error;
      if (!isRecord(env) || typeof env.code !== "string" || typeof env.message !== "string") {
        return { kind: "invalid", eventName: frame.event, reason: "invalid_payload" };
      }
      return {
        kind: "event",
        event: {
          type: "error",
          data: {
            error: {
              code: env.code,
              message: env.message,
              details: isRecord(env.details) ? env.details : {},
            },
          },
        },
      };
    }
    case "done": {
      if (
        !isNonEmptyString(parsed.turn_id) ||
        !isNonNegInt(parsed.tool_calls) ||
        typeof parsed.outcome !== "string" ||
        !OUTCOMES.has(parsed.outcome) ||
        typeof parsed.response_mode !== "string" ||
        !RESPONSE_MODES.has(parsed.response_mode)
      ) {
        return { kind: "invalid", eventName: frame.event, reason: "invalid_payload" };
      }
      const doneData: ChatDonePayload = {
        turn_id: parsed.turn_id,
        tool_calls: parsed.tool_calls,
        outcome: parsed.outcome as ChatOutcome,
        response_mode: parsed.response_mode as ResponseMode,
      };
      if (isValidUuid(parsed.approval_challenge_id)) {
        doneData.approval_challenge_id = parsed.approval_challenge_id;
      }
      return {
        kind: "event",
        event: {
          type: "done",
          data: doneData,
        },
      };
    }
    default:
      return { kind: "unknown", eventName: frame.event };
  }
}

export function validateChatMessageInput(raw: string): string | null {
  if (raw.includes("\u0000")) {
    return "Your message contains an unsupported character.";
  }
  const trimmed = raw.trim();
  if (!trimmed) {
    return "Enter a message for Genie before sending.";
  }
  if (trimmed.length > MAX_CHAT_MESSAGE_CHARS) {
    return `Messages can be at most ${MAX_CHAT_MESSAGE_CHARS.toLocaleString("en-IN")} characters.`;
  }
  return null;
}

export interface StreamChatResult {
  sawDone: boolean;
  sawMalformedTerminal: boolean;
  sawPostTerminalEvent: boolean;
  sawInvalidFrame: boolean;
  sawInvalidCommerceEvent: boolean;
  invalidEventName: string | null;
}

const COMMERCE_EVENT_NAMES = new Set([
  "cart_updated",
  "confirmation_created",
  "order_updated",
]);

export interface StreamChatOptions {
  signal: AbortSignal;
  onEvent: (event: GenieSseEvent) => void;
  onInvalidFrame?: (eventName: string, reason: "malformed_json" | "invalid_payload") => void;
  idempotencyKey?: string;
  threadId?: string;
  approvalChallengeId?: string;
}

/**
 * Customer-friendly error copy for backend chat/LLM/SSE error codes.
 * Never surfaces raw provider messages, stack traces, or credentials.
 */
export function getChatErrorMessage(code: string, status?: number): string {
  switch (code) {
    case "MISSING_CONFIGURATION":
      return "Genie isn't configured right now. You can continue browsing kitchens and placing orders manually.";
    case "AUTHENTICATION":
      return "Genie couldn't connect to its assistant service right now. Please try again later or browse kitchens directly.";
    case "RATE_LIMITED":
      return "Genie is temporarily busy due to request limits. Please wait a moment before sending another message.";
    case "TIMEOUT":
      return "Genie took too long to respond. Any verified actions shown above remain recorded; check your basket or orders before trying again.";
    case "CONNECTION":
    case "PROVIDER_SERVER":
    case "SERVICE_UNAVAILABLE":
    case "DATABASE_UNAVAILABLE":
      return "Genie is temporarily unavailable. You can still browse kitchens, menus, your basket, and orders normally.";
    case "NOT_FOUND":
    case "METHOD_NOT_ALLOWED":
      return "Genie is temporarily unavailable. You can still browse kitchens and manage your basket.";
    case "INVALID_RESPONSE":
    case "STREAM_INTERRUPTED":
    case "TRUNCATED":
    case "INVALID_TOOL_CALL":
    case "UNKNOWN_TOOL":
    case "DUPLICATE_TOOL_CALL_ID":
    case "MALFORMED_STREAM":
    case "STREAM_TOO_LARGE":
      return "Genie returned an incomplete or unexpected response. Please check your basket or order history before trying again.";
    case "TOOL_LIMIT_EXCEEDED":
    case "MAX_ITERATIONS":
      return "Genie reached the step limit for this request. Review any verified actions shown above and send a narrower follow-up if needed.";
    case "MUTATION_OUTCOME_UNKNOWN":
      return "We couldn't confirm whether that action went through. Do not retry automatically — check your basket or order history first.";
    case "CONFLICT":
      return "Another Genie request is already in progress. Please wait for it to finish before sending a new message.";
    case "VALIDATION":
      return "That message couldn't be sent. Keep it non-empty and under 2,000 characters.";
    case "UNAUTHENTICATED":
      return "Your session has expired. Please sign in again.";
    case "NETWORK_ERROR":
      return "The connection to Genie was interrupted. Check your basket or orders before trying again.";
    default:
      if (status === 401) return "Your session has expired. Please sign in again.";
      if (status === 409) {
        return "Another Genie request is already in progress. Please wait for it to finish.";
      }
      if (status === 422) {
        return "That message couldn't be sent. Keep it non-empty and under 2,000 characters.";
      }
      if (status === 503) {
        return "Genie is temporarily unavailable. You can continue browsing kitchens normally.";
      }
      return "Genie couldn't complete this request. Please check your basket or orders before trying again.";
  }
}

export async function streamChatTurn(
  message: string,
  options: StreamChatOptions,
): Promise<StreamChatResult> {
  const validationError = validateChatMessageInput(message);
  if (validationError) {
    throw new ApiError(422, "VALIDATION", validationError);
  }
  const normalized = message.trim();
  const token = getStoredToken();
  if (!token) {
    notifyUnauthorized(null);
    throw new ApiError(401, "UNAUTHENTICATED", "Your session has expired. Please sign in again.");
  }

  const requestHeaders: Record<string, string> = {
    Accept: "text/event-stream",
    "Content-Type": "application/json",
    Authorization: `Bearer ${token}`,
  };
  if (options.idempotencyKey) {
    requestHeaders["Idempotency-Key"] = options.idempotencyKey;
  }
  if (options.threadId) {
    requestHeaders["X-Genie-Thread-Id"] = options.threadId;
  }
  if (options.approvalChallengeId) {
    requestHeaders["X-Approval-Challenge"] = options.approvalChallengeId;
  }

  let response: Response;
  try {
    response = await fetch(`${getApiBaseUrl()}/api/chat`, {
      method: "POST",
      headers: requestHeaders,
      body: JSON.stringify({ message: normalized }),
      signal: options.signal,
    });
  } catch (err) {
    if (isAbortError(err)) throw err;
    throw new ApiError(0, "NETWORK_ERROR", getChatErrorMessage("NETWORK_ERROR"));
  }

  if (!response.ok) {
    let body: unknown = null;
    const ct = response.headers.get("content-type") ?? "";
    if (ct.includes("application/json")) {
      try {
        body = await response.json();
      } catch {
        body = null;
      }
    }
    const apiErr = parseApiError(response.status, body);
    if (response.status === 401) {
      notifyUnauthorized(token);
    }
    throw apiErr;
  }

  const contentType = response.headers.get("content-type") ?? "";
  if (!contentType.toLowerCase().includes("text/event-stream") || !response.body) {
    throw new ApiError(502, "MALFORMED_STREAM", getChatErrorMessage("MALFORMED_STREAM"));
  }

  let sawDone = false;
  let sawMalformedTerminal = false;
  let sawPostTerminalEvent = false;
  let sawInvalidFrame = false;
  let sawInvalidCommerceEvent = false;
  let invalidEventName: string | null = null;

  try {
    await consumeSseStream(response.body, {
      signal: options.signal,
      onFrame: (frame) => {
        // Strictly ignore any frames emitted after the first valid terminal `done`.
        if (sawDone) {
          sawPostTerminalEvent = true;
          return;
        }
        const result = parseGenieSseFrame(frame);
        if (result.kind === "invalid") {
          sawInvalidFrame = true;
          invalidEventName = result.eventName;
          if (result.eventName === "done") {
            sawMalformedTerminal = true;
          }
          if (COMMERCE_EVENT_NAMES.has(result.eventName)) {
            sawInvalidCommerceEvent = true;
          }
          options.onInvalidFrame?.(result.eventName, result.reason);
          return;
        }
        if (result.kind === "unknown") {
          // Ignore unrecognized server events safely; never treat as commerce success.
          return;
        }
        if (result.event.type === "done") {
          // A malformed terminal event earlier in the stream cannot be superseded by a later `done`.
          if (sawMalformedTerminal) {
            sawPostTerminalEvent = true;
            return;
          }
          sawDone = true;
        }
        options.onEvent(result.event);
      },
    });
  } catch (err) {
    if (isAbortError(err)) throw err;
    if (err instanceof SseProtocolError) {
      throw new ApiError(502, err.code, getChatErrorMessage(err.code));
    }
    throw new ApiError(0, "STREAM_INTERRUPTED", getChatErrorMessage("STREAM_INTERRUPTED"));
  }

  return {
    sawDone,
    sawMalformedTerminal,
    sawPostTerminalEvent,
    sawInvalidFrame,
    sawInvalidCommerceEvent,
    invalidEventName,
  };
}
