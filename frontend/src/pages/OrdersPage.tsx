import { useCallback, useEffect, useRef, useState } from "react";
import { Link } from "react-router-dom";
import { isAbortError, toFriendlyError } from "../api/errors";
import { listOrdersApi } from "../api/orders";
import type { OrderOut } from "../api/types";
import { useAuth } from "../state/AuthContext";
import { useDocumentTitle } from "../hooks/useDocumentTitle";
import { useCart } from "../state/CartContext";
import { ORDER_STATUS_LABEL, ORDER_STATUS_TONE } from "../utils/constants";
import { formatRupees } from "../utils/format";
import { Badge } from "../components/ui/Badge";
import { Button } from "../components/ui/Button";
import { EmptyState, ErrorState, Skeleton } from "../components/ui/Feedback";
import { EmptyOrdersMark } from "../components/ui/Icons";
import { Container, PageHeading } from "../components/ui/Layout";

function formatTimestamp(iso: string): string {
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return iso;
  return d.toLocaleString("en-IN", {
    dateStyle: "medium",
    timeStyle: "short",
  });
}

export function OrdersPage() {
  useDocumentTitle("Your orders | Twiggy Genie");
  const { user } = useAuth();
  const { lastOrderUpdate } = useCart();
  const userId = user?.id ?? null;

  const [orders, setOrders] = useState<OrderOut[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const seqRef = useRef(0);

  const loadOrders = useCallback(async () => {
    if (!userId) {
      setOrders([]);
      setLoading(false);
      return;
    }
    const seq = ++seqRef.current;
    const controller = new AbortController();
    setLoading(true);
    setError(null);
    try {
      const res = await listOrdersApi(controller.signal);
      if (seq !== seqRef.current || controller.signal.aborted) return;
      setOrders(res.orders);
      setLoading(false);
    } catch (err) {
      if (seq !== seqRef.current || controller.signal.aborted || isAbortError(err)) return;
      setOrders([]);
      setError(toFriendlyError(err));
      setLoading(false);
    }
  }, [userId]);

  useEffect(() => {
    void loadOrders();
  }, [loadOrders, lastOrderUpdate?.id, lastOrderUpdate?.status]);

  return (
    <Container className="tg-page">
      <div style={{ display: "flex", justifyContent: "space-between", alignItems: "flex-end", gap: "12px", flexWrap: "wrap" }}>
        <PageHeading
          title="Your orders"
          description="Track active orders and review your saved order history."
        />
        {!loading && (
          <Button variant="quiet" size="sm" onClick={() => void loadOrders()}>
            Refresh
          </Button>
        )}
      </div>

      {loading && (
        <div style={{ display: "flex", flexDirection: "column", gap: "12px" }}>
          <Skeleton height={86} />
          <Skeleton height={86} />
        </div>
      )}

      {!loading && error && (
        <ErrorState
          title="Couldn't load orders"
          message={error}
          action={
            <Button variant="primary" size="sm" onClick={() => void loadOrders()}>
              Try again
            </Button>
          }
        />
      )}

      {!loading && !error && orders.length === 0 && (
        <EmptyState
          icon={<EmptyOrdersMark />}
          title="No orders yet"
          message="Once you review and place an order, it will appear here with its status timeline."
          action={
            <Link to="/restaurants" className="tg-btn tg-btn-primary">
              Explore restaurants
            </Link>
          }
        />
      )}

      {!loading && !error && orders.length > 0 && (
        <div className="tg-order-list" aria-label="Order history">
          {orders.map((order) => (
            <Link
              key={order.id}
              to={`/orders/${encodeURIComponent(order.id)}`}
              className="tg-order-card"
            >
              <div className="tg-order-card-main">
                <h2 className="tg-order-card-title">
                  Order #{order.id.slice(0, 8)}
                </h2>
                <div className="tg-order-card-meta">
                  <span>{formatTimestamp(order.placed_at)}</span>
                  <span>Kitchen {order.restaurant_id}</span>
                  <span className="num">
                    {order.eta_is_estimated
                      ? `~${order.eta_minutes} min est.`
                      : `${order.eta_minutes} min`}
                  </span>
                </div>
              </div>
              <div className="tg-order-card-side">
                <Badge tone={ORDER_STATUS_TONE[order.status]}>
                  {ORDER_STATUS_LABEL[order.status]}
                </Badge>
                <strong className="num" style={{ fontSize: "1rem" }}>
                  {formatRupees(order.total_amount)}
                </strong>
              </div>
            </Link>
          ))}
        </div>
      )}
    </Container>
  );
}
