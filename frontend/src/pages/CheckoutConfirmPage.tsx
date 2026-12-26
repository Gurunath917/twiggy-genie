import { useEffect, useRef, useState } from "react";
import { Link, useLocation, useNavigate, useParams } from "react-router-dom";
import { ApiError, toFriendlyError } from "../api/errors";
import { consentOrderApi, placeOrderApi } from "../api/orders";
import { useAuth } from "../state/AuthContext";
import { useDocumentTitle } from "../hooks/useDocumentTitle";
import { useCart } from "../state/CartContext";
import { useToast } from "../state/ToastContext";
import { formatRupees } from "../utils/format";
import { Badge } from "../components/ui/Badge";
import { Button } from "../components/ui/Button";
import { EmptyState } from "../components/ui/Feedback";
import { ArrowLeftIcon, ClockIcon, PinIcon } from "../components/ui/Icons";
import { Container, PageHeading } from "../components/ui/Layout";

function formatRemaining(ms: number): string {
  const secs = Math.max(0, Math.ceil(ms / 1000));
  const m = Math.floor(secs / 60);
  const s = secs % 60;
  return `${m}:${String(s).padStart(2, "0")}`;
}

export function CheckoutConfirmPage() {
  useDocumentTitle("Review your order | Twiggy Genie");
  const { confirmationId } = useParams<{ confirmationId: string }>();
  const location = useLocation();
  const previewRefreshNotice =
    typeof (location.state as { previewRefreshNotice?: unknown } | null)?.previewRefreshNotice ===
    "string"
      ? (location.state as { previewRefreshNotice: string }).previewRefreshNotice
      : null;
  const { user } = useAuth();
  const {
    pendingConfirmation,
    setPendingConfirmation,
    refreshCart,
    recordVerifiedPlacement,
    getSessionEpoch,
    getActiveUserId,
  } = useCart();
  const { notify } = useToast();
  const navigate = useNavigate();

  const matchesActive =
    pendingConfirmation !== null &&
    confirmationId !== undefined &&
    pendingConfirmation.preview.confirmation_id === confirmationId;
  const preview = matchesActive ? pendingConfirmation.preview : null;
  const invalidatedReason = matchesActive ? pendingConfirmation.invalidatedReason : null;

  const [step1Done, setStep1Done] = useState(false);
  const [step2Done, setStep2Done] = useState(false);
  const [readyToPlace, setReadyToPlace] = useState(false);
  const [consenting, setConsenting] = useState(false);
  const [placing, setPlacing] = useState(false);
  const [actionError, setActionError] = useState<string | null>(null);
  const [ambiguousOutcome, setAmbiguousOutcome] = useState(false);
  const [ambiguousConsent, setAmbiguousConsent] = useState(false);
  const [nowMs, setNowMs] = useState(() => Date.now());

  const opLockRef = useRef(false);

  // Reset local consent flags whenever switching confirmation IDs.
  useEffect(() => {
    setStep1Done(false);
    setStep2Done(false);
    setReadyToPlace(false);
    setActionError(null);
    setAmbiguousOutcome(false);
    setAmbiguousConsent(false);
  }, [confirmationId]);

  // Clear local consent flags whenever the active preview becomes invalidated.
  useEffect(() => {
    if (invalidatedReason) {
      setStep1Done(false);
      setStep2Done(false);
      setReadyToPlace(false);
    }
  }, [invalidatedReason]);

  // Live expiry countdown.
  useEffect(() => {
    if (!preview) return;
    const timer = window.setInterval(() => setNowMs(Date.now()), 1000);
    return () => window.clearInterval(timer);
  }, [preview]);

  if (!preview) {
    return (
      <Container className="tg-page">
        <PageHeading title="Order review" />
        <EmptyState
          title="No active order review found"
          message="Order reviews are held only for your current session and never placed automatically. Return to your basket to generate a fresh review."
          action={
            <div style={{ display: "flex", gap: "10px", justifyContent: "center", flexWrap: "wrap" }}>
              <Link to="/basket" className="tg-btn tg-btn-primary">
                Back to basket
              </Link>
              <Link to="/orders" className="tg-btn">
                View order history
              </Link>
            </div>
          }
        />
      </Container>
    );
  }

  const expiresAtMs = Date.parse(preview.expires_at);
  const remainingMs = Number.isFinite(expiresAtMs) ? expiresAtMs - nowMs : 0;
  const isExpired = remainingMs <= 0;
  const blocked = isExpired || Boolean(invalidatedReason) || ambiguousOutcome || ambiguousConsent;

  const handleConsent = async (step: 1 | 2) => {
    if (opLockRef.current || blocked) return;
    const epoch = getSessionEpoch();
    const uid = getActiveUserId();
    opLockRef.current = true;
    setActionError(null);
    setConsenting(true);
    try {
      const res = await consentOrderApi(preview.confirmation_id, {
        step,
        order_fingerprint: preview.order_fingerprint,
        total_amount: preview.total_amount,
      });
      if (epoch !== getSessionEpoch() || uid !== getActiveUserId()) {
        return;
      }
      if (
        res.confirmation_id !== preview.confirmation_id ||
        res.step !== step ||
        res.consented !== true
      ) {
        setAmbiguousConsent(true);
        setReadyToPlace(false);
        setActionError(
          "Approval response could not be verified. Please return to your basket for a fresh review.",
        );
        return;
      }
      if (step === 1) setStep1Done(true);
      if (step === 2) setStep2Done(true);
      setReadyToPlace(res.ready_to_place === true);
    } catch (err) {
      if (epoch !== getSessionEpoch() || uid !== getActiveUserId()) {
        return;
      }
      if (
        err instanceof ApiError &&
        (err.status === 0 || err.code === "NETWORK_ERROR" || err.status >= 500)
      ) {
        // Uncertain consent: backend has no GET confirmation endpoint; require fresh review.
        setAmbiguousConsent(true);
        setReadyToPlace(false);
        setActionError(
          "We couldn't confirm whether your approval was recorded. Please return to your basket to generate a fresh review.",
        );
      } else {
        if (
          err instanceof ApiError &&
          (err.code === "CONFIRMATION_EXPIRED" ||
            err.code === "CONFIRMATION_STALE" ||
            err.code === "CART_CHANGED" ||
            err.code === "CONFIRMATION_REPLAYED" ||
            err.code === "CONFIRMATION_INVALID")
        ) {
          setPendingConfirmation(null, { expectedEpoch: epoch });
        }
        setReadyToPlace(false);
        setActionError(toFriendlyError(err));
      }
    } finally {
      opLockRef.current = false;
      if (epoch === getSessionEpoch()) {
        setConsenting(false);
      }
    }
  };

  const handlePlaceOrder = async () => {
    if (opLockRef.current || blocked || !readyToPlace) return;
    const epoch = getSessionEpoch();
    const uid = getActiveUserId();
    opLockRef.current = true;
    setActionError(null);
    setPlacing(true);
    try {
      const res = await placeOrderApi({ confirmation_id: preview.confirmation_id });
      if (epoch !== getSessionEpoch() || uid !== getActiveUserId()) {
        return;
      }
      recordVerifiedPlacement(res.order, epoch);
      setPendingConfirmation(null, { expectedEpoch: epoch });
      await refreshCart();
      if (epoch !== getSessionEpoch() || uid !== getActiveUserId()) {
        return;
      }
      notify("Order placed!", "safe");
      navigate(`/orders/${encodeURIComponent(res.order.id)}`, {
        replace: true,
        state: { verifiedPlacedOrderId: res.order.id, verifiedPlacedUserId: uid },
      });
    } catch (err) {
      if (epoch !== getSessionEpoch() || uid !== getActiveUserId()) {
        return;
      }
      if (
        err instanceof ApiError &&
        (err.status === 0 || err.code === "NETWORK_ERROR" || err.status >= 500)
      ) {
        // Ambiguous outcome: NEVER auto-retry; direct customer to authoritative order history.
        setAmbiguousOutcome(true);
        setActionError(
          "We couldn't confirm whether your order was placed. Do not place it again until you check your order history.",
        );
      } else {
        setActionError(toFriendlyError(err));
      }
    } finally {
      opLockRef.current = false;
      if (epoch === getSessionEpoch()) {
        setPlacing(false);
      }
    }
  };

  const needsSecondStep = preview.requires_second_confirmation;
  const budgetWarnings = preview.warnings.filter((w) => w.code === "BUDGET_WARNING");

  return (
    <Container className="tg-page">
      <Link to="/basket" className="tg-back-link">
        <ArrowLeftIcon />
        <span>Back to basket</span>
      </Link>

      <div className="tg-checkout-head">
        <PageHeading
          title="Review & approve your order"
          description={`Confirm the details below for ${preview.restaurant.name}.`}
        />
        <span className={`tg-expiry-pill num ${isExpired ? "is-expired" : ""}`} role="timer" aria-live="off">
          <ClockIcon />
          <span>{isExpired ? "Review expired" : `Expires in ${formatRemaining(remainingMs)}`}</span>
        </span>
      </div>

      {previewRefreshNotice && (
        <div className="tg-callout tg-callout-warn" role="status">
          <span>{previewRefreshNotice}</span>
        </div>
      )}

      {ambiguousOutcome && (
        <div className="tg-callout tg-callout-warn" role="alert" style={{ flexDirection: "column", gap: "10px" }}>
          <span>
            <strong>Outcome could not be confirmed.</strong> Check your authoritative order history before submitting a new order.
          </span>
          <Link to="/orders" className="tg-btn tg-btn-primary tg-btn-sm">
            Check order history
          </Link>
        </div>
      )}

      {invalidatedReason && (
        <div className="tg-callout tg-callout-warn" role="alert" style={{ flexDirection: "column", gap: "10px" }}>
          <span>{invalidatedReason}</span>
          <Link to="/basket" className="tg-btn tg-btn-primary tg-btn-sm">
            Return to basket
          </Link>
        </div>
      )}

      {isExpired && !invalidatedReason && (
        <div className="tg-callout tg-callout-err" role="alert" style={{ flexDirection: "column", gap: "10px" }}>
          <span>
            This order review has expired. Return to your basket to generate a fresh preview and confirm again.
          </span>
          <Link to="/basket" className="tg-btn tg-btn-primary tg-btn-sm">
            Refresh review in basket
          </Link>
        </div>
      )}

      {ambiguousConsent && (
        <div className="tg-callout tg-callout-warn" role="alert" style={{ flexDirection: "column", gap: "10px" }}>
          <span>
            <strong>Approval status could not be confirmed.</strong> Return to your basket to create a fresh review before approving again.
          </span>
          <Link to="/basket" className="tg-btn tg-btn-primary tg-btn-sm">
            Return to basket
          </Link>
        </div>
      )}

      {actionError && !ambiguousOutcome && !ambiguousConsent && (
        <div className="tg-callout tg-callout-err" role="alert">
          <span>{actionError}</span>
        </div>
      )}

      {budgetWarnings.map((w) => (
        <div key={w.code} className="tg-callout tg-callout-warn" role="status">
          <span>
            <strong>Above preferred budget:</strong> {w.message}
          </span>
        </div>
      ))}

      <div className="tg-commerce-grid">
        <section aria-label="Order items preview">
          <div className="tg-surface-card">
            <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center", gap: "10px", marginBottom: "12px", flexWrap: "wrap" }}>
              <h2 style={{ fontFamily: "var(--font-display)", margin: 0, fontSize: "1.28rem" }}>
                {preview.restaurant.name}
              </h2>
              <Badge tone="neutral">
                {preview.eta_is_estimated
                  ? `~${preview.eta_minutes} min est. (incl. prep)`
                  : `${preview.eta_minutes} min (incl. prep)`}
              </Badge>
            </div>

            {preview.items.map((item) => (
              <div key={item.dish_id} className="tg-sum-row" style={{ borderBottom: "1px solid var(--color-border)", padding: "10px 0" }}>
                <span>
                  <strong className="num">{item.quantity} ×</strong> {item.name}
                </span>
                <span className="num" style={{ fontWeight: 600 }}>
                  {formatRupees(item.unit_price * item.quantity)}
                </span>
              </div>
            ))}

            <div className="tg-sum-row is-total">
              <span>Total to approve</span>
              <span className="num">{formatRupees(preview.total_amount)}</span>
            </div>
            <div className="tg-checkout-delivery">
              <PinIcon width="15" height="15" />
              <span>
                Delivery city: <strong>{user?.profile.city ?? "—"}</strong> ·{" "}
                {preview.eta_source === "user_coordinates"
                  ? "Using your saved location"
                  : "Estimated from your city centre"}
              </span>
            </div>
            <p className="tg-hint" style={{ margin: "6px 0 0" }}>
              If you have saved a street address, it is kept private and not displayed here.
            </p>
          </div>

          {!step1Done && (
            <div className="tg-consent-card">
              <h2>Step 1: Approve order details</h2>
              <p>
                Opening this screen does not place an order. Explicitly approve the total of{" "}
                <strong className="num">{formatRupees(preview.total_amount)}</strong> for{" "}
                <strong>{preview.restaurant.name}</strong>.
              </p>
              <Button
                variant="primary"
                loading={consenting}
                disabled={blocked}
                onClick={() => void handleConsent(1)}
              >
                Approve order ({formatRupees(preview.total_amount)})
              </Button>
            </div>
          )}

          {step1Done && needsSecondStep && !step2Done && (
            <div className="tg-consent-card is-step2" role="region" aria-label="Second confirmation required">
              <h2>Step 2: Extra confirmation required</h2>
              <p>
                Because this order is above <strong>₹2,000</strong>, please separately confirm that you want to approve the total amount below before placing it.
              </p>
              <div className="tg-consent-amount num">
                {formatRupees(preview.total_amount)}
              </div>
              <Button
                variant="primary"
                loading={consenting}
                disabled={blocked}
                onClick={() => void handleConsent(2)}
              >
                Confirm {formatRupees(preview.total_amount)} &amp; continue
              </Button>
            </div>
          )}

          {readyToPlace && (
            <div className="tg-consent-card" role="region" aria-label="Ready to place order">
              <div style={{ display: "flex", alignItems: "center", gap: "8px", marginBottom: "8px" }}>
                <Badge tone="safe">
                  {needsSecondStep ? "Both approvals recorded" : "Approval recorded"}
                </Badge>
              </div>
              <h2>Ready to place your order</h2>
              <p>
                Clicking below submits your order to <strong>{preview.restaurant.name}</strong> for{" "}
                <strong className="num">{formatRupees(preview.total_amount)}</strong>.
              </p>
              <Button
                variant="primary"
                loading={placing}
                disabled={blocked}
                onClick={() => void handlePlaceOrder()}
              >
                Place order ({formatRupees(preview.total_amount)})
              </Button>
            </div>
          )}
        </section>

        <aside className="tg-summary-card" aria-label="Confirmation status">
          <h2>Confirmation checklist</h2>
          <div className="tg-sum-row">
            <span>1. Preview generated</span>
            <Badge tone="safe">Done</Badge>
          </div>
          <div className="tg-sum-row">
            <span>2. First approval</span>
            <Badge tone={step1Done ? "safe" : "neutral"}>
              {step1Done ? "Approved" : "Pending"}
            </Badge>
          </div>
          {needsSecondStep && (
            <div className="tg-sum-row">
              <span>3. Second approval (&gt; ₹2,000)</span>
              <Badge tone={step2Done ? "safe" : "warn"}>
                {step2Done ? "Approved" : "Required"}
              </Badge>
            </div>
          )}
          <div className="tg-sum-row">
            <span>{needsSecondStep ? "4." : "3."} Place order</span>
            <Badge tone={readyToPlace ? "accent" : "neutral"}>
              {readyToPlace ? "Ready" : "Waiting"}
            </Badge>
          </div>
          <p className="tg-hint" style={{ margin: "14px 0 0" }}>
            No online payment is charged here. Totals are confirmed in whole rupees.
          </p>
        </aside>
      </div>
    </Container>
  );
}
