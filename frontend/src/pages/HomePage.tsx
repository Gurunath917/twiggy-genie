import { useMemo, useState, type FormEvent } from "react";
import { Link, useNavigate } from "react-router-dom";
import { useRestaurants } from "../hooks/useRestaurants";
import { useDocumentTitle } from "../hooks/useDocumentTitle";
import { useAuth } from "../state/AuthContext";
import { useGenie } from "../state/GenieContext";
import { HERO_FOOD_ASSET } from "../utils/assets";
import { DIET_LABEL } from "../utils/constants";
import { formatRupees } from "../utils/format";
import { CuisineSelector } from "../components/discovery/CuisineSelector";
import { DiscoveryFilters } from "../components/discovery/DiscoveryFilters";
import { RestaurantGrid } from "../components/discovery/RestaurantGrid";
import { Button } from "../components/ui/Button";
import { FoodImage } from "../components/ui/FoodImage";
import { CheckIcon, SearchIcon } from "../components/ui/Icons";
import { Container } from "../components/ui/Layout";

function buildUserKey(user: {
  id: string;
  profile: {
    diet: string;
    city: string;
    allergens: string[];
    budget: number | null;
    lat: number | null;
    lng: number | null;
  };
} | null): string | null {
  if (!user) return null;
  const p = user.profile;
  return `${user.id}|${p.diet}|${p.city}|${p.allergens.join(",")}|${p.budget ?? ""}|${p.lat ?? ""}|${p.lng ?? ""}`;
}

export function HomePage() {
  useDocumentTitle("Twiggy Genie — Food for your table");
  const { status, user } = useAuth();
  const { stagePendingCraving } = useGenie();
  const navigate = useNavigate();
  const isAuth = status === "authenticated" && user !== null;
  const savedCity = isAuth ? user.profile.city : "Bengaluru";

  const [craving, setCraving] = useState("");
  const [browseCityOverride, setBrowseCityOverride] = useState<string | null>(null);
  const [selectedCuisine, setSelectedCuisine] = useState<string | null>(null);
  const [searchQuery, setSearchQuery] = useState("");
  const [openOnly, setOpenOnly] = useState(true);
  const [vegSafe, setVegSafe] = useState(false);
  const [maxPriceBand, setMaxPriceBand] = useState<number | null>(null);

  const effectiveCity = browseCityOverride ?? savedCity;
  const userKey = useMemo(() => buildUserKey(isAuth ? user : null), [isAuth, user]);

  const discovery = useRestaurants(
    {
      city: effectiveCity,
      cuisine: selectedCuisine ?? undefined,
      name_query: searchQuery.trim() || undefined,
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

  const clearFilters = () => {
    setBrowseCityOverride(null);
    setSelectedCuisine(null);
    setSearchQuery("");
    setOpenOnly(true);
    setVegSafe(false);
    setMaxPriceBand(null);
  };

  const handleCravingSubmit = (e: FormEvent) => {
    e.preventDefault();
    const trimmed = craving.trim();
    if (trimmed) {
      stagePendingCraving(trimmed);
    }
    // Keep customer craving text strictly in memory — never expose it in URLs, history, or login redirects.
    navigate("/genie");
  };

  const directoryParams = new URLSearchParams();
  if (effectiveCity && effectiveCity !== savedCity) directoryParams.set("city", effectiveCity);
  if (selectedCuisine) directoryParams.set("cuisine", selectedCuisine);
  if (searchQuery.trim()) directoryParams.set("name_query", searchQuery.trim());
  if (!openOnly) directoryParams.set("open_only", "false");
  if (vegSafe) directoryParams.set("veg_safe", "true");
  if (maxPriceBand !== null) directoryParams.set("max_price_band", String(maxPriceBand));
  const directoryHref = directoryParams.toString()
    ? `/restaurants?${directoryParams.toString()}`
    : "/restaurants";

  const kickerText = isAuth
    ? `${DIET_LABEL[user.profile.diet]}${
        user.profile.allergens.length > 0
          ? ` · Avoiding ${user.profile.allergens.map((a) => a.replace("_", " ")).join(", ")}`
          : ""
      } · ${user.profile.city}`
    : "Thoughtful meal discovery across 6 Indian cities";

  return (
    <>
      <section className="tg-hero-band">
        <div className="tg-hero">
          <div>
            <div className="tg-hero-kicker">
              <CheckIcon />
              <span>{kickerText}</span>
            </div>
            <h1>Good food, tailored to your table.</h1>
            <p className="tg-hero-lead">
              Discover meals that match your taste, dietary needs and budget.
            </p>

            <form className="tg-hero-crave" onSubmit={handleCravingSubmit} role="search" aria-label="Ask Genie what you are craving">
              <span className="tg-hero-crave-icon" aria-hidden="true">
                <SearchIcon />
              </span>
              <label htmlFor="hero-craving-input" className="visually-hidden">
                Describe what you feel like eating
              </label>
              <input
                id="hero-craving-input"
                type="text"
                maxLength={200}
                placeholder="What are you craving today?"
                value={craving}
                onChange={(e) => setCraving(e.target.value)}
              />
              <Button type="submit" variant="primary" size="sm">
                Ask Genie
              </Button>
            </form>

            <div className="tg-hero-actions">
              <Link to={directoryHref} className="tg-btn">
                Explore restaurants
              </Link>
              {isAuth && user.profile.budget !== null && (
                <Link to="/preferences" className="tg-btn tg-btn-quiet">
                  Preferred budget {formatRupees(user.profile.budget)}
                </Link>
              )}
            </div>

            <div className="tg-hero-pills" aria-label="Quick discovery shortcuts">
              <Link to="/restaurants?open_only=true&max_price_band=2" className="tg-q-pill">
                Open &amp; affordable
              </Link>
              <Link to="/restaurants?cuisine=South%20Indian" className="tg-q-pill">
                South Indian
              </Link>
              <Link to="/restaurants?cuisine=Healthy" className="tg-q-pill">
                Healthy bowls
              </Link>
            </div>
          </div>

          <figure className="tg-hero-figure">
            <div className="tg-hero-img-wrap">
              <FoodImage
                src={HERO_FOOD_ASSET.src}
                alt={HERO_FOOD_ASSET.alt}
                width={HERO_FOOD_ASSET.width}
                height={HERO_FOOD_ASSET.height}
                eager
                priority="high"
              />
            </div>
          </figure>
        </div>
      </section>

      <Container className="tg-page">
        <div className="tg-section-head" style={{ marginTop: 0 }}>
          <div>
            <h2>Explore by cuisine</h2>
            <p>Explore your favourite flavours.</p>
          </div>
          {isAuth && selectedCuisine ? (
            <Button variant="quiet" size="sm" onClick={() => setSelectedCuisine(null)}>
              All cuisines
            </Button>
          ) : (
            <Link to="/restaurants" className="tg-btn tg-btn-quiet tg-btn-sm">
              All cuisines
            </Link>
          )}
        </div>

        <CuisineSelector
          mode={isAuth ? "toggle" : "link"}
          selectedCuisine={selectedCuisine}
          onSelect={setSelectedCuisine}
        />

        {isAuth ? (
          <section aria-labelledby="matched-heading" style={{ marginTop: "32px" }}>
            <div className="tg-section-head" style={{ marginTop: 0 }}>
              <div>
                <h2 id="matched-heading">Picked for your preferences</h2>
                <p>
                  Open restaurants in <strong>{effectiveCity}</strong> matching your{" "}
                  {DIET_LABEL[user.profile.diet].toLowerCase()} preference.
                </p>
              </div>
              <Link to={directoryHref} className="tg-btn tg-btn-quiet tg-btn-sm">
                View all restaurants
              </Link>
            </div>

            <DiscoveryFilters
              idPrefix="home-discovery"
              browseCity={effectiveCity}
              savedCity={savedCity}
              userDiet={user.profile.diet}
              userBudget={user.profile.budget}
              searchQuery={searchQuery}
              cuisine={selectedCuisine}
              openOnly={openOnly}
              vegSafe={vegSafe}
              maxPriceBand={maxPriceBand}
              onCityChange={(nextCity) => setBrowseCityOverride(nextCity)}
              onSearchChange={setSearchQuery}
              onOpenOnlyChange={setOpenOnly}
              onVegSafeChange={setVegSafe}
              onMaxPriceBandChange={setMaxPriceBand}
              onClearAll={clearFilters}
            />

            <div className="tg-results-meta">
              <span className="num">
                {discovery.loading
                  ? "Finding restaurants..."
                  : discovery.error
                    ? "Results unavailable"
                    : `${discovery.restaurants.length} ${discovery.restaurants.length === 1 ? "restaurant" : "restaurants"} in ${effectiveCity}`}
              </span>
              <span>Estimated travel time shown</span>
            </div>

            <RestaurantGrid
              restaurants={discovery.restaurants}
              loading={discovery.loading}
              error={discovery.error}
              savedCity={savedCity}
              openOnly={openOnly}
              onRetry={discovery.retry}
              onClearFilters={clearFilters}
              onShowClosed={() => setOpenOnly(false)}
            />
          </section>
        ) : (
          <section className="tg-next-card" aria-labelledby="matched-heading">
            <div>
              <h2 id="matched-heading">Restaurants for you</h2>
              <p>
                Personalize your city, dietary preference, allergens and budget to browse menus tailored to your table.
              </p>
            </div>
            <div style={{ display: "flex", gap: "10px", flexWrap: "wrap" }}>
              <Link to="/register" className="tg-btn tg-btn-primary">
                Create account
              </Link>
            </div>
          </section>
        )}
      </Container>
    </>
  );
}
