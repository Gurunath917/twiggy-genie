import { Link } from "react-router-dom";
import { CUISINE_ASSETS } from "../../utils/assets";
import { FoodImage } from "../ui/FoodImage";

export interface CuisineSelectorProps {
  selectedCuisine?: string | null;
  onSelect?: (cuisine: string | null) => void;
  mode?: "toggle" | "link";
  heading?: string;
}

/**
 * Eight approved cuisine categories backed by Concept D v2 local WebP photography.
 * Supports toggle mode (interactive discovery filters) and link mode (signed-out storefront).
 */
export function CuisineSelector({
  selectedCuisine = null,
  onSelect,
  mode = "toggle",
  heading = "Cuisine categories",
}: CuisineSelectorProps) {
  return (
    <div className="tg-cuisine-grid" role="group" aria-label={heading}>
      {CUISINE_ASSETS.map((cuisine) => {
        const isSelected =
          selectedCuisine !== null &&
          selectedCuisine.toLowerCase() === cuisine.key.toLowerCase();

        if (mode === "link" || !onSelect) {
          return (
            <Link
              key={cuisine.key}
              to={`/restaurants?cuisine=${encodeURIComponent(cuisine.key)}`}
              className="tg-cuisine-card"
            >
              <div className="tg-cuisine-img">
                <FoodImage
                  src={cuisine.src}
                  alt={cuisine.alt}
                  width={cuisine.width}
                  height={cuisine.height}
                />
              </div>
              <span>{cuisine.key}</span>
            </Link>
          );
        }

        return (
          <button
            key={cuisine.key}
            type="button"
            className="tg-cuisine-card tg-cuisine-btn"
            aria-pressed={isSelected}
            onClick={() => onSelect(isSelected ? null : cuisine.key)}
          >
            <div className="tg-cuisine-img">
              <FoodImage
                src={cuisine.src}
                alt={cuisine.alt}
                width={cuisine.width}
                height={cuisine.height}
              />
            </div>
            <span>{cuisine.key}</span>
          </button>
        );
      })}
    </div>
  );
}
