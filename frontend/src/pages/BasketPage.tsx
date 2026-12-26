import { useState } from "react";
import { Link, useNavigate } from "react-router-dom";
import { ApiError, toFriendlyError } from "../api/errors";
import { previewOrderApi } from "../api/orders";
import { useAuth } from "../state/AuthContext";
import { useDocumentTitle } from "../hooks/useDocumentTitle";
import { useCart } from "../state/CartContext";
import { useToast } from "../state/ToastContext";
import { formatRupees } from "../utils/format";
import { DietMark } from "../components/menu/DietaryIndicators";
import { Badge } from "../components/ui/Badge";
import { Button } from "../components/ui/Button";
import { Dialog } from "../components/ui/Dialog";
import { EmptyState, ErrorState, Skeleton } from "../components/ui/Feedback";
import { EmptyBasketMark, PinIcon } from "../components/ui/Icons";
import { Container, PageHeading } from "../components/ui/Layout";

export function BasketPage() {
  useDocumentTitle("Your basket | Twiggy Genie");
  const { user } = useAuth();
  const {
    cart,
    itemCount,
    loading,
    mutating,
    genieTurnActive,
    pendingDishId,
    error,
    refreshCart,
    updateQuantity,
    removeItem,
    clearBasket,
    setPendingConfirmation,
    getSessionEpoch,
    getActiveUserId,
    getProfileKey,
  } = useCart();
  const { notify } = useToast();
  const navigate = useNavigate();

  const [clearDialogOpen, setClearDialogOpen] = useState(false);
  const [actionError, setActionError] = useState<string | null>(null);
  const [reviewing, setReviewing] = useState(false);

  const handleQtyChange = async (dishId: string, nextQty: number) => {
    setActionError(null);
    const res =
      nextQty <= 0
        ? await removeItem(dishId)
        : await updateQuantity(dishId, nextQty);
    if (!res.ok && (res.kind === "uncertain" || res.kind === "error")) {
      setActionError(res.message);
    }
  };

  const handleRemove = async (dishId: string) => {
    setActionError(null);
    const res = await removeItem(dishId);
    if (res.ok) {
      notify("Item removed.");
    } else if (res.kind === "uncertain" || res.kind === "error") {
      setActionError(res.message);
    }
  };

  const handleConfirmClear = async () => {
    setActionError(null);
    const res = await clearBasket();
    setClearDialogOpen(false);
    if (res.ok) {
      notify("Basket cleared.");
    } else if (res.kind === "uncertain" || res.kind === "error") {
      setActionError(res.message);
    }
  };

  const handleReviewOrder = async () => {
    if (reviewing || mutating) return;
    const epoch = getSessionEpoch();
    const uid = getActiveUserId();
    const capturedProfileKey = getProfileKey();
    setActionError(null);
    setReviewing(true);
    try {
      const preview = await previewOrderApi();
      if (epoch !== getSessionEpoch() || uid !== getActiveUserId()) {
        return;
      }
      if (capturedProfileKey !== getProfileKey()) {
        setActionError("Your dining preferences changed while creating the preview. Please try again.");
        return;
      }
      setPendingConfirmation(preview, {
        expectedEpoch: epoch,
        expectedProfileKey: capturedProfileKey,
      });
      navigate(`/orders/confirm/${encodeURIComponent(preview.confirmation_id)}`);
    } catch (err) {
      if (epoch !== getSessionEpoch() || uid !== getActiveUserId()) {
        return;
      }
      if (err instanceof ApiError && (err.code === "EMPTY_CART" || err.code === "RESTAURANT_CLOSED")) {
        await refreshCart();
      }
      setActionError(toFriendlyError(err));
    } finally {
      if (epoch === getSessionEpoch()) {
        setReviewing(false);
      }
    }
  };

  if (loading && !cart) {
    return (
      <Container className="tg-page">
        <PageHeading title="Your basket" description="Loading your saved items..." />
        <div style={{ display: "flex", flexDirection: "column", gap: "14px" }}>
          <Skeleton height={96} />
          <Skeleton height={96} />
        </div>
      </Container>
    );
  }

  if (error && !cart) {
    return (
      <Container className="tg-page">
        <PageHeading title="Your basket" />
        <ErrorState
          title="Couldn't load your basket"
          message={error}
          action={
            <Button variant="primary" size="sm" onClick={() => void refreshCart()}>
              Try again
            </Button>
          }
        />
      </Container>
    );
  }

  if (!cart || cart.items.length === 0 || !cart.restaurant) {
    return (
      <Container className="tg-page">
        <PageHeading title="Your basket" description="Your selected dishes appear here." />
        <EmptyState
          icon={<EmptyBasketMark />}
          title="Your basket is waiting"
          message="Discover something delicious and add your favourite dishes."
          action={
            <div style={{ display: "flex", gap: "10px", justifyContent: "center", flexWrap: "wrap" }}>
              <Link to="/restaurants" className="tg-btn tg-btn-primary">
                Explore restaurants
              </Link>
              <Link to="/genie" className="tg-btn">
                Ask Genie
              </Link>
            </div>
          }
        />
      </Container>
    );
  }

  const budgetWarnings = cart.warnings.filter((w) => w.code === "BUDGET_WARNING");
  const hasViolations = cart.items.some((item) => item.violations.length > 0);
  const busyLock = mutating || reviewing || genieTurnActive;
  const canReview = cart.restaurant.is_open && !hasViolations && !busyLock;

  return (
    <Container className="tg-page tg-has-mob-checkout">
      <PageHeading
        title="Your basket"
        description={`${itemCount} ${itemCount === 1 ? "item" : "items"} from ${cart.restaurant.name}. Prices shown are whole-rupee dish subtotals with no extra fees added.`}
      />

      {actionError && (
        <div className="tg-callout tg-callout-err" role="alert">
          <span>{actionError}</span>
        </div>
      )}

      {genieTurnActive && (
        <div className="tg-callout tg-callout-warn" role="status">
          <span>
            Genie is currently working on your request. Please wait or stop it before modifying your basket.
          </span>
        </div>
      )}

      {!cart.restaurant.is_open && (
        <div className="tg-callout tg-callout-warn" role="status">
          <span>
            <strong>{cart.restaurant.name}</strong> is currently closed. Remove items or wait until opening hours before placing an order.
          </span>
        </div>
      )}

      {budgetWarnings.map((warning) => (
        <div key={warning.code} className="tg-callout tg-callout-warn" role="status">
          <span>
            <strong>Above preferred budget:</strong> {warning.message} Your budget is a flexible preference — you can still review and place this order.
          </span>
        </div>
      ))}

      {hasViolations && (
        <div className="tg-callout tg-callout-err" role="alert">
          <span>
            One or more dishes no longer match your saved dietary or allergen preferences. Remove the flagged items before reviewing your order.
          </span>
        </div>
      )}

      <div className="tg-commerce-grid">
        <section aria-label="Basket items">
          <div className="tg-basket-rest-head">
            <div>
              <h2>{cart.restaurant.name}</h2>
              <div style={{ marginTop: "6px", display: "flex", gap: "8px", flexWrap: "wrap", alignItems: "center" }}>
                <Badge tone={cart.restaurant.is_open ? "safe" : "err"}>
                  {cart.restaurant.is_open ? "Open now" : "Closed"}
                </Badge>
                <Link
                  to={`/restaurants/${encodeURIComponent(cart.restaurant.id)}`}
                  className="tg-link"
                  style={{ fontSize: "0.84rem" }}
                >
                  Add more dishes
                </Link>
              </div>
            </div>
            <Button
              variant="quiet"
              size="sm"
              disabled={busyLock}
              onClick={() => setClearDialogOpen(true)}
            >
              Clear basket
            </Button>
          </div>

          {cart.items.map((item) => {
            const busy = mutating && pendingDishId === item.dish_id;
            return (
              <article key={item.dish_id} className="tg-basket-item" data-dish-id={item.dish_id}>
                <div className="tg-basket-item-info">
                  <div style={{ display: "flex", alignItems: "center", gap: "8px", marginBottom: "4px" }}>
                    <DietMark vegType={item.veg_type} showLabel={false} />
                    <h3 className="tg-basket-item-title">{item.name}</h3>
                  </div>
                  <div className="tg-basket-item-meta num">
                    <span>{formatRupees(item.unit_price)} each</span>
                    {item.allergens.length > 0 && (
                      <span>Contains: {item.allergens.map((a) => a.replace("_", " ")).join(", ")}</span>
                    )}
                  </div>
                  {item.violations.length > 0 && (
                    <div style={{ marginTop: "6px", display: "flex", flexDirection: "column", gap: "4px" }}>
                      {item.violations.map((v, idx) => (
                        <span key={`${v.code}-${idx}`} className="tg-field-error" role="alert">
                          {v.code === "ALLERGEN_VIOLATION"
                            ? "Contains an allergen you excluded in your preferences."
                            : "Doesn't match your saved dietary preference."}
                        </span>
                      ))}
                    </div>
                  )}
                </div>

                <div className="tg-basket-item-actions">
                  <span className="tg-basket-line-price num">
                    {formatRupees(item.unit_price * item.quantity)}
                  </span>
                  <div className="tg-qty-ctrl" role="group" aria-label={`Quantity for ${item.name}`}>
                    <button
                      type="button"
                      aria-label={`Decrease quantity of ${item.name}`}
                      disabled={busyLock}
                      onClick={() => void handleQtyChange(item.dish_id, item.quantity - 1)}
                    >
                      −
                    </button>
                    <span className="num" aria-live="polite">
                      {busy ? "…" : item.quantity}
                    </span>
                    <button
                      type="button"
                      aria-label={`Increase quantity of ${item.name}`}
                      disabled={busyLock || item.quantity >= 50 || !cart.restaurant?.is_open}
                      onClick={() => void handleQtyChange(item.dish_id, item.quantity + 1)}
                    >
                      +
                    </button>
                  </div>
                  <button
                    type="button"
                    className="tg-remove-link"
                    disabled={busyLock}
                    onClick={() => void handleRemove(item.dish_id)}
                  >
                    Remove
                  </button>
                </div>
              </article>
            );
          })}
        </section>

        <aside className="tg-summary-card" aria-label="Order summary">
          <h2>Order summary</h2>

          {user && (
            <div className="tg-delivery-strip">
              <div className="tg-delivery-strip-main">
                <PinIcon width="15" height="15" />
                <div>
                  <span className="tg-delivery-strip-label">Delivering to</span>
                  <strong className="tg-delivery-strip-city">{user.profile.city}</strong>
                </div>
              </div>
              <Link to="/preferences#delivery-location" className="tg-link" style={{ fontSize: "0.8rem", flexShrink: 0 }}>
                Add or update address
              </Link>
            </div>
          )}

          <div className="tg-sum-row">
            <span>Items subtotal ({itemCount})</span>
            <span className="num">{formatRupees(cart.subtotal)}</span>
          </div>
          {user?.profile.budget !== null && user?.profile.budget !== undefined && (
            <div className="tg-sum-row">
              <span>Preferred budget</span>
              <span className="num">{formatRupees(user.profile.budget)}</span>
            </div>
          )}
          <div className="tg-sum-row is-total">
            <span>Total</span>
            <span className="num">{formatRupees(cart.subtotal)}</span>
          </div>
          <p className="tg-hint" style={{ margin: "6px 0 16px" }}>
            No delivery fee, taxes, or discounts are charged here. Final totals and travel time are confirmed on the next screen.
          </p>

          <Button
            variant="primary"
            fullWidth
            loading={reviewing}
            disabled={!canReview}
            onClick={() => void handleReviewOrder()}
          >
            Review order
          </Button>
          <div style={{ marginTop: "10px" }}>
            <Link to="/restaurants" className="tg-btn tg-btn-quiet tg-btn-full">
              Continue browsing
            </Link>
          </div>
        </aside>
      </div>

      <div className="tg-mob-checkout-bar">
        <div>
          <span className="tg-hint" style={{ display: "block", fontSize: "0.72rem" }}>
            Total ({itemCount} {itemCount === 1 ? "item" : "items"})
          </span>
          <strong className="num" style={{ fontSize: "1.05rem" }}>
            {formatRupees(cart.subtotal)}
          </strong>
        </div>
        <Button
          variant="primary"
          loading={reviewing}
          disabled={!canReview}
          onClick={() => void handleReviewOrder()}
        >
          Review order
        </Button>
      </div>

      <Dialog
        open={clearDialogOpen}
        onClose={() => setClearDialogOpen(false)}
        title="Clear your basket?"
        footer={
          <>
            <Button variant="quiet" onClick={() => setClearDialogOpen(false)} disabled={mutating}>
              Keep items
            </Button>
            <Button variant="danger" onClick={() => void handleConfirmClear()} loading={mutating}>
              Clear basket
            </Button>
          </>
        }
      >
        <p style={{ margin: 0, color: "var(--color-ink-soft)" }}>
          This will remove all {itemCount} {itemCount === 1 ? "item" : "items"} from{" "}
          <strong>{cart.restaurant.name}</strong>. You can add dishes again anytime.
        </p>
      </Dialog>
    </Container>
  );
}
