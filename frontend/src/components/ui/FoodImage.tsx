import { useState } from "react";

export interface FoodImageProps {
  src: string;
  alt: string;
  width: number;
  height: number;
  eager?: boolean;
  priority?: "high" | "low";
  className?: string;
  fallbackLabel?: string;
}

/**
 * Optimized local food image with explicit dimensions, object-fit framing,
 * safe lazy loading (never pairing fetchpriority="high" with loading="lazy"),
 * and graceful fallback when an asset fails to load.
 */
export function FoodImage({
  src,
  alt,
  width,
  height,
  eager = false,
  priority,
  className = "",
  fallbackLabel = "Category image unavailable",
}: FoodImageProps) {
  const [failed, setFailed] = useState(false);

  if (failed) {
    return (
      <div className={`tg-food-fallback ${className}`.trim()} role="img" aria-label={alt}>
        {fallbackLabel}
      </div>
    );
  }

  const priorityAttr = priority === "high" ? ({ fetchpriority: "high" } as Record<string, string>) : {};

  return (
    <img
      src={src}
      alt={alt}
      width={width}
      height={height}
      loading={eager ? undefined : "lazy"}
      decoding={eager ? "sync" : "async"}
      className={`tg-food-img ${className}`.trim()}
      onError={() => setFailed(true)}
      {...priorityAttr}
    />
  );
}
