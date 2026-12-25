import type { ReactNode } from "react";

export function Container({
  children,
  className = "",
}: {
  children: ReactNode;
  className?: string;
}) {
  return <div className={`tg-container ${className}`.trim()}>{children}</div>;
}

export function PageHeading({
  title,
  description,
}: {
  title: string;
  description?: string;
}) {
  return (
    <div className="tg-page-heading">
      <h1>{title}</h1>
      {description && <p>{description}</p>}
    </div>
  );
}
