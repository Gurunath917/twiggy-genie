import { useEffect, useRef, useState, type KeyboardEvent } from "react";
import { Link, NavLink, Outlet, useLocation, useNavigate } from "react-router-dom";
import { useAuth } from "../../state/AuthContext";
import { useCart } from "../../state/CartContext";
import { useToast } from "../../state/ToastContext";
import { SUPPORTED_CITIES } from "../../utils/constants";
import { ToastHost } from "../ui/Feedback";
import {
  BasketIcon,
  ChatIcon,
  ClocheIcon,
  HomeIcon,
  LogOutIcon,
  PinIcon,
  ReceiptIcon,
  SlidersIcon,
  StoreIcon,
} from "../ui/Icons";

function getAvatarInitial(username: string): string {
  const cleaned = username.trim();
  return cleaned ? cleaned[0].toUpperCase() : "T";
}

export function AppShell() {
  const { status, user, logout } = useAuth();
  const { itemCount } = useCart();
  const { notify } = useToast();
  const navigate = useNavigate();
  const location = useLocation();

  const [menuOpen, setMenuOpen] = useState(false);
  const dropdownRef = useRef<HTMLDivElement>(null);
  const triggerRef = useRef<HTMLButtonElement>(null);
  const menuItemsRef = useRef<Array<HTMLAnchorElement | HTMLButtonElement | null>>([]);

  const isAuth = status === "authenticated" && user !== null;
  const isGenieRoute = location.pathname === "/genie";
  const cityLabel = isAuth ? user.profile.city : "Select city";
  const avatarInitial = isAuth ? getAvatarInitial(user.username) : "";
  const desktopBasketLabel =
    isAuth && itemCount > 0
      ? `Basket, ${itemCount} ${itemCount === 1 ? "item" : "items"}`
      : "Basket";
  const mobileBasketLabel = desktopBasketLabel;

  // Close profile dropdown on navigation.
  useEffect(() => {
    setMenuOpen(false);
  }, [location.pathname, location.search, location.hash]);

  // Close dropdown on outside click and Escape (restoring focus to trigger on Escape).
  useEffect(() => {
    if (!menuOpen) return;
    const handlePointerDown = (e: MouseEvent | TouchEvent) => {
      if (dropdownRef.current && !dropdownRef.current.contains(e.target as Node)) {
        setMenuOpen(false);
      }
    };
    const handleKeyDown = (e: globalThis.KeyboardEvent) => {
      if (e.key === "Escape") {
        e.preventDefault();
        setMenuOpen(false);
        triggerRef.current?.focus();
      }
    };
    document.addEventListener("mousedown", handlePointerDown);
    document.addEventListener("touchstart", handlePointerDown);
    document.addEventListener("keydown", handleKeyDown);
    return () => {
      document.removeEventListener("mousedown", handlePointerDown);
      document.removeEventListener("touchstart", handlePointerDown);
      document.removeEventListener("keydown", handleKeyDown);
    };
  }, [menuOpen]);

  const handleTriggerKeyDown = (e: KeyboardEvent<HTMLButtonElement>) => {
    if (e.key === "ArrowDown" || e.key === "ArrowUp") {
      e.preventDefault();
      setMenuOpen(true);
      window.setTimeout(() => {
        const items = menuItemsRef.current.filter(Boolean);
        const target = e.key === "ArrowUp" ? items[items.length - 1] : items[0];
        target?.focus();
      }, 0);
    }
  };

  const handleMenuKeyDown = (e: KeyboardEvent<HTMLDivElement>) => {
    const items = menuItemsRef.current.filter((el): el is HTMLAnchorElement | HTMLButtonElement => el !== null);
    if (items.length === 0) return;
    const currentIndex = items.indexOf(document.activeElement as HTMLAnchorElement | HTMLButtonElement);
    if (e.key === "ArrowDown") {
      e.preventDefault();
      items[(currentIndex + 1) % items.length]?.focus();
    } else if (e.key === "ArrowUp") {
      e.preventDefault();
      items[(currentIndex - 1 + items.length) % items.length]?.focus();
    } else if (e.key === "Home") {
      e.preventDefault();
      items[0]?.focus();
    } else if (e.key === "End") {
      e.preventDefault();
      items[items.length - 1]?.focus();
    } else if (e.key === "Tab") {
      setMenuOpen(false);
    }
  };

  const handleLogout = () => {
    setMenuOpen(false);
    logout();
    notify("Signed out.");
    navigate("/");
  };

  const currentYear = new Date().getFullYear();

  return (
    <div className="tg-shell">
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
              to={isAuth ? "/preferences#delivery-location" : "/preferences"}
              className={`tg-city-link ${!isAuth ? "is-signed-out" : ""}`.trim()}
              aria-label={
                isAuth
                  ? `Delivery location: ${cityLabel}. Edit delivery location`
                  : "Select delivery city"
              }
            >
              <PinIcon />
              <span>{cityLabel}</span>
            </Link>
          </div>

          <nav className="tg-desk-nav" aria-label="Primary">
            <NavLink to="/" end className="tg-nav-link">
              Home
            </NavLink>
            <NavLink to="/restaurants" className="tg-nav-link">
              Restaurants
            </NavLink>
            <NavLink to="/genie" className="tg-nav-link">
              Ask Genie
            </NavLink>
            {isAuth && (
              <NavLink to="/orders" className="tg-nav-link">
                My orders
              </NavLink>
            )}
          </nav>

          <div className="tg-top-actions">
            {isAuth ? (
              <>
                <Link
                  to="/basket"
                  className="tg-btn tg-btn-primary tg-btn-pill tg-btn-sm tg-desk-only"
                  aria-label={desktopBasketLabel}
                >
                  <BasketIcon />
                  <span>Basket</span>
                  {itemCount > 0 && (
                    <span className="tg-count-badge num" aria-hidden="true">
                      {itemCount}
                    </span>
                  )}
                </Link>

                <div className="tg-account-wrap" ref={dropdownRef}>
                  <button
                    ref={triggerRef}
                    type="button"
                    className="tg-avatar-btn"
                    aria-label={`Account menu for ${user.username}`}
                    aria-haspopup="menu"
                    aria-expanded={menuOpen}
                    aria-controls="tg-account-menu"
                    onClick={() => setMenuOpen((prev) => !prev)}
                    onKeyDown={handleTriggerKeyDown}
                  >
                    <span aria-hidden="true">{avatarInitial}</span>
                  </button>

                  {menuOpen && (
                    <div
                      id="tg-account-menu"
                      role="menu"
                      aria-label="Account"
                      className="tg-account-menu"
                      onKeyDown={handleMenuKeyDown}
                    >
                      <div className="tg-account-summary">
                        <strong className="tg-account-name">{user.username}</strong>
                        <span className="tg-account-city">
                          <PinIcon width="13" height="13" />
                          <span>{user.profile.city}</span>
                        </span>
                      </div>
                      <div className="tg-account-divider" role="separator" />
                      <Link
                        ref={(el) => {
                          menuItemsRef.current[0] = el;
                        }}
                        role="menuitem"
                        to="/preferences"
                        className="tg-account-item"
                        onClick={() => setMenuOpen(false)}
                      >
                        <SlidersIcon />
                        <span>Dining preferences</span>
                      </Link>
                      <Link
                        ref={(el) => {
                          menuItemsRef.current[1] = el;
                        }}
                        role="menuitem"
                        to="/preferences#delivery-location"
                        className="tg-account-item"
                        onClick={() => setMenuOpen(false)}
                      >
                        <PinIcon />
                        <span>Delivery location</span>
                      </Link>
                      <Link
                        ref={(el) => {
                          menuItemsRef.current[2] = el;
                        }}
                        role="menuitem"
                        to="/orders"
                        className="tg-account-item"
                        onClick={() => setMenuOpen(false)}
                      >
                        <ReceiptIcon width="16" height="16" />
                        <span>My orders</span>
                      </Link>
                      <div className="tg-account-divider" role="separator" />
                      <button
                        ref={(el) => {
                          menuItemsRef.current[3] = el;
                        }}
                        type="button"
                        role="menuitem"
                        className="tg-account-item is-danger"
                        onClick={handleLogout}
                      >
                        <LogOutIcon />
                        <span>Sign out</span>
                      </button>
                    </div>
                  )}
                </div>
              </>
            ) : (
              <>
                <Link to="/login" className="tg-btn tg-btn-primary tg-btn-pill tg-btn-sm">
                  Sign in
                </Link>
                <Link
                  to="/basket"
                  className="tg-btn tg-btn-sm tg-desk-only"
                  aria-label="Basket"
                >
                  <BasketIcon />
                  <span>Basket</span>
                </Link>
              </>
            )}
          </div>
        </div>
      </header>

      <main id="main-content" className="tg-main" tabIndex={-1}>
        <Outlet />
      </main>

      {!isGenieRoute && (
        <footer className="tg-footer-band">
          <div className="tg-footer">
            <div className="tg-footer-grid">
              <div className="tg-footer-brand-col">
                <Link to="/" className="tg-footer-brand">
                  <span className="tg-brand-mark is-footer" aria-hidden="true">
                    <ClocheIcon />
                  </span>
                  <span className="tg-footer-brand-name">Twiggy Genie</span>
                </Link>
                <p className="tg-footer-tagline">Food ordered thoughtfully.</p>
                <p className="tg-footer-desc">
                  Discover meals that match your taste, budget and dietary preferences.
                </p>
              </div>

              <div>
                <h2 className="tg-footer-heading">Explore</h2>
                <ul className="tg-footer-list">
                  <li>
                    <Link to="/">Home</Link>
                  </li>
                  <li>
                    <Link to="/restaurants">Restaurants</Link>
                  </li>
                  <li>
                    <Link to="/genie">Ask Genie</Link>
                  </li>
                </ul>
              </div>

              <div>
                <h2 className="tg-footer-heading">My Account</h2>
                <ul className="tg-footer-list">
                  {isAuth ? (
                    <>
                      <li>
                        <Link to="/orders">My orders</Link>
                      </li>
                      <li>
                        <Link to="/basket">My basket</Link>
                      </li>
                      <li>
                        <Link to="/preferences">Dining preferences</Link>
                      </li>
                      <li>
                        <Link to="/preferences#delivery-location">Delivery location</Link>
                      </li>
                    </>
                  ) : (
                    <>
                      <li>
                        <Link to="/basket">My basket</Link>
                      </li>
                      <li>
                        <Link to="/preferences">Dining preferences</Link>
                      </li>
                      <li>
                        <Link to="/orders">My orders</Link>
                      </li>
                    </>
                  )}
                </ul>
              </div>

              <div className="tg-footer-cities-col">
                <h2 className="tg-footer-heading">Available Cities</h2>
                <ul className="tg-footer-list tg-footer-cities">
                  {SUPPORTED_CITIES.map((city) => (
                    <li key={city}>
                      <Link to={`/restaurants?city=${encodeURIComponent(city)}`}>
                        {city}
                      </Link>
                    </li>
                  ))}
                </ul>
              </div>
            </div>

            <div className="tg-footer-bottom">
              <span>© {currentYear} Twiggy Genie. All rights reserved.</span>
              <span>Category photography is illustrative. Delivery times are estimated.</span>
            </div>
          </div>
        </footer>
      )}

      <nav className="tg-mob-nav" aria-label="Mobile navigation">
        <NavLink to="/" end className="tg-mob-link">
          <HomeIcon />
          <span>Home</span>
        </NavLink>
        <NavLink to="/restaurants" className="tg-mob-link">
          <StoreIcon />
          <span>Restaurants</span>
        </NavLink>
        <NavLink to="/genie" className="tg-mob-link tg-mob-genie">
          <span className="tg-mob-genie-icon" aria-hidden="true">
            <ChatIcon width="19" height="19" />
          </span>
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
    </div>
  );
}
