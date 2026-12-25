import { useState } from "react";
import { Link } from "react-router-dom";
import type { DietType } from "../../api/types";
import {
  DIET_LABEL,
  PRICE_BAND_OPTIONS,
  SUPPORTED_CITIES,
} from "../../utils/constants";
import { formatRupees } from "../../utils/format";
import { Badge } from "../ui/Badge";
import { Button } from "../ui/Button";
import { PinIcon, SearchIcon, SlidersIcon } from "../ui/Icons";

export interface DiscoveryFiltersProps {
  idPrefix: string;
  browseCity: string;
  savedCity: string;
  userDiet: DietType;
  userBudget: number | null;
  searchQuery: string;
  cuisine: string | null;
  openOnly: boolean;
  vegSafe: boolean;
  maxPriceBand: number | null;
  onCityChange: (city: string) => void;
  onSearchChange: (query: string) => void;
  onOpenOnlyChange: (openOnly: boolean) => void;
  onVegSafeChange: (vegSafe: boolean) => void;
  onMaxPriceBandChange: (band: number | null) => void;
  onClearAll: () => void;
}

export function DiscoveryFilters({
  idPrefix,
  browseCity,
  savedCity,
  userDiet,
  userBudget,
  searchQuery,
  cuisine,
  openOnly,
  vegSafe,
  maxPriceBand,
  onCityChange,
  onSearchChange,
  onOpenOnlyChange,
  onVegSafeChange,
  onMaxPriceBandChange,
  onClearAll,
}: DiscoveryFiltersProps) {
  const [panelOpen, setPanelOpen] = useState(false);
  const panelId = `${idPrefix}-secondary-filters`;
  const isCrossCity = browseCity.toLowerCase() !== savedCity.toLowerCase();
  const profileLocksVegSafe = userDiet === "veg" || userDiet === "jain";

  const secondaryCount =
    (maxPriceBand !== null ? 1 : 0) +
    (!openOnly ? 1 : 0) +
    (!profileLocksVegSafe && vegSafe ? 1 : 0);

  const activeFilters: string[] = [];
  if (isCrossCity) activeFilters.push(`Browsing ${browseCity}`);
  if (cuisine) activeFilters.push(cuisine);
  if (searchQuery.trim()) activeFilters.push(`"${searchQuery.trim()}"`);
  if (!openOnly) activeFilters.push("Including closed");
  if (!profileLocksVegSafe && vegSafe) activeFilters.push("Vegetarian-compatible");
  if (maxPriceBand !== null) activeFilters.push(`Up to ${"₹".repeat(maxPriceBand)}`);

  return (
    <section className="tg-filter-panel" aria-label="Kitchen search and filters">
      <div className="tg-filter-bar">
        <div className="tg-search-field">
          <label htmlFor={`${idPrefix}-search`} className="visually-hidden">
            Search restaurants by name
          </label>
          <span className="tg-search-icon" aria-hidden="true">
            <SearchIcon />
          </span>
          <input
            id={`${idPrefix}-search`}
            type="search"
            maxLength={100}
            className="tg-input tg-search-input"
            placeholder="Search kitchens by name..."
            value={searchQuery}
            onChange={(e) => onSearchChange(e.target.value)}
          />
        </div>

        <div className="tg-primary-controls">
          <div className="tg-inline-select">
            <label htmlFor={`${idPrefix}-city`} className="tg-inline-label">
              <PinIcon />
              <span className="tg-city-label-text">Browse city</span>
            </label>
            <select
              id={`${idPrefix}-city`}
              className="tg-select tg-select-compact"
              value={browseCity}
              onChange={(e) => onCityChange(e.target.value)}
            >
              {SUPPORTED_CITIES.map((city) => (
                <option key={city} value={city}>
                  {city}
                  {city === savedCity ? " (Saved)" : ""}
                </option>
              ))}
            </select>
          </div>

          <button
            type="button"
            className="tg-btn tg-btn-sm tg-filters-toggle"
            aria-expanded={panelOpen}
            aria-controls={panelId}
            onClick={() => setPanelOpen((prev) => !prev)}
          >
            <SlidersIcon />
            <span>
              Filters{secondaryCount > 0 ? ` (${secondaryCount})` : ""}
            </span>
          </button>
        </div>
      </div>

      <div
        id={panelId}
        className={`tg-filter-secondary ${panelOpen ? "is-open" : ""}`.trim()}
      >
        <div className="tg-inline-select">
          <label htmlFor={`${idPrefix}-price`} className="tg-inline-label">
            <span>Price tier</span>
          </label>
          <select
            id={`${idPrefix}-price`}
            className="tg-select tg-select-compact"
            value={maxPriceBand ?? ""}
            onChange={(e) => {
              const raw = e.target.value;
              onMaxPriceBandChange(raw ? Number(raw) : null);
            }}
          >
            <option value="">Any tier</option>
            {PRICE_BAND_OPTIONS.map((opt) => (
              <option key={opt.value} value={opt.value}>
                {opt.label}
              </option>
            ))}
          </select>
        </div>

        <button
          type="button"
          className="tg-f-chip"
          aria-pressed={openOnly}
          onClick={() => onOpenOnlyChange(!openOnly)}
        >
          Open now (IST)
        </button>

        {profileLocksVegSafe ? (
          <Badge tone="safe">
            Profile filter: {DIET_LABEL[userDiet]} options only
          </Badge>
        ) : (
          <button
            type="button"
            className="tg-f-chip"
            aria-pressed={vegSafe}
            onClick={() => onVegSafeChange(!vegSafe)}
          >
            Has veg options
          </button>
        )}

        {userBudget !== null && (
          <span className="tg-soft-budget-note">
            Preferred budget <strong className="num">{formatRupees(userBudget)}</strong> (flexible budget preference)
          </span>
        )}
      </div>

      {activeFilters.length > 0 && (
        <div className="tg-active-filters-bar">
          <span className="tg-hint" aria-live="polite">
            {activeFilters.length} active: {activeFilters.join(" · ")}
          </span>
          <Button variant="quiet" size="sm" onClick={onClearAll}>
            Clear filters
          </Button>
        </div>
      )}

      {isCrossCity && (
        <div className="tg-callout tg-callout-warn tg-cross-city-note" role="status">
          <span>
            Browsing kitchens in <strong>{browseCity}</strong>. Your saved delivery city is{" "}
            <strong>{savedCity}</strong>. Changing browse city does not update your profile or mean these kitchens deliver to {savedCity}.
          </span>
          <Link to="/preferences" className="tg-link" style={{ flexShrink: 0 }}>
            Edit saved city
          </Link>
        </div>
      )}
    </section>
  );
}
