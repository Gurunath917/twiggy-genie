import { useCallback, useEffect, useRef, useState } from "react";
import { Link, useLocation, useParams } from "react-router-dom";
import { ApiError, isAbortError, toFriendlyError } from "../api/errors";
import { cancelOrderApi, getOrderDetailApi } from "../api/orders";
import type { OrderDetailResponse } from "../api/types";
import { useAuth } from "../state/AuthContext";
import { useDocumentTitle } from "../hooks/useDocumentTitle";
import { useCart } from "../state/CartContext";
import { useToast } from "../state/ToastContext";
import {
  CANCELLABLE_ORDER_STATUSES,
  ORDER_STATUS_LABEL,
  ORDER_STATUS_TONE,
  TERMINAL_ORDER_STATUSES,
} from "../utils/constants";
import { formatRupees } from "../utils/format";
import { Badge } from "../components/ui/Badge";
import { Button } from "../components/ui/Button";
import { Dialog } from "../components/ui/Dialog";
import { ErrorState, Skeleton } from "../components/ui/Feedback";
import { InputField } from "../components/ui/Fields";
import { ArrowLeftIcon, ClockIcon } from "../components/ui/Icons";
import { Container, PageHeading } from "../components/ui/Layout";

const POLL_INTERVAL_MS = 15_000;

function formatTimestamp(iso: string): string {
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return iso;
  return d.toLocaleString("en-IN", {
    dateStyle: "medium",
    timeStyle: "short",
  });
}

interface PlacementLocationState {
  verifiedPlacedOrderId?: string;
  verifiedPlacedUserId?: string;
}

export function OrderDetailPage() {
  useDocumentTitle("Order details | Twiggy Genie");
  const { id } = useParams<{ id: string }>();
  const location = useLocation();
  const navState = (location.state ?? {}) as PlacementLocationState;

  const { user } = useAuth();
  const {
    notifyOrderUpdated,
    verifiedPlacement,
    getSessionEpoch,
    getActiveUserId,
  } = useCart();
  const { notify } = useToast();
  const userId = user?.id ?? null;

  const [detail, setDetail] = useState<OrderDetailResponse | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [notFound, setNotFound] = useState(false);

  const [cancelOpen, setCancelOpen] = useState(false);
  const [cancelReason, setCancelReason] = useState("");
  const [cancelling, setCancelling] = useState(false);
  const [cancelError, setCancelError] = useState<string | null>(null);
  const [cancelUncertain, setCancelUncertain] = useState(false);
  const [pollPaused, setPollPaused] = useState(false);

  const seqRef = useRef(0);
  const pollInFlightRef = useRef(false);
  const cancelLockRef = useRef(false);
  const activeControllerRef = useRef<AbortController | null>(null);

  const loadDetail = useCallback(
    async (opts?: { silent?: boolean }) => {
      if (!userId || !id) {
        setDetail(null);
        setLoading(false);
        return false;
      }
      if (opts?.silent && pollInFlightRef.current) return true;
      activeControllerRef.current?.abort();
      const seq = ++seqRef.current;
      const controller = new AbortController();
      activeControllerRef.current = controller;
      pollInFlightRef.current = true;
      if (!opts?.silent) {
        setLoading(true);
        setError(null);
        setNotFound(false);
      }
      try {
        const res = await getOrderDetailApi(id, controller.signal);
        if (seq !== seqRef.current || controller.signal.aborted) return false;
        setDetail(res);
        setError(null);
        setNotFound(false);
        setLoading(false);
        setCancelUncertain(false);
        setPollPaused(false);
        return !TERMINAL_ORDER_STATUSES.has(res.order.status);
      } catch (err) {
        if (seq !== seqRef.current || controller.signal.aborted || isAbortError(err)) {
          return false;
        }
        if (opts?.silent) {
          setPollPaused(true);
        }
        if (err instanceof ApiError && err.status === 404) {
          setDetail(null);
          setNotFound(true);
        }
        if (!opts?.silent) {
          setError(toFriendlyError(err));
          setLoading(false);
        }
        return false;
      } finally {
        pollInFlightRef.current = false;
      }
    },
    [id, userId],
  );

  // Initial load on user/order change; abort any in-flight request on unmount.
  useEffect(() => {
    setDetail(null);
    setCancelOpen(false);
    setCancelReason("");
    setCancelError(null);
    setCancelUncertain(false);
    void loadDetail();
    return () => {
      activeControllerRef.current?.abort();
      activeControllerRef.current = null;
    };
  }, [loadDetail]);

  // Bounded polling ONLY for active non-terminal orders; stops on terminal/error/unmount/logout.
  const orderStatus = detail?.order.status ?? null;
  useEffect(() => {
    if (!userId || !id || !orderStatus || pollPaused || TERMINAL_ORDER_STATUSES.has(orderStatus)) {
      return;
    }
    const timer = window.setInterval(() => {
      void loadDetail({ silent: true });
    }, POLL_INTERVAL_MS);
    return () => window.clearInterval(timer);
  }, [userId, id, orderStatus, pollPaused, loadDetail]);

  const handleConfirmCancel = async () => {
    if (!detail || cancelLockRef.current) return;
    const epoch = getSessionEpoch();
    const uid = getActiveUserId();
    cancelLockRef.current = true;
    setCancelError(null);
    setCancelling(true);
    try {
      const trimmed = cancelReason.trim();
      const res = await cancelOrderApi(
        detail.order.id,
        trimmed ? { reason: trimmed } : {},
      );
      if (epoch !== getSessionEpoch() || uid !== getActiveUserId()) {
        return;
      }
      setCancelOpen(false);
      setCancelReason("");
      notifyOrderUpdated(res.order);
      notify("Order cancelled.");
      await loadDetail({ silent: false });
    } catch (err) {
      if (epoch !== getSessionEpoch() || uid !== getActiveUserId()) {
        return;
      }
      if (
        err instanceof ApiError &&
        (err.status === 0 || err.code === "NETWORK_ERROR" || err.status >= 500)
      ) {
        setCancelOpen(false);
        setCancelUncertain(true);
        setPollPaused(true);
        setCancelError(
          "We couldn't confirm whether your cancellation went through. Refresh the order status before trying again.",
        );
      } else {
        setCancelError(toFriendlyError(err));
        if (err instanceof ApiError && err.code === "INVALID_STATE_TRANSITION") {
          setCancelOpen(false);
          await loadDetail({ silent: false });
        }
      }
    } finally {
      cancelLockRef.current = false;
      if (epoch === getSessionEpoch()) {
        setCancelling(false);
      }
    }
  };

  if (loading && !detail) {
    return (
      <Container className="tg-page">
        <Link to="/orders" className="tg-back-link">
          <ArrowLeftIcon />
          <span>Back to orders</span>
        </Link>
        <Skeleton height={160} />
      </Container>
    );
  }

  if (notFound || (error && !detail)) {
    return (
      <Container className="tg-page">
        <Link to="/orders" className="tg-back-link">
          <ArrowLeftIcon />
          <span>Back to orders</span>
        </Link>
        <ErrorState
          title={notFound ? "Order not found" : "Couldn't load order"}
          message={notFound ? "We couldn't find that order in your account." : error!}
          action={
            notFound ? (
              <Link to="/orders" className="tg-btn tg-btn-primary tg-btn-sm">
                View all orders
              </Link>
            ) : (
              <Button variant="primary" size="sm" onClick={() => void loadDetail()}>
                Try again
              </Button>
            )
          }
        />
      </Container>
    );
  }

  if (!detail) return null;
  const { order, events } = detail;
  const canCancel = CANCELLABLE_ORDER_STATUSES.has(order.status) && !cancelUncertain;
  const isVerifiedJustPlaced =
    Boolean(userId) &&
    order.status === "PLACED" &&
    navState.verifiedPlacedOrderId === order.id &&
    navState.verifiedPlacedUserId === userId &&
    verifiedPlacement?.orderId === order.id &&
    verifiedPlacement?.userId === userId;

  return (
    <Container className="tg-page">
      <Link to="/orders" className="tg-back-link">
        <ArrowLeftIcon />
        <span>Back to orders</span>
      </Link>

      {isVerifiedJustPlaced && (
        <div className="tg-callout tg-callout-safe" role="status">
          <span>
            <strong>Order placed!</strong> Your order has been recorded and confirmed.
          </span>
        </div>
      )}

      {cancelError && (
        <div className={`tg-callout ${cancelUncertain ? "tg-callout-warn" : "tg-callout-err"}`} role="alert">
          <span style={{ flex: 1 }}>{cancelError}</span>
          <Button size="sm" onClick={() => void loadDetail()}>
            Refresh status
          </Button>
        </div>
      )}

      <div style={{ display: "flex", justifyContent: "space-between", alignItems: "flex-start", gap: "12px", flexWrap: "wrap", marginBottom: "18px" }}>
        <PageHeading
          title={`Order #${order.id.slice(0, 8)}`}
          description={`Placed ${formatTimestamp(order.placed_at)} · Kitchen ${order.restaurant_id}`}
        />
        <div style={{ display: "flex", gap: "8px", alignItems: "center" }}>
          <Badge tone={ORDER_STATUS_TONE[order.status]}>
            {ORDER_STATUS_LABEL[order.status]}
          </Badge>
          <Button variant="quiet" size="sm" onClick={() => void loadDetail()}>
            Refresh
          </Button>
        </div>
      </div>

      <div className="tg-commerce-grid">
        <section className="tg-surface-card" aria-label="Order status timeline">
          <h2 style={{ fontFamily: "var(--font-display)", fontSize: "1.22rem", margin: "0 0 16px" }}>
            Status timeline
          </h2>
          <ol className="tg-timeline">
            {events.map((ev, idx) => (
              <li key={`${ev.to_status}-${ev.occurred_at}-${idx}`} className="tg-timeline-item">
                <span
                  className={`tg-timeline-dot ${ev.to_status === "CANCELLED" ? "is-cancelled" : ""}`.trim()}
                  aria-hidden="true"
                />
                <div>
                  <strong style={{ display: "block", fontSize: "0.94rem" }}>
                    {ORDER_STATUS_LABEL[ev.to_status]}
                  </strong>
                  <span className="tg-hint">{formatTimestamp(ev.occurred_at)}</span>
                </div>
              </li>
            ))}
          </ol>
          <p className="tg-hint" style={{ margin: "6px 0 0" }}>
            Status progression is simulated for demonstration and advances independently of the estimated delivery time. Line-item snapshots and delivery address details remain private.
          </p>
        </section>

        <aside className="tg-summary-card" aria-label="Order summary">
          <h2>Order details</h2>
          <div className="tg-sum-row">
            <span>Reference</span>
            <span className="mono" style={{ fontSize: "0.78rem" }}>{order.id.slice(0, 8)}</span>
          </div>
          <div className="tg-sum-row">
            <span>Kitchen</span>
            <span>{order.restaurant_id}</span>
          </div>
          <div className="tg-sum-row">
            <span>Delivery estimate</span>
            <span className="tg-meta-item num">
              <ClockIcon />
              <span>
                {order.eta_is_estimated
                  ? `~${order.eta_minutes} min est.`
                  : `${order.eta_minutes} min`}
              </span>
            </span>
          </div>
          <div className="tg-sum-row is-total">
            <span>Total</span>
            <span className="num">{formatRupees(order.total_amount)}</span>
          </div>

          {canCancel && (
            <div style={{ marginTop: "16px" }}>
              <Button
                variant="danger"
                fullWidth
                onClick={() => {
                  setCancelError(null);
                  setCancelOpen(true);
                }}
              >
                Cancel order
              </Button>
            </div>
          )}
        </aside>
      </div>

      <Dialog
        open={cancelOpen}
        onClose={() => setCancelOpen(false)}
        title="Cancel this order?"
        footer={
          <>
            <Button variant="quiet" onClick={() => setCancelOpen(false)} disabled={cancelling}>
              Keep order
            </Button>
            <Button
              variant="danger"
              loading={cancelling}
              onClick={() => void handleConfirmCancel()}
            >
              Confirm cancellation
            </Button>
          </>
        }
      >
        <p style={{ margin: "0 0 14px", color: "var(--color-ink-soft)" }}>
          Cancelling stops this order for <strong className="num">{formatRupees(order.total_amount)}</strong>. Your current basket will not be affected.
        </p>
        <InputField
          id="cancel-reason"
          label="Reason (optional)"
          maxLength={255}
          placeholder="e.g. Plans changed"
          value={cancelReason}
          onChange={(e) => setCancelReason(e.target.value)}
        />
      </Dialog>
    </Container>
  );
}
