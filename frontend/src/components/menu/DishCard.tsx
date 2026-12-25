import type { DishOut } from "../../api/types";
import { formatRupees } from "../../utils/format";
import { Badge } from "../ui/Badge";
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
}

/**
 * Editorial menu row keyed strictly by dish.id (duplicate dish names exist in catalog).
 * Discovery-only milestone: renders zero fake add-to-basket buttons or mutations.
 */
export function DishCard({ dish, preferredBudget, restaurantOpen }: DishCardProps) {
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
        <span className="tg-order-boundary">
          {restaurantOpen ? "Coming soon." : "Kitchen closed"}
        </span>
      </div>
    </article>
  );
}
