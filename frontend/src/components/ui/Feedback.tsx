import type { ReactNode } from "react";
import { useToast } from "../../state/ToastContext";

export function Spinner({ label = "Loading..." }: { label?: string }) {
  return (
    <span className="tg-loading-row" role="status" aria-live="polite">
      <span className="tg-spinner" aria-hidden="true" />
      <span>{label}</span>
    </span>
  );
}

export function Skeleton({ height = 88, width = "100%" }: { height?: number; width?: string | number }) {
  return (
    <div
      className="tg-skeleton"
      style={{ height, width }}
      aria-hidden="true"
    />
  );
}

export function EmptyState({
  icon,
  title,
  message,
  action,
}: {
  icon?: ReactNode;
  title: string;
  message: string;
  action?: ReactNode;
}) {
  return (
    <div className="tg-empty" role="status">
      {icon && <div className="tg-empty-icon">{icon}</div>}
      <h2>{title}</h2>
      <p>{message}</p>
      {action}
    </div>
  );
}

export function ErrorState({
  title = "Something went wrong",
  message,
  action,
}: {
  title?: string;
  message: string;
  action?: ReactNode;
}) {
  return (
    <div className="tg-error-box" role="alert">
      <h2>{title}</h2>
      <p>{message}</p>
      {action}
    </div>
  );
}

export function ToastHost() {
  const { toasts, dismiss } = useToast();
  return (
    <div className="tg-toast-host" aria-live="polite" aria-atomic="true">
      {toasts.map((toast) => (
        <div
          key={toast.id}
          role="status"
          className={[
            "tg-toast",
            toast.tone === "error" ? "tg-toast-err" : "",
            toast.tone === "safe" ? "tg-toast-safe" : "",
          ]
            .filter(Boolean)
            .join(" ")}
          onClick={() => dismiss(toast.id)}
        >
          {toast.message}
        </div>
      ))}
    </div>
  );
}
