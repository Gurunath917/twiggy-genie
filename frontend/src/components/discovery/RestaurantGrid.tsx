import { useEffect, useRef, useState } from "react";
import type { RestaurantOut } from "../../api/types";
import { Button } from "../ui/Button";
import { EmptyState, ErrorState } from "../ui/Feedback";
import { RestaurantCard } from "./RestaurantCard";

export interface RestaurantGridProps {
  restaurants: RestaurantOut[];
  loading: boolean;
  error: string | null;
  savedCity?: string | null;
  openOnly: boolean;
  onRetry: () => void;
  onClearFilters: () => void;
  onShowClosed?: () => void;
}

const SKELETON_COUNT = 6;

export function RestaurantGrid({
  restaurants,
  loading,
  error,
  savedCity,
  openOnly,
  onRetry,
  onClearFilters,
  onShowClosed,
}: RestaurantGridProps) {
  const [announcement, setAnnouncement] = useState("");
  const lastMsgRef = useRef("");

  useEffect(() => {
    let next = "";
    if (loading) {
      next = "Loading kitchens...";
    } else if (error) {
      next = "Unable to load kitchens.";
    } else {
      next =
        restaurants.length === 1
          ? "Showing 1 kitchen."
          : `Showing ${restaurants.length} kitchens.`;
    }
    if (next === lastMsgRef.current) {
      next = `${next}\u00A0`;
    }
    lastMsgRef.current = next;
    setAnnouncement(next);
  }, [loading, error, restaurants.length]);

  return (
    <div className="tg-rest-section">
      {/* Persistent live region so screen readers reliably announce updates */}
      <p className="visually-hidden" role="status" aria-live="polite">
        {announcement}
      </p>

      {loading && (
        <div
          className="tg-rest-grid tg-skeleton-grid"
          aria-busy="true"
          aria-hidden="true"
          {...({ inert: "" } as Record<string, string>)}
        >
          {Array.from({ length: SKELETON_COUNT }, (_, idx) => (
            <div key={idx} className="tg-rest-skel-card">
              <div className="tg-skel-block tg-skel-media" />
              <div className="tg-skel-block tg-skel-title" />
              <div className="tg-skel-block tg-skel-line" />
              <div className="tg-skel-block tg-skel-line-short" />
            </div>
          ))}
        </div>
      )}

      {!loading && error && (
        <ErrorState
          title="Couldn't load kitchens"
          message={error}
          action={
            <Button variant="primary" size="sm" onClick={onRetry}>
              Try again
            </Button>
          }
        />
      )}

      {!loading && !error && restaurants.length === 0 && (
        <EmptyState
          title="No kitchens match these filters"
          message={
            openOnly
              ? "Try clearing a filter, switching cuisine, or including kitchens that are currently closed."
              : "No kitchens matched your search and saved dietary preferences in this city."
          }
          action={
            <div className="tg-empty-actions">
              <Button variant="primary" size="sm" onClick={onClearFilters}>
                Clear filters
              </Button>
              {openOnly && onShowClosed && (
                <Button size="sm" onClick={onShowClosed}>
                  Include closed kitchens
                </Button>
              )}
            </div>
          }
        />
      )}

      {!loading && !error && restaurants.length > 0 && (
        <div className="tg-rest-grid">
          {restaurants.map((restaurant) => (
            <RestaurantCard
              key={restaurant.id}
              restaurant={restaurant}
              savedCity={savedCity}
            />
          ))}
        </div>
      )}
    </div>
  );
}
