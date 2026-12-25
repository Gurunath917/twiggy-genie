import { Link } from "react-router-dom";
import type { CartResponse } from "../../api/types";
import type { GenieKitchenSummary } from "../../state/GenieContext";
import { formatRupees } from "../../utils/format";
import { DietMark } from "../menu/DietaryIndicators";
import { Badge } from "../ui/Badge";

/**
 * Renders structured kitchen summaries strictly from verified `get_menu` SSE tool results.
 *
 * Contract limitation: backend POST /api/chat emits `tool_result.summary` containing
 * `{ restaurant_id, is_open, count, returned, truncated }` — NOT restaurant names, cuisines,
 * or dish rows. We never fabricate missing fields or parse dish data out of model prose.
 */
export function GenieKitchenSummaries({
  summaries,
}: {
  summaries: GenieKitchenSummary[];
}) {
  if (summaries.length === 0) return null;

  return (
    <section className="tg-genie-card-group" aria-label="Verified kitchens checked">
      <p className="tg-genie-group-label">
        Verified kitchens checked · Full dish details appear on the menu
      </p>
      <div className="tg-genie-kitchen-list">
        {summaries.map((item) => (
          <article
            key={item.restaurantId}
            className="tg-genie-kitchen-row"
            data-restaurant-id={item.restaurantId}
          >
            <div className="tg-genie-kitchen-main">
              <div className="tg-genie-kitchen-head">
                <strong className="mono">{item.restaurantId}</strong>
                {item.isOpen !== undefined && (
                  <Badge tone={item.isOpen ? "safe" : "err"}>
                    {item.isOpen ? "Open now" : "Closed"}
                  </Badge>
                )}
              </div>
              <p className="tg-hint" style={{ margin: "3px 0 0" }}>
                {item.dishCount !== undefined
                  ? `${item.dishCount} compatible ${item.dishCount === 1 ? "dish" : "dishes"} on menu`
                  : "Menu checked against your saved preferences"}
                {item.truncated ? " (partial summary returned)" : ""}
              </p>
            </div>
            <Link
              to={`/restaurants/${encodeURIComponent(item.restaurantId)}`}
              className="tg-btn tg-btn-sm"
            >
              View menu
            </Link>
          </article>
        ))}
      </div>
    </section>
  );
}

/**
 * Compact verified basket snapshot emitted via SSE `cart_updated`.
 * Uses exact authoritative backend fields only; never replays add_to_cart through REST.
 */
export function GenieCartUpdateCard({ cart }: { cart: CartResponse }) {
  if (!cart.restaurant || cart.items.length === 0) {
    return (
      <section className="tg-genie-struct-card" aria-label="Basket updated">
        <div className="tg-genie-struct-head">
          <Badge tone="safe">Basket updated</Badge>
          <span className="tg-hint">Your basket is now empty</span>
        </div>
        <Link to="/restaurants" className="tg-link" style={{ fontSize: "0.84rem" }}>
          Browse kitchens
        </Link>
      </section>
    );
  }

  return (
    <section
      className="tg-genie-struct-card"
      aria-label={`Updated basket at ${cart.restaurant.name}`}
    >
      <div className="tg-genie-struct-head">
        <div>
          <div style={{ display: "flex", alignItems: "center", gap: "8px", flexWrap: "wrap" }}>
            <Badge tone="safe">Basket updated</Badge>
            <strong className="tg-genie-struct-title">{cart.restaurant.name}</strong>
          </div>
          {!cart.restaurant.is_open && (
            <span className="tg-hint" style={{ color: "var(--color-err)" }}>
              Currently closed
            </span>
          )}
        </div>
        <strong className="num">{formatRupees(cart.subtotal)}</strong>
      </div>

      <ul className="tg-genie-item-list">
        {cart.items.map((item) => (
          <li key={item.dish_id} className="tg-genie-item-row">
            <div className="tg-genie-item-main">
              <DietMark vegType={item.veg_type} showLabel={false} />
              <span>
                <span className="num">{item.quantity} ×</span> {item.name}
              </span>
              <span className="mono tg-hint" style={{ fontSize: "0.72rem" }}>
                {item.dish_id}
              </span>
            </div>
            <span className="num" style={{ fontWeight: 600 }}>
              {formatRupees(item.unit_price * item.quantity)}
            </span>
          </li>
        ))}
      </ul>

      {cart.warnings.map((w, idx) => (
        <p key={`${w.code}-${idx}`} className="tg-genie-inline-warn" role="status">
          {w.message}
        </p>
      ))}

      <div className="tg-genie-struct-actions">
        <Link to="/basket" className="tg-btn tg-btn-sm">
          Open basket
        </Link>
        <Link
          to={`/restaurants/${encodeURIComponent(cart.restaurant.id)}`}
          className="tg-btn tg-btn-quiet tg-btn-sm"
        >
          View menu
        </Link>
      </div>
    </section>
  );
}
