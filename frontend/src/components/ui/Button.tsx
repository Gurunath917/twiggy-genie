import type { ButtonHTMLAttributes, ReactNode } from "react";

export type ButtonVariant = "default" | "primary" | "dark" | "danger" | "quiet";

export interface ButtonProps extends ButtonHTMLAttributes<HTMLButtonElement> {
  variant?: ButtonVariant;
  size?: "md" | "sm";
  pill?: boolean;
  fullWidth?: boolean;
  loading?: boolean;
}

export function Button({
  variant = "default",
  size = "md",
  pill = false,
  fullWidth = false,
  loading = false,
  disabled,
  className = "",
  type = "button",
  children,
  ...rest
}: ButtonProps) {
  const classes = [
    "tg-btn",
    variant !== "default" ? `tg-btn-${variant}` : "",
    size === "sm" ? "tg-btn-sm" : "",
    pill ? "tg-btn-pill" : "",
    fullWidth ? "tg-btn-full" : "",
    className,
  ]
    .filter(Boolean)
    .join(" ");

  return (
    <button type={type} className={classes} disabled={disabled || loading} aria-busy={loading || undefined} {...rest}>
      {loading && <span className="tg-spinner" aria-hidden="true" />}
      {children}
    </button>
  );
}

export interface IconButtonProps extends ButtonHTMLAttributes<HTMLButtonElement> {
  label: string;
  children: ReactNode;
}

export function IconButton({ label, className = "", type = "button", children, ...rest }: IconButtonProps) {
  return (
    <button type={type} className={`tg-icon-btn ${className}`.trim()} aria-label={label} {...rest}>
      {children}
    </button>
  );
}
