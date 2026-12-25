import { useEffect, useMemo, useRef, useState } from "react";
import { Link, useParams } from "react-router-dom";
import type { AllergenCode, DishOut } from "../api/types";
import { getCartApi } from "../api/cart";
import { useRestaurantMenu } from "../hooks/useRestaurantMenu";
import { useDocumentTitle } from "../hooks/useDocumentTitle";
import { useAuth } from "../state/AuthContext";
import { useCart, type SwitchConflictInfo } from "../state/CartContext";
import { useToast } from "../state/ToastContext";
import { getCuisineAsset } from "../utils/assets";
import {
  ALLERGEN_LABEL,
  DIET_LABEL,
  PG_INT32_MAX,
  SUPPORTED_ALLERGENS,
} from "../utils/constants";
import { formatRupees } from "../utils/format";
import { SwitchRestaurantDialog } from "../components/cart/SwitchRestaurantDialog";
import { formatPriceBand } from "../components/discovery/RestaurantCard";
import { DishCard } from "../components/menu/DishCard";
import { Badge } from "../components/ui/Badge";
import { Button } from "../components/ui/Button";
import { EmptyState, ErrorState } from "../components/ui/Feedback";
import { CheckboxPill, InputField, SelectField } from "../components/ui/Fields";
import { FoodImage } from "../components/ui/FoodImage";
import { ArrowLeftIcon, ClockIcon, SlidersIcon, StarIcon } from "../components/ui/Icons";
import { Container } from "../components/ui/Layout";

const SPICE_VALUES = [0, 1, 2, 3, 4, 5] as const;

export function RestaurantMenuPage() {
  const { id } = useParams<{ id: string }>();
  const { status, user } = useAuth();
  const {
    mutating,
    genieTurnActive,
    pendingDishId,
    getDishQuantity,
    addDish,
    updateQuantity,
    removeItem,
    applyAuthoritativeCart,
    getSessionEpoch,
    getActiveUserId,
  } = useCart();
  const { notify } = useToast();
  const isAuth = status === "authenticated" && user !== null;

  const [cartNotice, setCartNotice] = useState<string | null>(null);
  const [switchConflict, setSwitchConflict] = useState<SwitchConflictInfo | null>(null);
  const [switchDriftWarning, setSwitchDriftWarning] = useState<string | null>(null);
  const [switchChecking, setSwitchChecking] = useState(false);

  const [dishSearch, setDishSearch] = useState("");
  const [vegOnly, setVegOnly] = useState(false);
  const [jainFriendly, setJainFriendly] = useState(false);
  const [maxPriceText, setMaxPriceText] = useState("");
  const [spiceMinText, setSpiceMinText] = useState("");
  const [spiceMaxText, setSpiceMaxText] = useState("");
  const [extraAllergens, setExtraAllergens] = useState<AllergenCode[]>([]);
  const [advancedOpen, setAdvancedOpen] = useState(false);

  // Reset restaurant-scoped filters whenever the restaurant changes.
  useEffect(() => {
    setDishSearch("");
    setVegOnly(false);
    setJainFriendly(false);
    setMaxPriceText("");
    setSpiceMinText("");
    setSpiceMaxText("");
    setExtraAllergens([]);
    setCartNotice(null);
    setSwitchConflict(null);
    setSwitchDriftWarning(null);
  }, [id]);

  const userKey = useMemo(() => {
    if (!isAuth) return null;
    const p = user.profile;
    return `${user.id}|${p.diet}|${p.city}|${p.allergens.join(",")}|${p.budget ?? ""}|${p.lat ?? ""}|${p.lng ?? ""}`;
  }, [isAuth, user]);

  // Strict client-side validation matching backend rules (no invalid query calls).
  let maxPriceError: string | undefined;
  let parsedMaxPrice: number | undefined;
  const trimmedMaxPrice = maxPriceText.trim();
  if (trimmedMaxPrice !== "") {
    if (!/^\d+$/.test(trimmedMaxPrice)) {
      maxPriceError = "Enter whole rupees only (no decimals).";
    } else {
      const n = Number(trimmedMaxPrice);
      if (!Number.isSafeInteger(n) || n < 1 || n > PG_INT32_MAX) {
        maxPriceError = "Enter a value between ₹1 and ₹2,147,483,647.";
      } else {
        parsedMaxPrice = n;
      }
    }
  }

  const parsedSpiceMin = spiceMinText !== "" ? Number(spiceMinText) : undefined;
  const parsedSpiceMax = spiceMaxText !== "" ? Number(spiceMaxText) : undefined;
  const spiceError =
    parsedSpiceMin !== undefined &&
    parsedSpiceMax !== undefined &&
    parsedSpiceMin > parsedSpiceMax
      ? "Minimum spice cannot exceed maximum spice."
      : undefined;

  const canApplyVegOnly = isAuth && (user.profile.diet === "egg" || user.profile.diet === "nonveg");
  const canApplyJain = isAuth && user.profile.diet !== "jain";

  const data = useRestaurantMenu(
    id,
    {
      veg_only: canApplyVegOnly && vegOnly ? true : undefined,
      jain_friendly: canApplyJain && jainFriendly ? true : undefined,
      max_price: maxPriceError ? undefined : parsedMaxPrice,
      spice_min: spiceError ? undefined : parsedSpiceMin,
      spice_max: spiceError ? undefined : parsedSpiceMax,
      exclude_allergens: extraAllergens.length > 0 ? extraAllergens : undefined,
    },
    { enabled: isAuth, userKey },
  );

  const menuTitleName = data.detail?.name ?? data.menuRestaurant?.name;
  useDocumentTitle(menuTitleName ? `${menuTitleName} | Twiggy Genie` : "Kitchen menu | Twiggy Genie");

  const visibleDishes = useMemo(() => {
    const q = dishSearch.trim().toLowerCase();
    if (!q) return data.dishes;
    return data.dishes.filter((dish) => dish.name.toLowerCase().includes(q));
  }, [data.dishes, dishSearch]);

  const [announcement, setAnnouncement] = useState("");
  const lastAnnRef = useRef("");
  useEffect(() => {
    let msg = "";
    if (data.loadingMenu) {
      msg = "Loading menu dishes...";
    } else if (data.menuError) {
      msg = "Unable to load menu.";
    } else {
      msg =
        visibleDishes.length === 1
          ? "Showing 1 dish."
          : `Showing ${visibleDishes.length} dishes.`;
    }
    if (msg === lastAnnRef.current) msg = `${msg}\u00A0`;
    lastAnnRef.current = msg;
    setAnnouncement(msg);
  }, [data.loadingMenu, data.menuError, visibleDishes.length]);

  const toggleExtraAllergen = (code: AllergenCode) => {
    setExtraAllergens((prev) =>
      prev.includes(code) ? prev.filter((item) => item !== code) : [...prev, code],
    );
  };

  const handleAddDish = async (dish: DishOut) => {
    const restId = data.detail?.id ?? data.menuRestaurant?.id ?? id ?? "";
    const restName = data.detail?.name ?? data.menuRestaurant?.name ?? "this kitchen";
    setCartNotice(null);
    const res = await addDish({
      dishId: dish.id,
      dishName: dish.name,
      quantity: 1,
      restaurantId: restId,
      restaurantName: restName,
    });
    if (res.ok) {
      notify(`${dish.name} added to basket.`, "safe");
    } else if (res.kind === "mismatch") {
      setSwitchDriftWarning(null);
      setSwitchConflict(res.conflict);
    } else if (res.kind === "uncertain" || res.kind === "error") {
      setCartNotice(res.message);
    }
  };

  const handleUpdateDishQty = async (dish: DishOut, nextQty: number) => {
    setCartNotice(null);
    const res =
      nextQty <= 0
        ? await removeItem(dish.id)
        : await updateQuantity(dish.id, nextQty);
    if (!res.ok && (res.kind === "uncertain" || res.kind === "error")) {
      setCartNotice(res.message);
    }
  };

  const handleConfirmSwitch = async () => {
    if (!switchConflict || switchChecking) return;
    const epoch = getSessionEpoch();
    const uid = getActiveUserId();
    const pending = switchConflict;
    setSwitchChecking(true);

    // Fetch authoritative cart immediately before confirm_switch to catch version drift.
    let latestVersion: number;
    try {
      const latestCart = await getCartApi();
      if (epoch !== getSessionEpoch() || uid !== getActiveUserId()) return;
      applyAuthoritativeCart(latestCart);
      latestVersion = latestCart.version;
    } catch {
      if (epoch !== getSessionEpoch() || uid !== getActiveUserId()) return;
      setSwitchDriftWarning(
        "Couldn't re-verify your current basket before switching. Please try again.",
      );
      return;
    } finally {
      if (epoch === getSessionEpoch()) {
        setSwitchChecking(false);
      }
    }

    if (latestVersion !== pending.capturedCartVersion) {
      setSwitchDriftWarning(
        "Your basket changed while this dialog was open. Please review your updated basket before switching kitchens.",
      );
      return;
    }

    const res = await addDish({
      dishId: pending.dishId,
      dishName: pending.dishName,
      quantity: pending.quantity,
      restaurantId: pending.requestedRestaurantId,
      restaurantName: pending.requestedRestaurantName,
      confirmSwitch: true,
    });
    if (epoch !== getSessionEpoch() || uid !== getActiveUserId()) return;
    if (res.ok) {
      setSwitchConflict(null);
      setSwitchDriftWarning(null);
      notify(`Switched basket to ${pending.requestedRestaurantName}.`, "safe");
    } else if (res.kind !== "stale") {
      setSwitchConflict(null);
      setSwitchDriftWarning(null);
      setCartNotice(res.kind === "mismatch" ? "Could not switch kitchens. Please try again." : res.message);
    }
  };

  const clearMenuFilters = () => {
    setDishSearch("");
    setVegOnly(false);
    setJainFriendly(false);
    setMaxPriceText("");
    setSpiceMinText("");
    setSpiceMaxText("");
    setExtraAllergens([]);
  };

  if (!isAuth) return null;

  const profileAllergenSet = new Set(user.profile.allergens);
  const optionalAllergens = SUPPORTED_ALLERGENS.filter(
    (item) => !profileAllergenSet.has(item.value),
  );
  const effectiveOpen = data.detail?.is_open ?? data.menuRestaurant?.is_open ?? true;
  const cuisineAsset = getCuisineAsset(data.detail?.cuisine);
  const isCrossCity =
    data.detail !== null &&
    data.detail.city.toLowerCase() !== user.profile.city.toLowerCase();
  const hasActiveFilter =
    Boolean(dishSearch.trim()) ||
    vegOnly ||
    jainFriendly ||
    Boolean(trimmedMaxPrice) ||
    spiceMinText !== "" ||
    spiceMaxText !== "" ||
    extraAllergens.length > 0;
  const advancedFilterCount =
    (vegOnly ? 1 : 0) +
    (jainFriendly ? 1 : 0) +
    (trimmedMaxPrice ? 1 : 0) +
    (spiceMinText !== "" ? 1 : 0) +
    (spiceMaxText !== "" ? 1 : 0) +
    extraAllergens.length;
  const hasAdvancedError = Boolean(maxPriceError || spiceError);

  if (data.detailNotFound) {
    return (
      <Container className="tg-page">
        <Link to="/restaurants" className="tg-back-link">
          <ArrowLeftIcon />
          <span>Back to kitchens</span>
        </Link>
        <ErrorState
          title="Kitchen not found"
          message="We couldn't find that kitchen. It may have been removed or the link may be incorrect."
          action={
            <Link to="/restaurants" className="tg-btn tg-btn-primary tg-btn-sm">
              Browse all kitchens
            </Link>
          }
        />
      </Container>
    );
  }

  return (
    <Container className="tg-page">
      <Link to="/restaurants" className="tg-back-link">
        <ArrowLeftIcon />
        <span>Back to kitchens</span>
      </Link>

      {data.loadingDetail && !data.detail && (
        <section
          className="tg-menu-hero tg-skeleton-grid"
          aria-busy="true"
          aria-hidden="true"
          {...({ inert: "" } as Record<string, string>)}
        >
          <div style={{ display: "flex", flexDirection: "column", gap: "12px" }}>
            <div className="tg-skel-block tg-skel-title" />
            <div className="tg-skel-block tg-skel-line" />
            <div className="tg-skel-block tg-skel-line-short" />
          </div>
          <div className="tg-skel-block" style={{ aspectRatio: "16 / 10" }} />
        </section>
      )}

      {!data.loadingDetail && data.detailError && (
        <div className="tg-callout tg-callout-err" role="alert">
          <span style={{ flex: 1 }}>{data.detailError}</span>
          <Button size="sm" onClick={data.retryAll}>
            Try again
          </Button>
        </div>
      )}

      {(data.detail || data.menuRestaurant) && (
        <section className="tg-menu-hero">
          <div>
            <div className="tg-menu-title-row">
              <h1>{data.detail?.name ?? data.menuRestaurant?.name}</h1>
              <Badge tone={effectiveOpen ? "safe" : "err"}>
                {effectiveOpen ? "Open now" : "Closed"}
              </Badge>
            </div>

            {data.detail && (
              <>
                <div className="tg-menu-meta-list">
                  <span>{data.detail.cuisine}</span>
                  <span>{formatPriceBand(data.detail.price_band)}</span>
                  <span className="tg-rating-pill num">
                    <StarIcon />
                    <span>{data.detail.rating.toFixed(1)}</span>
                  </span>
                  <span>{data.detail.city}</span>
                  <span className="tg-meta-item num">
                    <ClockIcon />
                    <span>Hours {data.detail.open_hours} IST</span>
                  </span>
                  <span className="tg-meta-item num">
                    {data.detail.eta_is_estimated
                      ? `~${data.detail.eta_minutes} min travel (est.)`
                      : `${data.detail.eta_minutes} min travel`}
                  </span>
                </div>
                <p className="tg-menu-desc">{data.detail.description}</p>
              </>
            )}
          </div>

          {cuisineAsset && (
            <figure className="tg-menu-figure">
              <div className="tg-menu-img-wrap">
                <FoodImage
                  src={cuisineAsset.src}
                  alt={`Illustrative ${data.detail?.cuisine ?? ""} cuisine category image`}
                  width={cuisineAsset.width}
                  height={cuisineAsset.height}
                  eager
                />
              </div>
              <figcaption>Illustrative {data.detail?.cuisine} category photography</figcaption>
            </figure>
          )}
        </section>
      )}

      {isCrossCity && data.detail && (
        <div className="tg-callout tg-callout-warn" role="status">
          <span>
            This kitchen is in <strong>{data.detail.city}</strong>, while your saved delivery city is{" "}
            <strong>{user.profile.city}</strong>. Browsing this menu does not mean delivery is available to your saved city.
          </span>
        </div>
      )}

      {!effectiveOpen && (
        <div className="tg-callout tg-callout-warn" role="status">
          <span>
            This kitchen is currently closed in India time (IST) hours. Its menu is shown for browsing only.
          </span>
        </div>
      )}

      {cartNotice && (
        <div className="tg-callout tg-callout-err" role="alert">
          <span style={{ flex: 1 }}>{cartNotice}</span>
          <Button variant="quiet" size="sm" onClick={() => setCartNotice(null)}>
            Dismiss
          </Button>
        </div>
      )}

      <section className="tg-safety-banner" aria-label="Dietary and allergen filtering notice">
        <p>
          <strong>Filtered for your saved profile:</strong> {DIET_LABEL[user.profile.diet]}
          {user.profile.allergens.length > 0
            ? ` · Excluding ${user.profile.allergens.map((a) => ALLERGEN_LABEL[a] ?? a.replace("_", " ")).join(", ")}`
            : " · No saved allergen exclusions"}
          {user.profile.budget !== null ? ` · Preferred budget ${formatRupees(user.profile.budget)} (flexible budget preference)` : ""}.
        </p>
        <p>
          You can add more filters without changing your saved dietary and allergen restrictions. Filtering relies on listed dish information and cannot guarantee zero cross-contamination — confirm severe allergies directly with the kitchen.
        </p>
      </section>

      <section className="tg-menu-filters" aria-label="Menu filters">
        <div className="tg-menu-search-bar">
          <InputField
            id="menu-search"
            label="Search loaded dishes"
            type="search"
            placeholder="Search dish name..."
            value={dishSearch}
            onChange={(e) => setDishSearch(e.target.value)}
          />
          <button
            type="button"
            className="tg-btn tg-btn-sm tg-filters-toggle tg-menu-filters-toggle"
            aria-expanded={advancedOpen || hasAdvancedError}
            aria-controls="menu-advanced-filters"
            onClick={() => setAdvancedOpen((prev) => !prev)}
          >
            <SlidersIcon />
            <span>
              Filters{advancedFilterCount > 0 ? ` (${advancedFilterCount})` : ""}
            </span>
          </button>
        </div>

        <div
          id="menu-advanced-filters"
          className={`tg-menu-advanced ${advancedOpen || hasAdvancedError ? "is-open" : ""}`.trim()}
        >
          <div className="tg-menu-filter-grid">
            <InputField
              id="menu-max-price"
              label="Max dish price (₹)"
              type="text"
              inputMode="numeric"
              placeholder="Any price"
              value={maxPriceText}
              error={maxPriceError}
              onChange={(e) => setMaxPriceText(e.target.value)}
            />
            <SelectField
              id="menu-spice-min"
              label="Min spice"
              value={spiceMinText}
              onChange={(e) => setSpiceMinText(e.target.value)}
            >
              <option value="">Any</option>
              {SPICE_VALUES.map((val) => (
                <option key={val} value={val}>
                  {val}/5
                </option>
              ))}
            </SelectField>
            <SelectField
              id="menu-spice-max"
              label="Max spice"
              value={spiceMaxText}
              error={spiceError}
              onChange={(e) => setSpiceMaxText(e.target.value)}
            >
              <option value="">Any</option>
              {SPICE_VALUES.map((val) => (
                <option key={val} value={val}>
                  {val}/5
                </option>
              ))}
            </SelectField>
          </div>

          <div className="tg-menu-filter-toggles">
            {canApplyVegOnly && (
              <button
                type="button"
                className="tg-f-chip"
                aria-pressed={vegOnly}
                onClick={() => setVegOnly((prev) => !prev)}
              >
                Vegetarian only
              </button>
            )}
            {canApplyJain && (
              <button
                type="button"
                className="tg-f-chip"
                aria-pressed={jainFriendly}
                onClick={() => setJainFriendly((prev) => !prev)}
              >
                Jain-friendly only
              </button>
            )}
            {user.profile.budget !== null && (
              <Button
                size="sm"
                variant="quiet"
                onClick={() => setMaxPriceText(String(user.profile.budget))}
              >
                Apply budget ({formatRupees(user.profile.budget)})
              </Button>
            )}
          </div>

          {optionalAllergens.length > 0 && (
            <fieldset className="tg-allergen-exclude-group">
              <legend>Exclude additional allergens (in addition to your profile)</legend>
              <div className="tg-check-grid">
                {optionalAllergens.map((item) => (
                  <CheckboxPill
                    key={item.value}
                    id={`menu-exclude-${item.value}`}
                    label={item.label}
                    checked={extraAllergens.includes(item.value)}
                    onChange={() => toggleExtraAllergen(item.value)}
                  />
                ))}
              </div>
            </fieldset>
          )}
        </div>

        {hasActiveFilter && (
          <div className="tg-active-filters-bar">
            <span className="tg-hint" aria-live="polite">
              {advancedFilterCount + (dishSearch.trim() ? 1 : 0)} active{" "}
              {advancedFilterCount + (dishSearch.trim() ? 1 : 0) === 1 ? "filter" : "filters"}
            </span>
            <Button size="sm" variant="quiet" onClick={clearMenuFilters}>
              Clear menu filters
            </Button>
          </div>
        )}
      </section>

      <p className="visually-hidden" role="status" aria-live="polite">
        {announcement}
      </p>

      <div className="tg-results-meta">
        <span className="num">
          {data.loadingMenu
            ? "Loading menu..."
            : data.menuError
              ? "Menu unavailable"
              : dishSearch.trim()
                ? `Showing ${visibleDishes.length} of ${data.dishes.length} loaded dishes`
                : `${visibleDishes.length} compatible ${visibleDishes.length === 1 ? "dish" : "dishes"}`}
        </span>
        <span>Individual dish photos are not shown; category image is illustrative.</span>
      </div>

      {data.loadingMenu && (
        <div
          className="tg-dish-grid tg-skeleton-grid"
          aria-busy="true"
          aria-hidden="true"
          {...({ inert: "" } as Record<string, string>)}
        >
          {Array.from({ length: 6 }, (_, idx) => (
            <div key={idx} className="tg-dish-row">
              <div style={{ flex: 1, display: "flex", flexDirection: "column", gap: "8px" }}>
                <div className="tg-skel-block tg-skel-line-short" />
                <div className="tg-skel-block tg-skel-title" />
                <div className="tg-skel-block tg-skel-line" />
              </div>
              <div className="tg-skel-block" style={{ width: 64, height: 22 }} />
            </div>
          ))}
        </div>
      )}

      {!data.loadingMenu && data.menuError && (
        <ErrorState
          title="Couldn't load menu"
          message={data.menuError}
          action={
            <Button variant="primary" size="sm" onClick={data.retryMenu}>
              Try again
            </Button>
          }
        />
      )}

      {!data.loadingMenu && !data.menuError && visibleDishes.length === 0 && (
        <EmptyState
          title="No matching dishes"
          message={
            hasActiveFilter
              ? "No dishes matched your current filters and saved profile rules. Try loosening your optional menu filters."
              : "No dishes on this menu match your saved dietary and allergen preferences."
          }
          action={
            hasActiveFilter ? (
              <Button variant="primary" size="sm" onClick={clearMenuFilters}>
                Clear menu filters
              </Button>
            ) : (
              <Link to="/restaurants" className="tg-btn tg-btn-sm">
                Explore other kitchens
              </Link>
            )
          }
        />
      )}

      {!data.loadingMenu && !data.menuError && visibleDishes.length > 0 && (
        <div className="tg-dish-grid">
          {visibleDishes.map((dish) => (
            <DishCard
              key={dish.id}
              dish={dish}
              preferredBudget={user.profile.budget}
              restaurantOpen={effectiveOpen}
              quantity={getDishQuantity(dish.id)}
              busy={mutating && pendingDishId === dish.id}
              controlsDisabled={mutating || genieTurnActive}
              onAdd={(d) => void handleAddDish(d)}
              onUpdateQuantity={(d, q) => void handleUpdateDishQty(d, q)}
            />
          ))}
        </div>
      )}

      <SwitchRestaurantDialog
        conflict={switchConflict}
        busy={mutating || switchChecking || genieTurnActive}
        driftWarning={switchDriftWarning}
        onKeepCurrent={() => {
          setSwitchConflict(null);
          setSwitchDriftWarning(null);
        }}
        onConfirmSwitch={() => void handleConfirmSwitch()}
      />
    </Container>
  );
}
