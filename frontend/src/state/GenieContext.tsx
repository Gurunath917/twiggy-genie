import {
  createContext,
  useCallback,
  useContext,
  useEffect,
  useMemo,
  useRef,
  useState,
  type ReactNode,
} from "react";
import {
  getChatErrorMessage,
  isValidRestaurantId,
  isValidUuid,
  streamChatTurn,
  validateChatMessageInput,
  type ChatDonePayload,
  type GenieSseEvent,
  type McpPreviewResult,
  type ToolStatus,
} from "../api/chat";
import { ApiError, isAbortError } from "../api/errors";
import type { CartResponse, OrderOut } from "../api/types";
import { useAuth } from "./AuthContext";
import { useCart } from "./CartContext";

const MUTATING_TOOLS = new Set([
  "add_to_cart",
  "preview_order",
  "place_order",
  "cancel_order",
]);

export interface GenieToolActivityItem {
  id: string;
  tool: string;
  status: "running" | ToolStatus;
  errorCode?: string;
}

export interface GenieKitchenSummary {
  restaurantId: string;
  isOpen?: boolean;
  dishCount?: number;
  returnedCount?: number;
  truncated?: boolean;
}

export interface GenieOrderUpdateItem {
  order: OrderOut;
  sourceTool: "place_order" | "cancel_order" | "unknown";
}

export interface GenieUserMessage {
  id: string;
  role: "user";
  text: string;
  createdAt: string;
}

export interface GenieAssistantMessage {
  id: string;
  role: "assistant";
  text: string;
  status: "streaming" | "complete" | "incomplete" | "error" | "cancelled";
  toolActivities: GenieToolActivityItem[];
  kitchenSummaries: GenieKitchenSummary[];
  cartSnapshot: CartResponse | null;
  previewReady: McpPreviewResult | null;
  orderUpdates: GenieOrderUpdateItem[];
  errorMessage: string | null;
  errorCode: string | null;
  terminal: ChatDonePayload | null;
  hasUncertainMutation: boolean;
  sawMutatingToolCall: boolean;
  hadInvalidFrame: boolean;
  createdAt: string;
}

export type GenieConversationMessage = GenieUserMessage | GenieAssistantMessage;

interface GenieContextValue {
  messages: GenieConversationMessage[];
  isBusy: boolean;
  draft: string;
  setDraft: (value: string) => void;
  composerError: string | null;
  clearComposerError: () => void;
  statusAnnouncement: string;
  sendMessage: (rawText: string) => Promise<boolean>;
  stopTurn: (reason?: "user" | "unmount") => void;
  stagePendingCraving: (text: string) => void;
  consumePendingCraving: () => string | null;
  clearVisibleConversation: () => void;
}

const GenieContext = createContext<GenieContextValue | null>(null);

let localIdSeq = 0;
function nextLocalId(prefix: string): string {
  localIdSeq += 1;
  return `${prefix}-${localIdSeq}`;
}

function generateOpaqueId(): string {
  if (typeof crypto !== "undefined" && typeof crypto.randomUUID === "function") {
    return crypto.randomUUID();
  }
  return `tg-${Date.now().toString(36)}-${Math.random().toString(36).slice(2, 14)}`;
}

function updateAssistantById(
  list: GenieConversationMessage[],
  assistantId: string,
  updater: (msg: GenieAssistantMessage) => GenieAssistantMessage,
): GenieConversationMessage[] {
  return list.map((item) =>
    item.id === assistantId && item.role === "assistant" ? updater(item) : item,
  );
}

/**
 * In-memory conversation state for the authenticated user's visible Genie thread.
 *
 * Known backend limitation: no GET /api/chat history endpoint exists today.
 * - Messages live strictly in React memory (never persisted in localStorage/sessionStorage).
 * - Clearing the visible thread clears ONLY this client view, NOT backend transcript context.
 * - No conversation IDs or fabricated reload histories are invented.
 */
export function GenieProvider({ children }: { children: ReactNode }) {
  const { status, user } = useAuth();
  const {
    getSessionEpoch,
    getActiveUserId,
    isCartMutating,
    setGenieTurnActive,
    setReconciliationPending,
    applyAuthoritativeCart,
    invalidatePendingConfirmation,
    notifyOrderUpdated,
    refreshCart,
  } = useCart();

  const isAuth = status === "authenticated" && user !== null;
  const userId = isAuth ? user.id : null;

  const [messages, setMessages] = useState<GenieConversationMessage[]>([]);
  const [isBusy, setIsBusy] = useState(false);
  const [draft, setDraft] = useState("");
  const [composerError, setComposerError] = useState<string | null>(null);
  const [statusAnnouncement, setStatusAnnouncement] = useState("");

  const chatEpochRef = useRef(0);
  const userIdRef = useRef(userId);
  const prevUserIdRef = useRef<string | null>(null);
  const pendingCravingRef = useRef<string | null>(null);
  const activeAbortRef = useRef<AbortController | null>(null);
  const activeAssistantIdRef = useRef<string | null>(null);
  const activeTurnMutatedRef = useRef(false);
  const activeTurnStopReasonRef = useRef<"user" | "unmount" | null>(null);
  const inFlightLockRef = useRef(false);
  const threadIdRef = useRef<string>(generateOpaqueId());
  const pendingApprovalChallengeRef = useRef<string | null>(null);
  const lastAnnRef = useRef("");

  userIdRef.current = userId;

  const announce = useCallback((text: string) => {
    const msg = text === lastAnnRef.current ? `${text}\u00A0` : text;
    lastAnnRef.current = msg;
    setStatusAnnouncement(msg);
  }, []);

  // Reset and abort immediately on logout, user switch, or provider unmount.
  // Pending homepage cravings survive ONLY the signed-out -> first sign-in transition
  // and are wiped on logout (non-null -> null) or user switch (A -> B).
  useEffect(() => {
    const prevUid = prevUserIdRef.current;
    prevUserIdRef.current = userId;
    const isSessionSwitchOrLogout = prevUid !== null && prevUid !== userId;
    if (isSessionSwitchOrLogout) {
      pendingCravingRef.current = null;
      setDraft("");
    }

    chatEpochRef.current += 1;
    activeAbortRef.current?.abort();
    activeAbortRef.current = null;
    activeAssistantIdRef.current = null;
    activeTurnMutatedRef.current = false;
    activeTurnStopReasonRef.current = null;
    inFlightLockRef.current = false;
    threadIdRef.current = generateOpaqueId();
    pendingApprovalChallengeRef.current = null;
    setGenieTurnActive(false);
    setReconciliationPending(false);
    setIsBusy(false);
    setMessages([]);
    setComposerError(null);
    setStatusAnnouncement("");

    return () => {
      chatEpochRef.current += 1;
      activeAbortRef.current?.abort();
      activeAbortRef.current = null;
      inFlightLockRef.current = false;
      setGenieTurnActive(false);
    };
  }, [userId, setGenieTurnActive, setReconciliationPending]);

  const stagePendingCraving = useCallback((text: string) => {
    const cleaned = text.trim();
    pendingCravingRef.current = cleaned || null;
  }, []);

  const consumePendingCraving = useCallback((): string | null => {
    const val = pendingCravingRef.current;
    pendingCravingRef.current = null;
    return val;
  }, []);

  const stopTurn = useCallback(
    (reason: "user" | "unmount" = "user") => {
      if (!activeAbortRef.current && !inFlightLockRef.current) return;
      activeTurnStopReasonRef.current = reason;
      activeAbortRef.current?.abort();
    },
    [],
  );

  const clearVisibleConversation = useCallback(() => {
    if (inFlightLockRef.current) return;
    threadIdRef.current = generateOpaqueId();
    pendingApprovalChallengeRef.current = null;
    setMessages([]);
    setComposerError(null);
    announce("Visible conversation cleared. Pending chat approval prompts were reset.");
  }, [announce]);

  const sendMessage = useCallback(
    async (rawText: string): Promise<boolean> => {
      const validationErr = validateChatMessageInput(rawText);
      if (validationErr) {
        setComposerError(validationErr);
        announce(validationErr);
        return false;
      }
      if (!userIdRef.current) {
        setComposerError("Please sign in to ask Genie.");
        return false;
      }
      if (isCartMutating()) {
        const busyMsg = "Your basket is currently updating. Please wait a moment before asking Genie.";
        setComposerError(busyMsg);
        announce(busyMsg);
        return false;
      }
      if (inFlightLockRef.current) {
        return false;
      }

      const message = rawText.trim();
      const chatEpoch = chatEpochRef.current;
      const sessionEpoch = getSessionEpoch();
      const activeUid = getActiveUserId();
      if (!activeUid) {
        setComposerError("Please sign in to ask Genie.");
        return false;
      }

      // Capture and consume the single-use challenge ID for this exact user action.
      const capturedChallengeId = pendingApprovalChallengeRef.current;
      pendingApprovalChallengeRef.current = null;
      const turnThreadId = threadIdRef.current;
      const turnIdempotencyKey = generateOpaqueId();

      // Synchronous turn lock prevents duplicate submissions before React re-renders.
      inFlightLockRef.current = true;
      activeTurnMutatedRef.current = false;
      activeTurnStopReasonRef.current = null;
      const controller = new AbortController();
      activeAbortRef.current = controller;

      const nowIso = new Date().toISOString();
      const userMsg: GenieUserMessage = {
        id: nextLocalId("u"),
        role: "user",
        text: message,
        createdAt: nowIso,
      };
      const assistantId = nextLocalId("a");
      activeAssistantIdRef.current = assistantId;
      const assistantPlaceholder: GenieAssistantMessage = {
        id: assistantId,
        role: "assistant",
        text: "",
        status: "streaming",
        toolActivities: [],
        kitchenSummaries: [],
        cartSnapshot: null,
        previewReady: null,
        orderUpdates: [],
        errorMessage: null,
        errorCode: null,
        terminal: null,
        hasUncertainMutation: false,
        sawMutatingToolCall: false,
        hadInvalidFrame: false,
        createdAt: nowIso,
      };

      setComposerError(null);
      setIsBusy(true);
      setGenieTurnActive(true, sessionEpoch);
      setMessages((prev) => [...prev, userMsg, assistantPlaceholder]);

      let sawMutatingToolCall = false;
      // Strict per-order-ID verified tool results for safe order_updated attribution.
      // Ambiguous (multiple operations on same order) or mismatched statuses stay "unknown".
      const orderOpsById = new Map<
        string,
        Array<{ tool: "place_order" | "cancel_order"; status: "PLACED" | "CANCELLED" }>
      >();
      let sawCartUpdated = false;
      let sawCartConflict = false;
      let sawUncertain = false;
      let sawErrorEvent = false;
      let sawTerminalDone = false;
      let lastErrorMessage: string | null = null;
      let donePayload: ChatDonePayload | null = null;
      let receivedChallengeId = "";
      let invalidFrameSeen = false;
      let invalidCommerceSeen = false;

      const isCurrentTurn = () =>
        chatEpoch === chatEpochRef.current &&
        sessionEpoch === getSessionEpoch() &&
        activeUid === getActiveUserId();

      const reconcileTurnCart = async () => {
        if (!isCurrentTurn()) return;
        setReconciliationPending(true, sessionEpoch);
        const reconciled = await refreshCart({
          expectedEpoch: sessionEpoch,
          expectedUserId: activeUid,
        });
        // If refreshCart succeeded it cleared reconciliationPending automatically.
        // If it failed, leave reconciliationPending=true so conflicting manual writes
        // remain blocked until a subsequent authoritative Refresh basket succeeds.
        void reconciled;
      };

      const handleEvent = (event: GenieSseEvent) => {
        // Strictly reject events arriving after the first valid terminal `done`.
        if (!isCurrentTurn() || sawTerminalDone) return;

        switch (event.type) {
          case "tool_call": {
            const isMutator = MUTATING_TOOLS.has(event.data.tool);
            if (isMutator) {
              sawMutatingToolCall = true;
              activeTurnMutatedRef.current = true;
            }
            const itemId = nextLocalId("t");
            setMessages((prev) =>
              updateAssistantById(prev, assistantId, (msg) => ({
                ...msg,
                sawMutatingToolCall: msg.sawMutatingToolCall || isMutator,
                toolActivities: [
                  ...msg.toolActivities,
                  { id: itemId, tool: event.data.tool, status: "running" },
                ],
              })),
            );
            break;
          }

          case "tool_result": {
            const { tool, ok, status: toolStatus, error_code, summary } = event.data;
            if (toolStatus === "unknown") {
              sawUncertain = true;
            }
            if (
              ok === true &&
              toolStatus === "ok" &&
              (tool === "place_order" || tool === "cancel_order") &&
              isValidUuid(summary.order_id)
            ) {
              const expectedStatus = tool === "place_order" ? "PLACED" : "CANCELLED";
              if (summary.status === expectedStatus) {
                const key = summary.order_id.toLowerCase();
                const list = orderOpsById.get(key) ?? [];
                list.push({ tool, status: expectedStatus });
                orderOpsById.set(key, list);
              }
            }
            // Extract ONLY verified summary fields emitted by backend mcp_adapter.py.
            let kitchenSummary: GenieKitchenSummary | null = null;
            if (tool === "get_menu" && toolStatus === "ok" && isValidRestaurantId(summary.restaurant_id)) {
              kitchenSummary = {
                restaurantId: summary.restaurant_id,
                isOpen: typeof summary.is_open === "boolean" ? summary.is_open : undefined,
                dishCount: typeof summary.count === "number" && Number.isInteger(summary.count) && summary.count >= 0 ? summary.count : undefined,
                returnedCount: typeof summary.returned === "number" && Number.isInteger(summary.returned) && summary.returned >= 0 ? summary.returned : undefined,
                truncated: typeof summary.truncated === "boolean" ? summary.truncated : undefined,
              };
            }

            setMessages((prev) =>
              updateAssistantById(prev, assistantId, (msg) => {
                // Mark the most recent matching running activity for this tool.
                let updated = false;
                const nextActivities = [...msg.toolActivities];
                for (let i = nextActivities.length - 1; i >= 0; i -= 1) {
                  if (nextActivities[i].tool === tool && nextActivities[i].status === "running") {
                    nextActivities[i] = {
                      ...nextActivities[i],
                      status: toolStatus,
                      errorCode: error_code,
                    };
                    updated = true;
                    break;
                  }
                }
                if (!updated) {
                  nextActivities.push({
                    id: nextLocalId("t"),
                    tool,
                    status: toolStatus,
                    errorCode: error_code,
                  });
                }

                const nextKitchens = kitchenSummary
                  ? [
                      ...msg.kitchenSummaries.filter((k) => k.restaurantId !== kitchenSummary!.restaurantId),
                      kitchenSummary,
                    ]
                  : msg.kitchenSummaries;

                return {
                  ...msg,
                  toolActivities: nextActivities,
                  kitchenSummaries: nextKitchens,
                  hasUncertainMutation: msg.hasUncertainMutation || toolStatus === "unknown",
                };
              }),
            );
            break;
          }

          case "cart_updated": {
            // Authoritative snapshot already persisted by backend; NEVER replay via REST POST.
            const applyResult = applyAuthoritativeCart(event.data, {
              expectedEpoch: sessionEpoch,
              expectedUserId: activeUid,
              rejectOlderVersion: true,
            });
            if (applyResult === "applied") {
              sawCartUpdated = true;
              setMessages((prev) =>
                updateAssistantById(prev, assistantId, (msg) => ({
                  ...msg,
                  cartSnapshot: event.data,
                })),
              );
            } else if (applyResult === "conflict") {
              // Conflicting equal-version snapshot rejected; mark uncertain and reconcile after turn.
              sawCartConflict = true;
            }
            // "stale" (strictly older version) is safely ignored without raising a conflict alarm.
            break;
          }

          case "confirmation_created": {
            // Emit MCP PreviewResult ONLY — never cast to OrderPreviewResponse, never record consent.
            invalidatePendingConfirmation(
              "A newer order review was prepared in Genie. Review your basket to generate a fresh confirmation in checkout.",
            );
            setMessages((prev) =>
              updateAssistantById(prev, assistantId, (msg) => ({
                ...msg,
                previewReady: event.data,
              })),
            );
            break;
          }

          case "order_updated": {
            // Never call recordVerifiedPlacement here — REST checkout owns that marker.
            notifyOrderUpdated(event.data, sessionEpoch);
            const key = event.data.id.toLowerCase();
            const ops = orderOpsById.get(key);
            let sourceTool: "place_order" | "cancel_order" | "unknown" = "unknown";
            if (ops && ops.length === 1 && ops[0].status === event.data.status) {
              sourceTool = ops[0].tool;
              orderOpsById.delete(key);
            } else if (ops && ops.length > 0) {
              // Multiple operations on the same order or status mismatch: treat attribution as ambiguous.
              orderOpsById.delete(key);
            }
            setMessages((prev) =>
              updateAssistantById(prev, assistantId, (msg) => ({
                ...msg,
                orderUpdates: [
                  ...msg.orderUpdates.filter((entry) => entry.order.id !== event.data.id),
                  { order: event.data, sourceTool },
                ],
              })),
            );
            break;
          }

          case "message_delta": {
            // Append public text immediately without fake typing delays or live-region spam.
            setMessages((prev) =>
              updateAssistantById(prev, assistantId, (msg) => ({
                ...msg,
                text: `${msg.text}${event.data.text}`,
              })),
            );
            break;
          }

          case "error": {
            sawErrorEvent = true;
            const friendly = getChatErrorMessage(event.data.error.code);
            lastErrorMessage = friendly;
            if (event.data.error.code === "MUTATION_OUTCOME_UNKNOWN") {
              sawUncertain = true;
            }
            setMessages((prev) =>
              updateAssistantById(prev, assistantId, (msg) => ({
                ...msg,
                errorCode: event.data.error.code,
                errorMessage: friendly,
                hasUncertainMutation:
                  msg.hasUncertainMutation || event.data.error.code === "MUTATION_OUTCOME_UNKNOWN",
              })),
            );
            break;
          }

          case "done": {
            sawTerminalDone = true;
            donePayload = event.data;
            receivedChallengeId = event.data.approval_challenge_id ?? "";
            if (
              event.data.outcome === "uncertain_mutation" ||
              event.data.response_mode === "unknown_mutation"
            ) {
              sawUncertain = true;
            }
            setMessages((prev) =>
              updateAssistantById(prev, assistantId, (msg) => ({
                ...msg,
                terminal: event.data,
                hasUncertainMutation:
                  msg.hasUncertainMutation ||
                  event.data.outcome === "uncertain_mutation" ||
                  event.data.response_mode === "unknown_mutation",
              })),
            );
            break;
          }
        }
      };

      try {
        const result = await streamChatTurn(message, {
          signal: controller.signal,
          idempotencyKey: turnIdempotencyKey,
          threadId: turnThreadId,
          approvalChallengeId: capturedChallengeId ?? undefined,
          onEvent: handleEvent,
          onInvalidFrame: (eventName) => {
            if (!isCurrentTurn() || sawTerminalDone) return;
            invalidFrameSeen = true;
            if (
              eventName === "cart_updated" ||
              eventName === "confirmation_created" ||
              eventName === "order_updated" ||
              eventName === "done"
            ) {
              invalidCommerceSeen = true;
            }
            setMessages((prev) =>
              updateAssistantById(prev, assistantId, (msg) => ({
                ...msg,
                hadInvalidFrame: true,
              })),
            );
          },
        });

        if (!isCurrentTurn()) return false;

        if (
          result.sawDone &&
          !result.sawMalformedTerminal &&
          receivedChallengeId
        ) {
          pendingApprovalChallengeRef.current = receivedChallengeId;
        }

        if (!result.sawDone || result.sawMalformedTerminal) {
          // Stream ended without a single valid terminal `done`: always treat as potentially
          // mutating even if no `tool_call` event arrived before disconnection.
          const incompleteMsg =
            "The connection ended before Genie completed cleanly. An immediate basket refresh cannot prove an action still in progress has finished; check your basket and order history before repeating any action.";
          setMessages((prev) =>
            updateAssistantById(prev, assistantId, (msg) => ({
              ...msg,
              status: "incomplete",
              hasUncertainMutation: true,
              errorCode:
                msg.errorCode ??
                (invalidFrameSeen || result.sawMalformedTerminal
                  ? "MALFORMED_STREAM"
                  : "STREAM_INTERRUPTED"),
              errorMessage: msg.errorMessage ?? incompleteMsg,
            })),
          );
          announce(incompleteMsg);
          await reconcileTurnCart();
          return false;
        }

        const finalDone = donePayload as ChatDonePayload | null;
        const isUncertainFinal =
          sawUncertain ||
          sawCartConflict ||
          invalidCommerceSeen ||
          result.sawInvalidCommerceEvent ||
          finalDone?.outcome === "uncertain_mutation" ||
          finalDone?.response_mode === "unknown_mutation";
        const isErrorFinal =
          !isUncertainFinal &&
          (sawErrorEvent || finalDone?.outcome === "provider_error" || invalidFrameSeen);

        const finalStatus: GenieAssistantMessage["status"] = isUncertainFinal
          ? "incomplete"
          : isErrorFinal
            ? "error"
            : "complete";

        setMessages((prev) =>
          updateAssistantById(prev, assistantId, (msg) => ({
            ...msg,
            status: finalStatus,
            hadInvalidFrame: msg.hadInvalidFrame || result.sawInvalidFrame,
            hasUncertainMutation: msg.hasUncertainMutation || isUncertainFinal,
            errorMessage:
              msg.errorMessage ??
              (invalidFrameSeen ? getChatErrorMessage("MALFORMED_STREAM") : null),
          })),
        );

        if (isUncertainFinal) {
          announce("Action outcome could not be confirmed. Check your basket or order history.");
          await reconcileTurnCart();
        } else if (isErrorFinal) {
          announce(lastErrorMessage ?? "Genie encountered an error completing your request.");
        } else if (sawCartUpdated) {
          announce("Genie finished and your basket was updated.");
        } else {
          announce("Genie finished responding.");
        }

        return finalStatus === "complete";
      } catch (err) {
        if (!isCurrentTurn()) return false;

        if (isAbortError(err)) {
          const stoppedReason = activeTurnStopReasonRef.current;
          // Frontend abort cannot prove whether the server started or finished a mutation
          // before the corresponding SSE event reached the client.
          const abortMsg =
            stoppedReason === "unmount"
              ? "Stopped listening when you left Genie. An action already in progress may still finish; check your basket or order history."
              : "Stopped listening. Actions already started were not automatically undone, and a quick basket refresh cannot rule out an update still in progress.";
          setMessages((prev) =>
            updateAssistantById(prev, assistantId, (msg) => ({
              ...msg,
              status: "cancelled",
              hasUncertainMutation: true,
              errorMessage: msg.errorMessage ?? abortMsg,
            })),
          );
          if (stoppedReason === "user") {
            announce(abortMsg);
          }
          await reconcileTurnCart();
          return false;
        }

        const code = err instanceof ApiError ? err.code : "INTERNAL_ERROR";
        const httpStatus = err instanceof ApiError ? err.status : undefined;
        const friendly = getChatErrorMessage(code, httpStatus);
        // Genuine pre-stream route rejections (401/409/422/503, or exact backend 404 NOT_FOUND /
        // 405 METHOD_NOT_ALLOWED) never started a turn or mutation. Ambiguous 404/405 codes, 0,
        // 500, 502, 504, and unexpected responses stay conservatively classified as uncertain.
        const isVerifiedRouteRejection =
          err instanceof ApiError &&
          ((httpStatus === 404 && code === "NOT_FOUND") ||
            (httpStatus === 405 && code === "METHOD_NOT_ALLOWED"));
        const isDefinitePreStream =
          err instanceof ApiError &&
          (httpStatus === 401 ||
            httpStatus === 409 ||
            httpStatus === 422 ||
            httpStatus === 503 ||
            isVerifiedRouteRejection) &&
          !sawMutatingToolCall;
        const mayHaveMutated = !isDefinitePreStream;

        setMessages((prev) =>
          updateAssistantById(prev, assistantId, (msg) => ({
            ...msg,
            status: mayHaveMutated ? "incomplete" : "error",
            hasUncertainMutation: msg.hasUncertainMutation || mayHaveMutated,
            errorCode: code,
            errorMessage: friendly,
          })),
        );
        announce(friendly);
        if (mayHaveMutated) {
          await reconcileTurnCart();
        }
        return false;
      } finally {
        if (chatEpoch === chatEpochRef.current) {
          inFlightLockRef.current = false;
          activeAbortRef.current = null;
          activeAssistantIdRef.current = null;
          activeTurnMutatedRef.current = false;
          activeTurnStopReasonRef.current = null;
          setIsBusy(false);
          setGenieTurnActive(false, sessionEpoch);
        }
      }
    },
    [
      announce,
      applyAuthoritativeCart,
      getActiveUserId,
      getSessionEpoch,
      invalidatePendingConfirmation,
      isCartMutating,
      notifyOrderUpdated,
      refreshCart,
      setGenieTurnActive,
      setReconciliationPending,
    ],
  );

  const clearComposerError = useCallback(() => setComposerError(null), []);

  const value = useMemo<GenieContextValue>(
    () => ({
      messages,
      isBusy,
      draft,
      setDraft,
      composerError,
      clearComposerError,
      statusAnnouncement,
      sendMessage,
      stopTurn,
      stagePendingCraving,
      consumePendingCraving,
      clearVisibleConversation,
    }),
    [
      messages,
      isBusy,
      draft,
      composerError,
      clearComposerError,
      statusAnnouncement,
      sendMessage,
      stopTurn,
      stagePendingCraving,
      consumePendingCraving,
      clearVisibleConversation,
    ],
  );

  return <GenieContext.Provider value={value}>{children}</GenieContext.Provider>;
}

export function useGenie(): GenieContextValue {
  const ctx = useContext(GenieContext);
  if (!ctx) {
    throw new Error("useGenie must be used inside GenieProvider.");
  }
  return ctx;
}
