import { useMemo } from "react";
import { useSearchParams } from "react-router-dom";
import { useRestaurants } from "../hooks/useRestaurants";
import { useDocumentTitle } from "../hooks/useDocumentTitle";
import { useAuth } from "../state/AuthContext";
import {
  DIET_LABEL,
  SUPPORTED_CITIES,
  SUPPORTED_CUISINES,
} from "../utils/constants";
import { CuisineSelector } from "../components/discovery/CuisineSelector";
import { DiscoveryFilters } from "../components/discovery/DiscoveryFilters";
import { RestaurantGrid } from "../components/discovery/RestaurantGrid";
import { Container, PageHeading } from "../components/ui/Layout";

function parseSupportedCity(raw: string | null, fallback: string): string {
  if (!raw) return fallback;
  const match = SUPPORTED_CITIES.find(
    (c) => c.toLowerCase() === raw.trim().toLowerCase(),
  );
  return match ?? fallback;
}

function parseSupportedCuisine(raw: string | null): string | null {
  if (!raw) return null;
  const match = SUPPORTED_CUISINES.find(
    (c) => c.toLowerCase() === raw.trim().toLowerCase(),
  );
  return match ?? null;
}

function parsePriceBand(raw: string | null): number | null {
  if (!raw) return null;
  if (/^[1-4]$/.test(raw.trim())) {
    return Number(raw.trim());
  }
  return null;
}

export function RestaurantsPage() {
  useDocumentTitle("Browse kitchens | Twiggy Genie");
  const { status, user } = useAuth();
  const [searchParams, setSearchParams] = useSearchParams();

  const isAuth = status === "authenticated" && user !== null;
  const savedCity = isAuth ? user.profile.city : "Bengaluru";

  const browseCity = parseSupportedCity(searchParams.get("city"), savedCity);
  const cuisine = parseSupportedCuisine(searchParams.get("cuisine"));
  const nameQuery = searchParams.get("name_query") ?? "";
  const openOnly = searchParams.get("open_only") !== "false";
  const vegSafe = searchParams.get("veg_safe") === "true";
  const maxPriceBand = parsePriceBand(searchParams.get("max_price_band"));

  const userKey = useMemo(() => {
    if (!isAuth) return null;
    const p = user.profile;
    return `${user.id}|${p.diet}|${p.city}|${p.allergens.join(",")}|${p.budget ?? ""}|${p.lat ?? ""}|${p.lng ?? ""}`;
  }, [isAuth, user]);

  const discovery = useRestaurants(
    {
      city: browseCity,
      cuisine: cuisine ?? undefined,
      name_query: nameQuery.trim() || undefined,
      open_only: openOnly,
      veg_safe:
        isAuth && (user.profile.diet === "veg" || user.profile.diet === "jain")
          ? undefined
          : vegSafe
            ? true
            : undefined,
      max_price_band: maxPriceBand ?? undefined,
    },
    { enabled: isAuth, userKey },
  );

  const updateParam = (key: string, value: string | null) => {
    const next = new URLSearchParams(searchParams);
    if (value === null || value === "") {
      next.delete(key);
    } else {
      next.set(key, value);
    }
    setSearchParams(next, { replace: true });
  };

  const clearFilters = () => {
    setSearchParams({}, { replace: true });
  };

  if (!isAuth) return null;

  return (
    <Container className="tg-page">
      <PageHeading
        title="Discover kitchens"
        description={`Browse kitchens across six cities filtered against your saved ${DIET_LABEL[user.profile.diet].toLowerCase()} profile. Browse menus and add dishes to your basket.`}
      />

      <CuisineSelector
        mode="toggle"
        selectedCuisine={cuisine}
        onSelect={(next) => updateParam("cuisine", next)}
        heading="Filter by cuisine"
      />

      <DiscoveryFilters
        idPrefix="dir-discovery"
        browseCity={browseCity}
        savedCity={savedCity}
        userDiet={user.profile.diet}
        userBudget={user.profile.budget}
        searchQuery={nameQuery}
        cuisine={cuisine}
        openOnly={openOnly}
        vegSafe={vegSafe}
        maxPriceBand={maxPriceBand}
        onCityChange={(nextCity) =>
          updateParam("city", nextCity === savedCity ? null : nextCity)
        }
        onSearchChange={(q) => updateParam("name_query", q)}
        onOpenOnlyChange={(next) => updateParam("open_only", next ? null : "false")}
        onVegSafeChange={(next) => updateParam("veg_safe", next ? "true" : null)}
        onMaxPriceBandChange={(band) =>
          updateParam("max_price_band", band !== null ? String(band) : null)
        }
        onClearAll={clearFilters}
      />

      <div className="tg-results-meta">
        <span className="num">
          {discovery.loading
            ? "Loading kitchens..."
            : discovery.error
              ? "Results unavailable"
              : `${discovery.restaurants.length} ${discovery.restaurants.length === 1 ? "kitchen" : "kitchens"} in ${browseCity}`}
        </span>
        <span>Illustrative cuisine photography · Travel ETA only</span>
      </div>

      <RestaurantGrid
        restaurants={discovery.restaurants}
        loading={discovery.loading}
        error={discovery.error}
        savedCity={savedCity}
        openOnly={openOnly}
        onRetry={discovery.retry}
        onClearFilters={clearFilters}
        onShowClosed={() => updateParam("open_only", "false")}
      />
    </Container>
  );
}
