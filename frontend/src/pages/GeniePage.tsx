import { useEffect, useRef, useState } from "react";
import { Link, useSearchParams } from "react-router-dom";
import { MAX_CHAT_MESSAGE_CHARS } from "../api/chat";
import { useAuth } from "../state/AuthContext";
import { useDocumentTitle } from "../hooks/useDocumentTitle";
import { useCart } from "../state/CartContext";
import { useGenie, type GenieAssistantMessage } from "../state/GenieContext";
import { SafeMessageText } from "../utils/safeText";
import { GenieCompanionPanel } from "../components/genie/GenieCompanionPanel";
import { GenieComposer } from "../components/genie/GenieComposer";
import {
  GenieOrderCard,
  GeniePreviewReadyCard,
} from "../components/genie/GenieCommerceCards";
import {
  GenieCartUpdateCard,
  GenieKitchenSummaries,
} from "../components/genie/GenieRecommendations";
import { GenieToolActivity } from "../components/genie/GenieToolActivity";
import { GenieWelcome } from "../components/genie/GenieWelcome";
import { Badge } from "../components/ui/Badge";
import { Button } from "../components/ui/Button";
import { BasketIcon, ClocheIcon, InfoIcon, RefreshIcon } from "../components/ui/Icons";

function AssistantStatusBadge({ msg }: { msg: GenieAssistantMessage }) {
  if (msg.status === "streaming") return null;
  if (msg.hasUncertainMutation || msg.terminal?.response_mode === "unknown_mutation") {
    return <Badge tone="warn">Unconfirmed action</Badge>;
  }
  if (msg.status === "incomplete") {
    return <Badge tone="warn">Incomplete</Badge>;
  }
  if (msg.status === "cancelled") {
    return <Badge tone="neutral">Stopped</Badge>;
  }
  if (msg.status === "error") {
    return <Badge tone="err">Could not finish</Badge>;
  }
  switch (msg.terminal?.response_mode) {
    case "verified_mutation":
      return <Badge tone="safe">Verified update</Badge>;
    case "rejected_mutation":
      return <Badge tone="warn">Action not completed</Badge>;
    case "unverified_action":
      return <Badge tone="neutral">No action performed</Badge>;
    default:
      return null;
  }
}

export function GeniePage() {
  useDocumentTitle("Genie Concierge | Twiggy Genie");
  const { user } = useAuth();
  const { itemCount, refreshCart } = useCart();
  const {
    messages,
    isBusy,
    draft,
    setDraft,
    composerError,
    clearComposerError,
    statusAnnouncement,
    consumePendingCraving,
    sendMessage,
    stopTurn,
    clearVisibleConversation,
  } = useGenie();
  const [searchParams, setSearchParams] = useSearchParams();

  const composerRef = useRef<HTMLTextAreaElement>(null);
  const threadEndRef = useRef<HTMLDivElement>(null);
  const transferredRef = useRef(false);
  const [infoOpen, setInfoOpen] = useState(false);

  // Safely consume in-memory homepage craving ONCE (never via URL query params).
  // Strip any accidental legacy ?q= query parameter without placing it into state or submitting it.
  useEffect(() => {
    if (searchParams.has("q")) {
      const next = new URLSearchParams(searchParams);
      next.delete("q");
      setSearchParams(next, { replace: true });
    }
  }, [searchParams, setSearchParams]);

  useEffect(() => {
    if (transferredRef.current) return;
    const pending = consumePendingCraving();
    if (!pending) return;
    transferredRef.current = true;
    const cleaned = pending.trim().slice(0, MAX_CHAT_MESSAGE_CHARS);
    if (cleaned) {
      setDraft(cleaned);
      clearComposerError();
      composerRef.current?.focus();
    }
  }, [consumePendingCraving, setDraft, clearComposerError]);

  // Abort any in-flight stream when leaving the Genie workspace.
  useEffect(() => {
    return () => {
      stopTurn("unmount");
    };
  }, [stopTurn]);

  // Scroll smoothly to newly started turns without hijacking reading on every delta.
  const msgCount = messages.length;
  useEffect(() => {
    if (msgCount === 0) return;
    const prefersReduced =
      typeof window.matchMedia === "function" &&
      window.matchMedia("(prefers-reduced-motion: reduce)").matches;
    threadEndRef.current?.scrollIntoView?.({
      behavior: prefersReduced ? "auto" : "smooth",
      block: "end",
    });
  }, [msgCount]);

  if (!user) return null;

  const handleSubmit = async (text: string) => {
    const trimmed = text.trim();
    const okToClear = trimmed.length > 0 && trimmed.length <= MAX_CHAT_MESSAGE_CHARS && !text.includes("\u0000");
    if (okToClear && !isBusy) {
      setDraft("");
    }
    await sendMessage(text);
  };

  const handleStarterSelect = (prompt: string) => {
    if (isBusy) return;
    setDraft("");
    void sendMessage(prompt);
  };

  return (
    <div className="tg-genie-shell">
      <div className="tg-genie-main-col">
        <div className="tg-genie-subhead">
          <div className="tg-genie-subhead-left">
            <span className="tg-genie-avatar-sm" aria-hidden="true">
              <ClocheIcon width="15" height="15" />
            </span>
            <span className="tg-genie-subhead-title">Genie Concierge</span>
            <span className="tg-hint tg-genie-subhead-note">
              Saved preferences · Explicit checkout approval
            </span>
          </div>
          <div className="tg-genie-subhead-actions">
            <button
              type="button"
              className="tg-icon-btn tg-genie-info-btn"
              aria-label="Conversation history information"
              aria-expanded={infoOpen}
              aria-controls="genie-session-info"
              onClick={() => setInfoOpen((prev) => !prev)}
            >
              <InfoIcon />
            </button>
            {messages.length > 0 && (
              <Button
                variant="quiet"
                size="sm"
                disabled={isBusy}
                onClick={clearVisibleConversation}
              >
                Clear view
              </Button>
            )}
            <Link
              to="/basket"
              className="tg-btn tg-btn-sm tg-genie-mob-basket"
              aria-label={`Open basket (${itemCount} items)`}
            >
              <BasketIcon />
              <span className="num">{itemCount}</span>
            </Link>
          </div>
        </div>

        {infoOpen && (
          <div id="genie-session-info" className="tg-genie-session-banner" role="status">
            <span>
              Visible messages are kept in this browser tab only. Clearing the view does not reset saved conversation context.
            </span>
            <button
              type="button"
              className="tg-btn tg-btn-quiet tg-btn-sm"
              onClick={() => setInfoOpen(false)}
            >
              Got it
            </button>
          </div>
        )}

        <div className="tg-genie-thread" role="log" aria-live="off" aria-label="Genie conversation">
          <div className="tg-genie-thread-inner">
            {messages.length === 0 ? (
              <GenieWelcome
                profile={user.profile}
                disabled={isBusy}
                onSelectPrompt={handleStarterSelect}
              />
            ) : (
              <>
                {messages.map((msg) => {
                  if (msg.role === "user") {
                    return (
                      <div key={msg.id} className="tg-genie-user-row">
                        <div className="tg-genie-user-bubble">{msg.text}</div>
                      </div>
                    );
                  }

                  return (
                    <article
                      key={msg.id}
                      className="tg-genie-assistant-turn"
                      aria-label="Genie response"
                    >
                      <div className="tg-genie-assistant-head">
                        <span className="tg-genie-avatar-sm" aria-hidden="true">
                          <ClocheIcon width="14" height="14" />
                        </span>
                        <span className="tg-genie-assistant-label">Genie</span>
                        <AssistantStatusBadge msg={msg} />
                      </div>

                      <GenieToolActivity activities={msg.toolActivities} />

                      {msg.status === "streaming" && !msg.text && (
                        <p className="tg-genie-pending">
                          <span className="tg-spinner" aria-hidden="true" />
                          <span>
                            {msg.toolActivities.some((a) => a.status === "running")
                              ? "Checking live kitchen details…"
                              : "Preparing your answer…"}
                          </span>
                        </p>
                      )}

                      {msg.text && <SafeMessageText text={msg.text} />}

                      <GenieKitchenSummaries summaries={msg.kitchenSummaries} />

                      {msg.cartSnapshot && <GenieCartUpdateCard cart={msg.cartSnapshot} />}

                      {msg.previewReady && (
                        <GeniePreviewReadyCard
                          preview={msg.previewReady}
                          genieBusy={isBusy}
                        />
                      )}

                      {msg.orderUpdates.map((entry) => (
                        <GenieOrderCard key={entry.order.id} entry={entry} />
                      ))}

                      {msg.hasUncertainMutation && (
                        <div className="tg-callout tg-callout-warn tg-genie-turn-callout" role="alert">
                          <div>
                            <strong>We couldn&apos;t confirm whether the action finished.</strong> Refresh your basket and check your orders before trying again. A refresh may not show an action that is still processing.
                            <div className="tg-genie-struct-actions" style={{ marginTop: "10px" }}>
                              <Button
                                size="sm"
                                onClick={() => void refreshCart()}
                              >
                                <RefreshIcon />
                                <span>Refresh basket</span>
                              </Button>
                              <Link to="/basket" className="tg-btn tg-btn-sm">
                                Open basket
                              </Link>
                              <Link to="/orders" className="tg-btn tg-btn-sm">
                                Check orders
                              </Link>
                            </div>
                          </div>
                        </div>
                      )}

                      {msg.errorMessage && !msg.hasUncertainMutation && (
                        <div
                          className={`tg-callout tg-genie-turn-callout ${
                            msg.status === "cancelled" ? "" : "tg-callout-err"
                          }`.trim()}
                          role={msg.status === "cancelled" ? "status" : "alert"}
                        >
                          <span>{msg.errorMessage}</span>
                        </div>
                      )}
                    </article>
                  );
                })}
              </>
            )}
            <div ref={threadEndRef} className="tg-genie-thread-end" />
          </div>
        </div>

        <div className="tg-genie-composer-dock">
          <div className="tg-genie-composer-inner">
            <GenieComposer
              value={draft}
              onChange={(next) => {
                setDraft(next);
                if (composerError) clearComposerError();
              }}
              onSubmit={(text) => void handleSubmit(text)}
              onStop={() => stopTurn("user")}
              isBusy={isBusy}
              error={composerError}
              composerRef={composerRef}
            />
          </div>
        </div>
      </div>

      <GenieCompanionPanel profile={user.profile} genieBusy={isBusy} />

      <div className="visually-hidden" role="status" aria-live="polite" aria-atomic="true">
        {statusAnnouncement}
      </div>
    </div>
  );
}
