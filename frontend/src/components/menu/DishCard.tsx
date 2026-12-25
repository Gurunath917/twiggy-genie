import type { DishOut } from "../../api/types";
import { formatRupees } from "../../utils/format";
import { Badge } from "../ui/Badge";
import { Button } from "../ui/Button";
import { ClockIcon, StarIcon } from "../ui/Icons";
import {
  AllergenTags,
  DietMark,
  JainBadge,
  SpiceMeter,
} from "./DietaryIndicators";

export interface DishCardProps {
  dish: DishOut;
  preferredBudget: number | null;
  restaurantOpen: boolean;
  quantity?: number;
  busy?: boolean;
  controlsDisabled?: boolean;
  onAdd?: (dish: DishOut) => void;
  onUpdateQuantity?: (dish: DishOut, nextQty: number) => void;
}

/**
 * Editorial menu row keyed strictly by dish.id (duplicate dish names exist in catalog).
 * Renders authoritative cart ADD / quantity controls; backend validation remains mandatory.
 */
export function DishCard({
  dish,
  preferredBudget,
  restaurantOpen,
  quantity = 0,
  busy = false,
  controlsDisabled = false,
  onAdd,
  onUpdateQuantity,
}: DishCardProps) {
  const overBudget = preferredBudget !== null && dish.price > preferredBudget;

  return (
    <article
      className={`tg-dish-row ${restaurantOpen ? "" : "is-closed-menu"}`.trim()}
      data-dish-id={dish.id}
    >
      <div className="tg-dish-main">
        <div className="tg-dish-flags">
          <DietMark vegType={dish.veg_type} />
          <JainBadge jainFriendly={dish.jain_friendly} />
          {overBudget && (
            <Badge tone="warn">Above preferred budget</Badge>
          )}
        </div>

        <h3 className="tg-dish-title">{dish.name}</h3>

        <div className="tg-dish-meta">
          <SpiceMeter level={dish.spice_level} />
          <span className="tg-meta-item num">
            <ClockIcon />
            <span>{dish.prep_minutes} min prep</span>
          </span>
          <span
            className="tg-meta-item num"
            aria-label={`Dish rating ${dish.rating.toFixed(1)} out of 5`}
          >
            <StarIcon />
            <span>{dish.rating.toFixed(1)}</span>
          </span>
        </div>

        <div className="tg-dish-allergens">
          <AllergenTags allergens={dish.allergens} />
        </div>
      </div>

      <div className="tg-dish-side">
        <span className="tg-dish-price num">{formatRupees(dish.price)}</span>
        {!restaurantOpen ? (
          <span className="tg-order-boundary">Kitchen closed</span>
        ) : quantity > 0 && onUpdateQuantity ? (
          <div className="tg-qty-ctrl" role="group" aria-label={`Quantity for ${dish.name}`}>
            <button
              type="button"
              aria-label={`Decrease quantity of ${dish.name}`}
              disabled={controlsDisabled}
              onClick={() => onUpdateQuantity(dish, quantity - 1)}
            >
              −
            </button>
            <span className="num" aria-live="polite">
              {busy ? "…" : quantity}
            </span>
            <button
              type="button"
              aria-label={`Increase quantity of ${dish.name}`}
              disabled={controlsDisabled || quantity >= 50}
              onClick={() => onUpdateQuantity(dish, quantity + 1)}
            >
              +
            </button>
          </div>
        ) : onAdd ? (
          <Button
            variant="primary"
            size="sm"
            className="tg-add-btn"
            loading={busy}
            disabled={controlsDisabled}
            aria-label={`Add ${dish.name}`}
            onClick={() => onAdd(dish)}
          >
            ADD
          </Button>
        ) : null}
      </div>
    </article>
  );
}
