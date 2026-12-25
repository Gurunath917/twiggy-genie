import type { ReactNode } from "react";
import { Link } from "react-router-dom";
import { ToastHost } from "../ui/Feedback";
import { FoodImage } from "../ui/FoodImage";
import { ClocheIcon } from "../ui/Icons";

export interface AuthLayoutProps {
  children: ReactNode;
  imageSrc: string;
  imageAlt: string;
  imageWidth: number;
  imageHeight: number;
  asideHeading: string;
  asideCopy: string;
}

/**
 * Concept D v2 refined 40:60 editorial authentication shell.
 * - Visual side uses bright warm linen framing with un-darkened food photography.
 * - Form column carries primary visual focus (480–492px wide) without clipping on short screens.
 * - Mobile collapses visual column straight to compact brand header + form.
 */
export function AuthLayout({
  children,
  imageSrc,
  imageAlt,
  imageWidth,
  imageHeight,
  asideHeading,
  asideCopy,
}: AuthLayoutProps) {
  return (
    <>
      <a href="#main-content" className="skip-link">
        Skip to main content
      </a>

      <div className="tg-auth-page">
        <aside className="tg-auth-visual-pane" aria-label="About Twiggy Genie">
          <div className="tg-auth-visual-top">
            <Link to="/" className="tg-brand">
              <span className="tg-brand-mark" aria-hidden="true">
                <ClocheIcon />
              </span>
              <span className="tg-brand-name">Twiggy Genie</span>
            </Link>
          </div>

          <div className="tg-auth-visual-body">
            <figure className="tg-auth-figure">
              <div className="tg-auth-photo-frame">
                <FoodImage
                  src={imageSrc}
                  alt={imageAlt}
                  width={imageWidth}
                  height={imageHeight}
                  eager
                  priority="high"
                />
              </div>
              <figcaption className="tg-auth-photo-cap">
                Illustrative category photography
              </figcaption>
            </figure>

            <h2 className="tg-auth-aside-title">{asideHeading}</h2>
            <p className="tg-auth-aside-copy">{asideCopy}</p>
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
