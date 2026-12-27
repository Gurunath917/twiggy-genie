import { useEffect, useRef, useState } from "react";
import { Link, useNavigate } from "react-router-dom";
import type { McpPreviewResult } from "../../api/chat";
import { getCartApi } from "../../api/cart";
import { toFriendlyError } from "../../api/errors";
import { previewOrderApi } from "../../api/orders";
import type { CartResponse, OrderPreviewResponse } from "../../api/types";
import type { GenieOrderUpdateItem } from "../../state/GenieContext";
import { useCart } from "../../state/CartContext";
import { ORDER_STATUS_LABEL, ORDER_STATUS_TONE } from "../../utils/constants";
import { formatRupees } from "../../utils/format";
import { Badge } from "../ui/Badge";
import { Button } from "../ui/Button";
import { ClockIcon } from "../ui/Icons";

function doesCartMatchPreview(cart: CartResponse, preview: McpPreviewResult): boolean {
  if (!cart.restaurant || cart.items.length === 0) return false;
  if (cart.subtotal !== preview.total_amount || cart.items.length !== preview.items.length) {
    return false;
  }
  const sort = <T extends { dish_id: string; quantity: number; unit_price: number }>(list: T[]) =>
    [...list].sort((a, b) => a.dish_id.localeCompare(b.dish_id));
  const cItems = sort(cart.items);
  const pItems = sort(preview.items);
  for (let i = 0; i < cItems.length; i += 1) {
    if (
      cItems[i].dish_id !== pItems[i].dish_id ||
      cItems[i].quantity !== pItems[i].quantity ||
      cItems[i].unit_price !== pItems[i].unit_price
    ) {
      return false;
    }
  }
  return true;
}

function describePreviewChange(
  mcpPreview: McpPreviewResult,
  freshPreview: OrderPreviewResponse,
): string | null {
  const sameItems =
    mcpPreview.items.length === freshPreview.items.length &&
    [...mcpPreview.items]
      .sort((a, b) => a.dish_id.localeCompare(b.dish_id))
      .every((m, idx) => {
        const f = [...freshPreview.items].sort((a, b) => a.dish_id.localeCompare(b.dish_id))[idx];
        return m.dish_id === f.dish_id && m.quantity === f.quantity && m.unit_price === f.unit_price;
      });
  if (mcpPreview.total_amount !== freshPreview.total_amount) {
    return `Your order review was refreshed from your current basket. Total changed from ${formatRupees(mcpPreview.total_amount)} to ${formatRupees(freshPreview.total_amount)}. Review the updated details below before approving.`;
  }
  if (!sameItems) {
    return "Your order review was refreshed from your current basket because items or quantities changed. Review the updated details below before approving.";
  }
  return null;
}

function formatRemaining(ms: number): string {
  const secs = Math.max(0, Math.ceil(ms / 1000));
  const m = Math.floor(secs / 60);
  const s = secs % 60;
  return `${m}:${String(s).padStart(2, "0")}`;
}

function formatTimestamp(iso: string): string {
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return iso;
  return d.toLocaleString("en-IN", {
    dateStyle: "medium",
    timeStyle: "short",
  });
}

/**
 * Dedicated order-review-ready card for SSE `confirmation_created` (MCP PreviewResult).
 *
 * Security & contract boundaries:
 * - MCP PreviewResult omits `restaurant`, `items[].name`, and `cart_version`.
 * - We NEVER cast it to REST OrderPreviewResponse and NEVER fabricate or silently enrich
 *   missing fields from an unrelated cart snapshot.
 * - Receiving this event NEVER records consent or places an order.
 * - Opening checkout verifies the current authoritative cart and generates a fresh REST
 *   preview bound to the current cart_version; no consent transfers across previews.
 */
export function GeniePreviewReadyCard({
  preview,
  genieBusy,
}: {
  preview: McpPreviewResult;
  genieBusy: boolean;
}) {
  const {
    cart,
    mutating,
    applyAuthoritativeCart,
    setPendingConfirmation,
    refreshCart,
    getSessionEpoch,
    getActiveUserId,
    getProfileKey,
  } = useCart();
  const navigate = useNavigate();

  const [nowMs, setNowMs] = useState(() => Date.now());
  const [openingCheckout, setOpeningCheckout] = useState(false);
  const [handoffError, setHandoffError] = useState<string | null>(null);
  const handoffLockRef = useRef(false);
  const mountedRef = useRef(true);

  useEffect(() => {
    mountedRef.current = true;
    const timer = window.setInterval(() => setNowMs(Date.now()), 1000);
    return () => {
      mountedRef.current = false;
      window.clearInterval(timer);
    };
  }, []);

  const expiresAtMs = Date.parse(preview.expires_at);
  const remainingMs = Number.isFinite(expiresAtMs) ? expiresAtMs - nowMs : 0;
  const isExpired = remainingMs <= 0;
  const basketChanged = cart !== null && !doesCartMatchPreview(cart, preview);
  const totalItems = preview.items.reduce((sum, item) => sum + item.quantity, 0);

  const handleOpenCheckout = async () => {
    // Synchronous ref lock prevents rapid double-clicks from issuing duplicate previews/navigation.
    if (handoffLockRef.current || genieBusy || mutating) return;
    handoffLockRef.current = true;
    const epoch = getSessionEpoch();
    const uid = getActiveUserId();
    const capturedProfileKey = getProfileKey();
    setHandoffError(null);
    setOpeningCheckout(true);

    try {
      // Step 1: Verify the current authoritative basket first.
      const latestCart = await getCartApi();
      if (!mountedRef.current || epoch !== getSessionEpoch() || uid !== getActiveUserId()) return;
      applyAuthoritativeCart(latestCart, { expectedEpoch: epoch, expectedUserId: uid ?? undefined });

      if (!latestCart.restaurant || latestCart.items.length === 0) {
        setHandoffError(
          "Your basket is currently empty. Add items before opening checkout.",
        );
        return;
      }
      if (!latestCart.restaurant.is_open) {
        setHandoffError(
          `${latestCart.restaurant.name} is currently closed. Open your basket to update your selection.`,
        );
        return;
      }
      if (latestCart.items.some((item) => item.violations.length > 0)) {
        setHandoffError(
          "One or more dishes in your basket no longer match your saved preferences. Open your basket to resolve them first.",
        );
        return;
      }

      // Step 2: Generate a fresh REST OrderPreviewResponse bound to current cart_version.
      const freshPreview = await previewOrderApi();
      if (!mountedRef.current || epoch !== getSessionEpoch() || uid !== getActiveUserId()) return;
      if (capturedProfileKey !== getProfileKey()) {
        setHandoffError(
          "Your dining preferences changed while preparing checkout. Please try again.",
        );
        return;
      }
      if (freshPreview.cart_version !== latestCart.version) {
        await refreshCart({ expectedEpoch: epoch, expectedUserId: uid ?? undefined });
        if (!mountedRef.current || epoch !== getSessionEpoch() || uid !== getActiveUserId()) return;
        setHandoffError(
          "Your basket changed while preparing checkout. Please review your updated basket and try again.",
        );
        return;
      }

      const previewRefreshNotice = describePreviewChange(preview, freshPreview);
      setPendingConfirmation(freshPreview, {
        expectedEpoch: epoch,
        expectedProfileKey: capturedProfileKey,
      });
      navigate(`/orders/confirm/${encodeURIComponent(freshPreview.confirmation_id)}`, {
        state: previewRefreshNotice ? { previewRefreshNotice } : undefined,
      });
    } catch (err) {
      if (!mountedRef.current || epoch !== getSessionEpoch() || uid !== getActiveUserId()) return;
      setHandoffError(toFriendlyError(err));
    } finally {
      handoffLockRef.current = false;
      if (mountedRef.current && epoch === getSessionEpoch()) {
        setOpeningCheckout(false);
      }
    }
  };

  return (
    <section
      className="tg-genie-struct-card tg-genie-preview-card"
      aria-label="Order review ready"
    >
      <div className="tg-genie-struct-head">
        <div style={{ display: "flex", alignItems: "center", gap: "8px", flexWrap: "wrap" }}>
          <Badge tone={isExpired ? "err" : basketChanged ? "warn" : "accent"}>
            {isExpired
              ? "Preview expired"
              : basketChanged
                ? "Basket changed since preview"
                : "Order review ready"}
          </Badge>
          {!isExpired && (
            <span className="tg-expiry-pill num">
              <ClockIcon />
              <span>Expires in {formatRemaining(remainingMs)}</span>
            </span>
          )}
        </div>
        <strong
          className="num"
          style={{
            fontSize: "1.1rem",
            textDecoration: isExpired || basketChanged ? "line-through" : undefined,
            color: isExpired || basketChanged ? "var(--color-muted)" : undefined,
          }}
        >
          {formatRupees(preview.total_amount)}
        </strong>
      </div>

      {isExpired ? (
        <p className="tg-genie-inline-warn" role="status">
          This preview has expired and is no longer valid. Generate a fresh order review from your current basket before approving.
        </p>
      ) : basketChanged ? (
        <p className="tg-genie-inline-warn" role="status">
          Your basket changed since this preview was created. Checkout will generate a fresh review showing your current restaurant, items, and total before approval.
        </p>
      ) : (
        <p className="tg-genie-preview-note">
          This preview has <strong>not</strong> placed an order or recorded approval. Reply <strong>&ldquo;Yes&rdquo;</strong> in chat to confirm, or approve explicitly in checkout.
        </p>
      )}

      <div className="tg-genie-preview-meta num">
        <span>
          {totalItems} {totalItems === 1 ? "item" : "items"}
        </span>
        <span>
          ETA:{" "}
          {preview.eta_is_estimated
            ? `~${preview.eta_minutes} min est.`
            : `${preview.eta_minutes} min`}
          {" "}({preview.eta_source === "user_coordinates" ? "saved coordinates" : "city center estimate"})
        </span>
      </div>

      {preview.items.length > 0 && (
        <ul className="tg-genie-item-list" aria-label="Preview line items">
          {preview.items.map((item) => (
            <li key={item.dish_id} className="tg-genie-item-row">
              <span className="mono" style={{ fontSize: "0.82rem" }}>
                {item.quantity} × {item.dish_id}
              </span>
              <span className="num" style={{ fontWeight: 600 }}>
                {formatRupees(item.unit_price * item.quantity)}
              </span>
            </li>
          ))}
        </ul>
      )}

      {preview.requires_second_confirmation && (
        <p className="tg-genie-inline-warn" role="status">
          Because this total is above <strong>₹2,000</strong>, two separate explicit confirmation steps are required before placing the order (reply <strong>&ldquo;Yes&rdquo;</strong> in two separate messages, or complete both steps in checkout).
        </p>
      )}

      {preview.warnings.map((w, idx) => (
        <p key={`${w.code}-${idx}`} className="tg-genie-inline-warn" role="status">
          {w.message}
        </p>
      ))}

      {handoffError && (
        <p className="tg-field-error" style={{ margin: "8px 0 0" }} role="alert">
          {handoffError}
        </p>
      )}

      <div className="tg-genie-struct-actions">
        <Button
          variant="primary"
          size="sm"
          loading={openingCheckout}
          disabled={genieBusy || mutating}
          onClick={() => void handleOpenCheckout()}
        >
          {isExpired || basketChanged ? "Generate fresh order review" : "Review & approve in checkout"}
        </Button>
        <Link to="/basket" className="tg-btn tg-btn-quiet tg-btn-sm">
          Open basket
        </Link>
      </div>
      <p className="tg-hint" style={{ margin: "8px 0 0" }}>
        Checkout checks your live basket and creates a fresh order review before approval.
      </p>
    </section>
  );
}

/**
 * Verified `order_updated` card rendered strictly from OrderOut fields.
 * Does NOT assume a new order was placed unless preceded by verified `place_order` result.
 * Never sets or relies on the REST `verifiedPlacement` marker.
 */
export function GenieOrderCard({ entry }: { entry: GenieOrderUpdateItem }) {
  const { order, sourceTool } = entry;
  const heading =
    sourceTool === "place_order"
      ? "Order confirmed"
      : sourceTool === "cancel_order"
        ? "Order cancelled"
        : "Order status updated";

  return (
    <section className="tg-genie-struct-card" aria-label={`${heading} ${order.id.slice(0, 8)}`}>
      <div className="tg-genie-struct-head">
        <div>
          <div style={{ display: "flex", alignItems: "center", gap: "8px", flexWrap: "wrap" }}>
            <Badge tone={ORDER_STATUS_TONE[order.status]}>
              {ORDER_STATUS_LABEL[order.status]}
            </Badge>
            <strong className="tg-genie-struct-title">{heading}</strong>
          </div>
          <span className="tg-hint">
            Order <span className="mono">#{order.id.slice(0, 8)}</span> · Kitchen{" "}
            <span className="mono">{order.restaurant_id}</span>
          </span>
        </div>
        <strong className="num">{formatRupees(order.total_amount)}</strong>
      </div>

      <div className="tg-genie-preview-meta num">
        <span>
          ETA:{" "}
          {order.eta_is_estimated
            ? `~${order.eta_minutes} min est.`
            : `${order.eta_minutes} min`}
        </span>
        <span>Placed {formatTimestamp(order.placed_at)}</span>
      </div>

      <div className="tg-genie-struct-actions">
        <Link
          to={`/orders/${encodeURIComponent(order.id)}`}
          className="tg-btn tg-btn-sm"
        >
          View order
        </Link>
      </div>
    </section>
  );
}
