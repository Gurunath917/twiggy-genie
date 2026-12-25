import { Link } from "react-router-dom";
import type { RestaurantOut } from "../../api/types";
import { getCuisineAsset } from "../../utils/assets";
import { FoodImage } from "../ui/FoodImage";
import { ClockIcon, StarIcon } from "../ui/Icons";

export interface RestaurantCardProps {
  restaurant: RestaurantOut;
  savedCity?: string | null;
}

export function formatPriceBand(band: number): string {
  const clamped = Math.max(1, Math.min(4, Math.trunc(band)));
  return "₹".repeat(clamped);
}

/**
 * Concept D v2 editorial restaurant card.
 * - Uses semantic <article> with a single stretched heading link (no nested controls).
 * - Renders restaurant.description strictly as escaped plain text.
 * - Labels cuisine imagery as illustrative category photography.
 */
export function RestaurantCard({ restaurant, savedCity }: RestaurantCardProps) {
  const asset = getCuisineAsset(restaurant.cuisine);
  const priceLabel = formatPriceBand(restaurant.price_band);
  const isCrossCity =
    Boolean(savedCity) &&
    savedCity!.toLowerCase() !== restaurant.city.toLowerCase();
  const etaText = restaurant.eta_is_estimated
    ? `~${restaurant.eta_minutes} min travel (est.)`
    : `${restaurant.eta_minutes} min travel`;

  return (
    <article
      className={`tg-rest-card ${restaurant.is_open ? "" : "is-closed"}`.trim()}
    >
      <div className="tg-rest-media">
        {asset ? (
          <FoodImage
            src={asset.src}
            alt={`Illustrative ${restaurant.cuisine} category photo for ${restaurant.name}`}
            width={asset.width}
            height={asset.height}
          />
        ) : (
          <div className="tg-food-fallback" role="img" aria-label={`${restaurant.cuisine} category`}>
            {restaurant.cuisine}
          </div>
        )}
        <span className={`tg-media-pill ${restaurant.is_open ? "is-open" : "is-closed"}`}>
          {restaurant.is_open ? "Open" : "Closed"}
        </span>
      </div>

      <header className="tg-rest-head">
        <h3 className="tg-rest-name">
          <Link to={`/restaurants/${encodeURIComponent(restaurant.id)}`} className="tg-card-link">
            {restaurant.name}
          </Link>
        </h3>
        <span
          className="tg-rating-pill num"
          aria-label={`Rated ${restaurant.rating.toFixed(1)} out of 5`}
        >
          <StarIcon />
          <span>{restaurant.rating.toFixed(1)}</span>
        </span>
      </header>

      <div className="tg-rest-content">
        <p className="tg-rest-meta">
          {restaurant.cuisine} · {priceLabel} · {restaurant.city}
          {isCrossCity ? " (browse only)" : ""}
        </p>
        <p className="tg-rest-desc">{restaurant.description}</p>
      </div>

      <footer className="tg-rest-foot">
        <span className="tg-rest-eta num">
          <ClockIcon />
          <span>{etaText}</span>
        </span>
        <span className="tg-rest-cta" aria-hidden="true">
          View menu →
        </span>
      </footer>
    </article>
  );
}
