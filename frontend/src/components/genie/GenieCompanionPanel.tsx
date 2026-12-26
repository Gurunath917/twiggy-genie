import { Link } from "react-router-dom";
import type { ProfileOut } from "../../api/types";
import { useCart } from "../../state/CartContext";
import { ALLERGEN_LABEL, DIET_LABEL } from "../../utils/constants";
import { formatRupees } from "../../utils/format";
import { DietMark } from "../menu/DietaryIndicators";
import { Badge } from "../ui/Badge";
import { BasketIcon, PinIcon, ReceiptIcon, SlidersIcon, StoreIcon } from "../ui/Icons";

export interface GenieCompanionPanelProps {
  profile: ProfileOut;
  genieBusy: boolean;
}

/**
 * Contextual desktop companion rail:
 * - Displays the authoritative current basket when populated.
 * - Displays saved dining preferences and budget when the basket is empty.
 * - Never fabricates recommendations.
 */
export function GenieCompanionPanel({
  profile,
  genieBusy,
}: GenieCompanionPanelProps) {
  const { cart, itemCount, loading } = useCart();
  const hasItems = Boolean(cart && cart.restaurant && cart.items.length > 0);
  const budgetWarnings = cart?.warnings.filter((w) => w.code === "BUDGET_WARNING") ?? [];
  const hasViolations = cart?.items.some((i) => i.violations.length > 0) ?? false;

  return (
    <aside className="tg-genie-companion" aria-label={hasItems ? "Current basket" : "Dining preferences"}>
      {loading && !cart ? (
        <div key="loading" className="tg-companion-card tg-companion-swap">
          <h2>Your basket</h2>
          <p className="tg-hint" style={{ margin: 0 }}>Checking your saved basket…</p>
        </div>
      ) : hasItems && cart && cart.restaurant ? (
        <div key="basket" className="tg-companion-card tg-companion-swap">
          <div className="tg-companion-head">
            <h2>Your basket</h2>
            <Badge tone={cart.restaurant.is_open ? "safe" : "err"}>
              {cart.restaurant.is_open ? "Open" : "Closed"}
            </Badge>
          </div>
          <p className="tg-companion-rest">{cart.restaurant.name}</p>

          {genieBusy && (
            <p className="tg-hint" style={{ margin: "0 0 10px" }}>
              Waiting for Genie to finish before editing basket items.
            </p>
          )}

          <ul className="tg-companion-items">
            {cart.items.map((item) => (
              <li key={item.dish_id} className="tg-companion-item">
                <div className="tg-companion-item-name">
                  <DietMark vegType={item.veg_type} showLabel={false} />
                  <span>
                    <strong className="num">{item.quantity}×</strong> {item.name}
                  </span>
                </div>
                <span className="num">{formatRupees(item.unit_price * item.quantity)}</span>
              </li>
            ))}
          </ul>

          {budgetWarnings.map((w, idx) => (
            <p key={`${w.code}-${idx}`} className="tg-genie-inline-warn" role="status">
              {w.message}
            </p>
          ))}
          {hasViolations && (
            <p className="tg-field-error" style={{ margin: "8px 0 0" }} role="alert">
              Some items conflict with your saved preferences.
            </p>
          )}

          <div className="tg-sum-row is-total" style={{ marginTop: "12px" }}>
            <span>Subtotal ({itemCount})</span>
            <span className="num">{formatRupees(cart.subtotal)}</span>
          </div>
          {profile.budget !== null && (
            <p className="tg-hint" style={{ margin: "2px 0 12px" }}>
              Preferred budget: <span className="num">{formatRupees(profile.budget)}</span>
            </p>
          )}

          <div className="tg-companion-actions">
            <Link
              to="/basket"
              className={`tg-btn tg-btn-primary tg-btn-sm tg-btn-full ${genieBusy ? "is-disabled-link" : ""}`.trim()}
              aria-disabled={genieBusy || undefined}
              tabIndex={genieBusy ? -1 : undefined}
              onClick={(e) => {
                if (genieBusy) e.preventDefault();
              }}
            >
              Review basket &amp; checkout
            </Link>
            <Link
              to={`/restaurants/${encodeURIComponent(cart.restaurant.id)}`}
              className="tg-btn tg-btn-quiet tg-btn-sm tg-btn-full"
            >
              Open kitchen menu
            </Link>
          </div>
        </div>
      ) : (
        <div key="prefs" className="tg-companion-card tg-companion-swap">
          <div className="tg-companion-head">
            <h2>Your table</h2>
            <Link to="/preferences" className="tg-link" style={{ fontSize: "0.8rem" }}>
              Edit
            </Link>
          </div>
          <dl className="tg-companion-dl">
            <div>
              <dt>Diet</dt>
              <dd>{DIET_LABEL[profile.diet]}</dd>
            </div>
            <div>
              <dt>City</dt>
              <dd>
                <span className="tg-companion-city">
                  <PinIcon width="13" height="13" />
                  <span>{profile.city}</span>
                </span>
              </dd>
            </div>
            <div>
              <dt>Preferred budget</dt>
              <dd className="num">
                {profile.budget !== null ? formatRupees(profile.budget) : "Flexible"}
              </dd>
            </div>
            <div>
              <dt>Avoiding</dt>
              <dd>
                {profile.allergens.length > 0
                  ? profile.allergens.map((a) => ALLERGEN_LABEL[a] ?? a.replace("_", " ")).join(", ")
                  : "None saved"}
              </dd>
            </div>
          </dl>
          <p className="tg-hint" style={{ margin: "10px 0 0" }}>
            <BasketIcon width="13" height="13" style={{ verticalAlign: "-2px", marginRight: "5px" }} />
            Your basket is empty.
          </p>
        </div>
      )}

      <div className="tg-companion-card tg-companion-quick">
        <h2>Quick actions</h2>
        <div className="tg-companion-actions">
          <Link to="/restaurants" className="tg-btn tg-btn-sm tg-btn-full">
            <StoreIcon width="15" height="15" />
            <span>Explore restaurants</span>
          </Link>
          <Link to="/orders" className="tg-btn tg-btn-sm tg-btn-full">
            <ReceiptIcon width="15" height="15" />
            <span>Order history</span>
          </Link>
          <Link to="/preferences" className="tg-btn tg-btn-quiet tg-btn-sm tg-btn-full">
            <SlidersIcon width="15" height="15" />
            <span>Dining preferences</span>
          </Link>
        </div>
      </div>
    </aside>
  );
}
