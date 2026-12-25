import type { ReactNode } from "react";

export type BadgeTone = "neutral" | "safe" | "warn" | "err" | "accent";

export function Badge({
  tone = "neutral",
  children,
}: {
  tone?: BadgeTone;
  children: ReactNode;
}) {
  const cls = tone === "neutral" ? "tg-badge" : `tg-badge tg-badge-${tone}`;
  return <span className={cls}>{children}</span>;
}
