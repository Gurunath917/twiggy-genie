import type { ReactNode } from "react";
import { Link } from "react-router-dom";
import { ToastHost } from "../ui/Feedback";
import { FoodImage } from "../ui/FoodImage";
import { CheckIcon, ClocheIcon } from "../ui/Icons";

export interface AuthLayoutProps {
  children: ReactNode;
  imageSrc: string;
  imageAlt: string;
  imageWidth: number;
  imageHeight: number;
  asideHeading: string;
  asideCopy: string;
  asidePoints: readonly string[];
}

/**
 * Concept D v2 split-screen editorial authentication shell.
 * Omits distracting app header/bottom navigation during sign-in & onboarding.
 * Desktop renders full-bleed food photography with warm scrim; mobile goes straight to the form.
 */
export function AuthLayout({
  children,
  imageSrc,
  imageAlt,
  imageWidth,
  imageHeight,
  asideHeading,
  asideCopy,
  asidePoints,
}: AuthLayoutProps) {
  return (
    <>
      <a href="#main-content" className="skip-link">
        Skip to main content
      </a>

      <div className="tg-auth-page">
        <aside className="tg-auth-hero-panel" aria-label="About Twiggy Genie">
          <div className="tg-auth-hero-bg" aria-hidden="true">
            <FoodImage
              src={imageSrc}
              alt={imageAlt}
              width={imageWidth}
              height={imageHeight}
              eager
              priority="high"
            />
          </div>
          <div className="tg-auth-hero-scrim" aria-hidden="true" />

          <div className="tg-auth-hero-top">
            <Link to="/" className="tg-auth-brand-light">
              <span className="tg-brand-mark" aria-hidden="true">
                <ClocheIcon />
              </span>
              <span className="tg-brand-name">Twiggy Genie</span>
            </Link>
          </div>

          <div className="tg-auth-hero-bottom">
            <h2>{asideHeading}</h2>
            <p>{asideCopy}</p>
            <ul className="tg-auth-hero-points">
              {asidePoints.map((point) => (
                <li key={point}>
                  <CheckIcon aria-hidden="true" />
                  <span>{point}</span>
                </li>
              ))}
            </ul>
            <p className="tg-auth-hero-cap">Illustrative category photography</p>
          </div>
        </aside>

        <main id="main-content" className="tg-auth-form-pane" tabIndex={-1}>
          <div className="tg-auth-form-inner">
            <div className="tg-auth-mob-brand">
              <Link to="/" className="tg-brand">
                <span className="tg-brand-mark" aria-hidden="true">
                  <ClocheIcon />
                </span>
                <span className="tg-brand-name">Twiggy Genie</span>
              </Link>
            </div>
            {children}
          </div>
        </main>
      </div>

      <ToastHost />
    </>
  );
}
