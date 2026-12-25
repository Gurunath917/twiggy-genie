import { Link } from "react-router-dom";
import { useAuth } from "../state/AuthContext";
import { CUISINE_ASSETS, HERO_FOOD_ASSET } from "../utils/assets";
import { DIET_LABEL } from "../utils/constants";
import { formatRupees } from "../utils/format";
import { FoodImage } from "../components/ui/FoodImage";
import { CheckIcon } from "../components/ui/Icons";
import { Container } from "../components/ui/Layout";

export function HomePage() {
  const { status, user } = useAuth();
  const isAuth = status === "authenticated" && user !== null;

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
              Discover meals matched to your dietary preferences, allergen safety limits, and preferred budget — by browsing kitchens or asking Genie.
            </p>
            <div className="tg-hero-actions">
              <Link to="/genie" className="tg-btn tg-btn-primary">
                Ask Genie
              </Link>
              <Link to="/restaurants" className="tg-btn">
                Browse kitchens
              </Link>
              {isAuth && user.profile.budget !== null && (
                <Link to="/preferences" className="tg-btn tg-btn-quiet">
                  Preferred budget {formatRupees(user.profile.budget)}
                </Link>
              )}
            </div>
            {!isAuth && (
              <div className="tg-hero-pills">
                <Link to="/register" className="tg-link" style={{ fontSize: "0.9rem" }}>
                  Create an account
                </Link>
                <span style={{ color: "var(--color-muted)" }} aria-hidden="true">
                  ·
                </span>
                <Link to="/login" className="tg-link" style={{ fontSize: "0.9rem" }}>
                  Sign in to personalize
                </Link>
              </div>
            )}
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
            <figcaption className="tg-hero-cap">
              <span>Illustrative category photography</span>
              <span>Whole-rupee dish subtotals</span>
            </figcaption>
          </figure>
        </div>
      </section>

      <Container className="tg-page" >
        <div className="tg-section-head" style={{ marginTop: 0 }}>
          <div>
            <h2>Explore by cuisine</h2>
            <p>Browse illustrative categories spanning all eight cuisines in our catalog.</p>
          </div>
          <Link to="/restaurants" className="tg-btn tg-btn-quiet tg-btn-sm">
            All cuisines
          </Link>
        </div>

        <div className="tg-cuisine-grid" aria-label="Cuisine categories">
          {CUISINE_ASSETS.map((cuisine) => (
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
          ))}
        </div>

        <section className="tg-next-card" aria-labelledby="matched-heading">
          <div>
            <h2 id="matched-heading">Matched to your preferences</h2>
            <p>
              {isAuth
                ? "Your dining profile is connected and saved. Live kitchen discovery, menus, basket management, and Genie ordering arrive in the next releases."
                : "Sign in or create an account to save your city, diet, allergen exclusions, and preferred budget across every visit."}
            </p>
          </div>
          <Link
            to={isAuth ? "/preferences" : "/register"}
            className="tg-btn tg-btn-primary"
          >
            {isAuth ? "Manage preferences" : "Set preferences"}
          </Link>
        </section>
      </Container>
    </>
  );
}
