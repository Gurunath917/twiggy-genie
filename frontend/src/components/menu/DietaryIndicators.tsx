import type { VegType } from "../../api/types";
import { ALLERGEN_LABEL, VEG_TYPE_LABEL } from "../../utils/constants";
import { Badge } from "../ui/Badge";

export function DietMark({
  vegType,
  showLabel = true,
}: {
  vegType: VegType;
  showLabel?: boolean;
}) {
  const label = VEG_TYPE_LABEL[vegType];
  return (
    <span className="tg-diet-indicator">
      <span
        className={`tg-diet-mark is-${vegType}`}
        role="img"
        aria-label={label}
        title={label}
      />
      {showLabel && <span className="tg-diet-label">{label}</span>}
    </span>
  );
}

/**
 * Shown strictly when dish.jain_friendly === true (never inferred from veg status alone).
 */
export function JainBadge({ jainFriendly }: { jainFriendly: boolean }) {
  if (!jainFriendly) return null;
  return <Badge tone="safe">Jain-friendly</Badge>;
}

export function SpiceMeter({ level }: { level: number }) {
  const clamped = Math.max(0, Math.min(5, Math.trunc(level)));
  const descriptor =
    clamped === 0
      ? "Mild"
      : clamped <= 2
        ? "Gentle"
        : clamped === 3
          ? "Medium"
          : "Spicy";

  return (
    <span
      className="tg-spice-wrap"
      role="img"
      aria-label={`Spice level ${clamped} out of 5 (${descriptor})`}
    >
      <span className="tg-spice-meter" aria-hidden="true">
        {[1, 2, 3, 4, 5].map((pip) => (
          <span
            key={pip}
            className={`tg-spice-pip ${pip <= clamped ? "on" : ""}`.trim()}
          />
        ))}
      </span>
      <span className="tg-spice-text num">
        {descriptor} ({clamped}/5)
      </span>
    </span>
  );
}

export function AllergenTags({ allergens }: { allergens: string[] }) {
  if (!allergens || allergens.length === 0) {
    return (
      <span className="tg-allergen-missing">
        No listed allergen tags
      </span>
    );
  }

  return (
    <span className="tg-allergen-list">
      <span className="tg-allergen-prefix">Contains:</span>
      {allergens.map((code) => (
        <Badge key={code} tone="warn">
          {ALLERGEN_LABEL[code] ?? code.replace("_", " ")}
        </Badge>
      ))}
    </span>
  );
}
