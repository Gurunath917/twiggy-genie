import { useEffect, useId, useRef, type ReactNode } from "react";
import { IconButton } from "./Button";
import { CloseIcon } from "./Icons";

export interface DialogProps {
  open: boolean;
  onClose: () => void;
  title: string;
  variant?: "modal" | "drawer";
  children: ReactNode;
  footer?: ReactNode;
}

/**
 * Accessible native <dialog> wrapper following Modern Web Guidance:
 * - No redundant role="dialog" or aria-modal on native showModal().
 * - Scroll containment handled via CSS overscroll-behavior: contain.
 * - Browser handles Esc dismissal and focus restoration automatically.
 */
export function Dialog({
  open,
  onClose,
  title,
  variant = "modal",
  children,
  footer,
}: DialogProps) {
  const ref = useRef<HTMLDialogElement>(null);
  const titleId = useId();

  useEffect(() => {
    const el = ref.current;
    if (!el) return;
    if (open && !el.open) {
      if (typeof el.showModal === "function") {
        el.showModal();
      } else {
        el.setAttribute("open", "");
      }
    } else if (!open && el.open) {
      if (typeof el.close === "function") {
        el.close();
      } else {
        el.removeAttribute("open");
      }
    }
  }, [open]);

  return (
    <dialog
      ref={ref}
      className={variant === "drawer" ? "tg-dialog tg-drawer" : "tg-dialog"}
      aria-labelledby={titleId}
      onClose={() => {
        if (ref.current) ref.current.returnValue = "";
        onClose();
      }}
    >
      <div className="tg-dlg-head">
        <h1 id={titleId}>{title}</h1>
        <IconButton label={`Close ${title}`} onClick={onClose}>
          <CloseIcon />
        </IconButton>
      </div>
      <div className="tg-dlg-body">{children}</div>
      {footer && <div className="tg-dlg-foot">{footer}</div>}
    </dialog>
  );
}

export function Drawer(props: Omit<DialogProps, "variant">) {
  return <Dialog variant="drawer" {...props} />;
}
