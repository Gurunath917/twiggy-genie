import { Link, NavLink, Outlet, useNavigate } from "react-router-dom";
import { useAuth } from "../../state/AuthContext";
import { useCart } from "../../state/CartContext";
import { useToast } from "../../state/ToastContext";
import { formatPreferenceSummary } from "../../utils/format";
import { Button } from "../ui/Button";
import { ToastHost } from "../ui/Feedback";
import {
  BasketIcon,
  ChatIcon,
  ClocheIcon,
  HomeIcon,
  PinIcon,
  ReceiptIcon,
  UserIcon,
} from "../ui/Icons";

export function AppShell() {
  const { status, user, logout } = useAuth();
  const { itemCount } = useCart();
  const { notify } = useToast();
  const navigate = useNavigate();

  const isAuth = status === "authenticated" && user !== null;
  const cityLabel = isAuth ? user.profile.city : "Select city";
  const prefSummary = isAuth
    ? formatPreferenceSummary(user.profile)
    : "Dining preferences";
  const mobileBasketLabel =
    isAuth && itemCount > 0
      ? `Basket, ${itemCount} ${itemCount === 1 ? "item" : "items"}`
      : "Basket";

  const handleLogout = () => {
    logout();
    notify("Signed out.");
    navigate("/");
  };

  return (
    <>
      <a href="#main-content" className="skip-link">
        Skip to main content
      </a>

      <header className="tg-header">
        <div className="tg-header-inner">
          <div className="tg-brand-group">
            <Link to="/" className="tg-brand">
              <span className="tg-brand-mark" aria-hidden="true">
                <ClocheIcon />
              </span>
              <span className="tg-brand-name">Twiggy Genie</span>
            </Link>
            <Link
              to="/preferences"
              className={`tg-city-link ${!isAuth ? "is-signed-out" : ""}`.trim()}
              aria-label={`Dining city: ${cityLabel}. Edit preferences`}
            >
              <PinIcon />
              <span>{cityLabel}</span>
            </Link>
          </div>

          <nav className="tg-desk-nav" aria-label="Primary">
            <NavLink to="/" end className="tg-nav-link">
              Home
            </NavLink>
            <NavLink to="/genie" className="tg-nav-link">
              Ask Genie
            </NavLink>
            <NavLink to="/orders" className="tg-nav-link">
              Orders
            </NavLink>
          </nav>

          <div className="tg-top-actions">
            <Link
              to="/preferences"
              className={`tg-pref-pill ${!isAuth ? "tg-desk-only" : ""}`.trim()}
              aria-label={isAuth ? `Account and dining preferences: ${prefSummary}` : "Account and dining preferences"}
            >
              <UserIcon className="tg-pref-icon" />
              <span className="tg-pref-dot" aria-hidden="true" />
              <span className="tg-pref-text">{prefSummary}</span>
              <span className="tg-pref-mob-label" aria-hidden="true">Prefs</span>
            </Link>

            {!isAuth && (
              <Link
                to="/login"
                className="tg-btn tg-btn-primary tg-btn-pill tg-btn-sm tg-mob-only"
              >
                Sign in
              </Link>
            )}

            {isAuth ? (
              <Button variant="quiet" size="sm" className="tg-desk-only" onClick={handleLogout}>
                Sign out
              </Button>
            ) : (
              <Link to="/login" className="tg-btn tg-btn-quiet tg-btn-sm tg-desk-only">
                Sign in
              </Link>
            )}

            <Link to="/basket" className="tg-btn tg-btn-primary tg-btn-pill tg-btn-sm tg-desk-only">
              <BasketIcon />
              <span>Basket</span>
              {isAuth && itemCount > 0 && (
                <span className="tg-count-badge num" aria-label={`${itemCount} items in basket`}>
                  {itemCount}
                </span>
              )}
            </Link>
          </div>
        </div>
      </header>

      <main id="main-content" tabIndex={-1}>
        <Outlet />
      </main>

      <footer className="tg-footer">
        <span>
          <strong style={{ color: "var(--color-ink)" }}>Twiggy Genie</strong> · Food ordered thoughtfully
        </span>
        <div style={{ display: "flex", gap: "16px", flexWrap: "wrap" }}>
          <Link to="/restaurants" className="tg-link">
            Restaurants
          </Link>
          <Link to="/preferences" className="tg-link">
            Preferences
          </Link>
          {isAuth ? (
            <button
              type="button"
              onClick={handleLogout}
              style={{
                background: "transparent",
                border: 0,
                padding: 0,
                color: "var(--color-muted)",
                textDecoration: "underline",
                cursor: "pointer",
              }}
            >
              Sign out
            </button>
          ) : (
            <Link to="/login" className="tg-link">
              Sign in
            </Link>
          )}
        </div>
      </footer>

      <nav className="tg-mob-nav" aria-label="Mobile navigation">
        <NavLink to="/" end className="tg-mob-link">
          <HomeIcon />
          <span>Home</span>
        </NavLink>
        <NavLink to="/genie" className="tg-mob-link">
          <ChatIcon />
          <span>Ask Genie</span>
        </NavLink>
        <NavLink to="/basket" className="tg-mob-link" aria-label={mobileBasketLabel}>
          <span className="tg-mob-icon-wrap">
            <BasketIcon />
            {isAuth && itemCount > 0 && (
              <span className="tg-mob-count num" aria-hidden="true">
                {itemCount}
              </span>
            )}
          </span>
          <span>Basket</span>
        </NavLink>
        <NavLink to="/orders" className="tg-mob-link">
          <ReceiptIcon />
          <span>Orders</span>
        </NavLink>
      </nav>

      <ToastHost />
    </>
  );
}
