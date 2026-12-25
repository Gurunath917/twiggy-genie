import { useEffect, useRef, useState, type FormEvent, type ReactNode } from "react";
import { Link, useLocation, useNavigate } from "react-router-dom";
import type { AllergenCode, DatasetCity, DietType } from "../api/types";
import { isAbortError, toFriendlyError } from "../api/errors";
import { AccountCreatedSignInFailedError, useAuth } from "../state/AuthContext";
import { useDocumentTitle } from "../hooks/useDocumentTitle";
import { useToast } from "../state/ToastContext";
import { getCuisineAsset } from "../utils/assets";
import {
  ALLERGEN_LABEL,
  DIET_LABEL,
  PG_INT32_MAX,
  SUPPORTED_ALLERGENS,
  SUPPORTED_CITIES,
  USERNAME_PATTERN,
} from "../utils/constants";
import { formatRupees } from "../utils/format";
import { getSafeRedirectPath } from "../utils/safePath";
import { AuthLayout } from "../components/auth/AuthLayout";
import { Button } from "../components/ui/Button";
import { InputField } from "../components/ui/Fields";
import {
  ArrowRightIcon,
  CheckIcon,
  ChevronDownIcon,
  EggIcon,
  LeafIcon,
  LockIcon,
  PinIcon,
  SproutIcon,
  UserIcon,
  UtensilsIcon,
} from "../components/ui/Icons";

interface LocationState {
  from?: string;
}

type OnboardingStep = 1 | 2 | 3;

const STEPS: readonly { num: OnboardingStep; label: string; title: string }[] = [
  { num: 1, label: "Account", title: "Welcome to your table." },
  { num: 2, label: "Preferences", title: "What fits your plate?" },
  { num: 3, label: "Personalize", title: "Make it yours." },
];

const DIET_CHOICES: readonly {
  value: DietType;
  label: string;
  description: string;
  badgeClass: string;
  icon: ReactNode;
}[] = [
  {
    value: "veg",
    label: "Vegetarian",
    description: "Vegetarian dishes only — no egg, meat, or seafood.",
    badgeClass: "is-veg",
    icon: <LeafIcon />,
  },
  {
    value: "egg",
    label: "Egg",
    description: "Vegetarian and egg dishes — no meat or seafood.",
    badgeClass: "is-egg",
    icon: <EggIcon />,
  },
  {
    value: "nonveg",
    label: "Non-vegetarian",
    description: "All dish categories, including meat and seafood.",
    badgeClass: "is-nonveg",
    icon: <UtensilsIcon />,
  },
  {
    value: "jain",
    label: "Jain",
    description: "Strictly vegetarian & Jain-friendly dishes only.",
    badgeClass: "is-jain",
    icon: <SproutIcon />,
  },
];

const REGISTER_ASIDE_COPY =
  "Save your dining preferences once and explore kitchens across six Indian cities filtered for how you eat.";

export function RegisterPage() {
  useDocumentTitle("Create account | Twiggy Genie");
  const { register } = useAuth();
  const { notify } = useToast();
  const navigate = useNavigate();
  const location = useLocation();
  const state = (location.state ?? {}) as LocationState;
  const redirectTo = getSafeRedirectPath(state.from, "/preferences");

  const [step, setStep] = useState<OnboardingStep>(1);
  const [username, setUsername] = useState("");
  const [password, setPassword] = useState("");
  const [diet, setDiet] = useState<DietType>("veg");
  const [city, setCity] = useState<DatasetCity>("Bengaluru");
  const [allergens, setAllergens] = useState<AllergenCode[]>([]);
  const [budgetText, setBudgetText] = useState("");
  const [addressLine, setAddressLine] = useState("");
  const [addressOpen, setAddressOpen] = useState(false);

  const [submitting, setSubmitting] = useState(false);
  const submittingRef = useRef(false);
  const [errorMsg, setErrorMsg] = useState<string | null>(null);
  const [createdNotice, setCreatedNotice] = useState<string | null>(null);
  const [fieldErrors, setFieldErrors] = useState<Record<string, string>>({});
  const [announcement, setAnnouncement] = useState("");

  const headingRef = useRef<HTMLHeadingElement | null>(null);
  const hasMountedRef = useRef(false);
  const pendingFocusIdRef = useRef<string | null>(null);

  useEffect(() => {
    if (!hasMountedRef.current) {
      hasMountedRef.current = true;
      return;
    }
    const meta = STEPS[step - 1];
    setAnnouncement(`Step ${meta.num} of 3: ${meta.label} — ${meta.title}`);
    const focusId = pendingFocusIdRef.current;
    pendingFocusIdRef.current = null;
    if (focusId) {
      const target = document.getElementById(focusId);
      if (target) {
        target.focus();
        return;
      }
    }
    headingRef.current?.focus();
  }, [step]);

  const validateAccountStep = (): Record<string, string> => {
    const errors: Record<string, string> = {};
    const normalizedUser = username.trim().toLowerCase();
    if (!USERNAME_PATTERN.test(normalizedUser)) {
      errors.username = "Use 3–64 lowercase letters, digits, '_', '.', or '-' (no email addresses).";
    }
    if (password.length < 8 || password.length > 128 || !password.trim()) {
      errors.password = "Password must be 8–128 non-blank characters.";
    }
    return errors;
  };

  const validatePersonalizationStep = (): {
    errors: Record<string, string>;
    parsedBudget: number | null;
  } => {
    const errors: Record<string, string> = {};
    let parsedBudget: number | null = null;
    const trimmedBudget = budgetText.trim();
    if (trimmedBudget !== "") {
      if (!/^\d+$/.test(trimmedBudget)) {
        errors.budget = "Enter a whole-rupee amount with no decimals.";
      } else {
        const num = Number(trimmedBudget);
        if (!Number.isSafeInteger(num) || num < 1 || num > PG_INT32_MAX) {
          errors.budget = "Enter a budget between ₹1 and ₹2,147,483,647.";
        } else {
          parsedBudget = num;
        }
      }
    }
    if (addressLine.length > 255) {
      errors.address = "Address must be 255 characters or fewer.";
    }
    return { errors, parsedBudget };
  };

  const focusFieldById = (id: string) => {
    document.getElementById(id)?.focus();
  };

  const toggleAllergen = (code: AllergenCode) => {
    setAllergens((prev) =>
      prev.includes(code) ? prev.filter((item) => item !== code) : [...prev, code],
    );
  };

  const handleContinueFromAccount = () => {
    setErrorMsg(null);
    const errors = validateAccountStep();
    if (Object.keys(errors).length > 0) {
      setFieldErrors(errors);
      focusFieldById(errors.username ? "reg-username" : "reg-password");
      return;
    }
    setFieldErrors({});
    setStep(2);
  };

  const handleContinueFromPreferences = () => {
    setErrorMsg(null);
    setFieldErrors({});
    setStep(3);
  };

  const handleBack = () => {
    setErrorMsg(null);
    setFieldErrors({});
    setStep((prev) => (prev > 1 ? ((prev - 1) as OnboardingStep) : 1));
  };

  const handleSubmit = async (e: FormEvent) => {
    e.preventDefault();
    if (step === 1) {
      handleContinueFromAccount();
      return;
    }
    if (step === 2) {
      handleContinueFromPreferences();
      return;
    }
    if (submittingRef.current) return;

    setErrorMsg(null);
    const accountErrors = validateAccountStep();
    if (Object.keys(accountErrors).length > 0) {
      setFieldErrors(accountErrors);
      pendingFocusIdRef.current = accountErrors.username ? "reg-username" : "reg-password";
      setStep(1);
      return;
    }

    const { errors: personalErrors, parsedBudget } = validatePersonalizationStep();
    if (Object.keys(personalErrors).length > 0) {
      if (personalErrors.address) setAddressOpen(true);
      setFieldErrors(personalErrors);
      focusFieldById(personalErrors.budget ? "reg-budget" : "reg-address");
      return;
    }

    setFieldErrors({});
    setCreatedNotice(null);
    submittingRef.current = true;
    setSubmitting(true);
    try {
      await register({
        username: username.trim().toLowerCase(),
        password,
        diet,
        city,
        allergens: Array.from(new Set(allergens)),
        budget: parsedBudget,
        address_line: addressLine.trim() || null,
      });
      notify("Account created.", "safe");
      navigate(redirectTo, { replace: true });
    } catch (err) {
      if (isAbortError(err)) return;
      if (err instanceof AccountCreatedSignInFailedError) {
        setCreatedNotice(err.message);
      } else {
        setErrorMsg(toFriendlyError(err));
      }
    } finally {
      submittingRef.current = false;
      setSubmitting(false);
    }
  };

  const budgetDisplay = (() => {
    const t = budgetText.trim();
    if (!t) return "Flexible";
    const num = Number(t);
    return /^\d+$/.test(t) && Number.isSafeInteger(num) && num >= 1 ? formatRupees(num) : t;
  })();

  const allergensDisplay =
    allergens.length > 0
      ? allergens.map((a) => ALLERGEN_LABEL[a] ?? a.replace("_", " ")).join(", ")
      : "No allergens";

  const activeMeta = STEPS[step - 1];
  const asideAsset = getCuisineAsset("Biryani")!;

  return (
    <AuthLayout
      imageSrc={asideAsset.src}
      imageAlt={asideAsset.alt}
      imageWidth={asideAsset.width}
      imageHeight={asideAsset.height}
      asideHeading="Thoughtful meals, built around your plate."
      asideCopy={REGISTER_ASIDE_COPY}
    >
      <p className="visually-hidden" role="status" aria-live="polite">
        {announcement}
      </p>

      <div className="tg-progress-wrap" aria-label="Account setup progress">
        <div className="tg-progress-meta">
          <span>
            Step {activeMeta.num} of 3 · {activeMeta.label}
          </span>
        </div>
        <ol className="tg-progress-track">
          {STEPS.map((item) => (
            <li
              key={item.num}
              className={[
                "tg-progress-seg",
                item.num === step ? "is-active" : "",
                item.num < step ? "is-done" : "",
              ]
                .filter(Boolean)
                .join(" ")}
              aria-current={item.num === step ? "step" : undefined}
            />
          ))}
        </ol>
        <div className="tg-progress-labels" aria-hidden="true">
          {STEPS.map((item) => (
            <span
              key={item.num}
              className={
                item.num === step ? "is-active" : item.num < step ? "is-done" : ""
              }
            >
              {item.num < step && <CheckIcon width="12" height="12" />}
              {item.label}
            </span>
          ))}
        </div>
      </div>

      {step === 1 && (
        <>
          <h1 ref={headingRef} tabIndex={-1}>
            Welcome to your table.
          </h1>
          <p className="tg-auth-sub">A little about you. A lot more delicious.</p>
        </>
      )}
      {step === 2 && (
        <>
          <h1 ref={headingRef} tabIndex={-1}>
            What fits your plate?
          </h1>
          <p className="tg-auth-sub">Required — choose how we screen menus and your home city.</p>
        </>
      )}
      {step === 3 && (
        <>
          <h1 ref={headingRef} tabIndex={-1}>
            Make it yours.
          </h1>
          <p className="tg-auth-sub">Allergens, budget, and delivery notes — all optional.</p>
        </>
      )}

      {createdNotice && (
        <div
          className="tg-callout tg-callout-safe"
          role="status"
          style={{ flexDirection: "column", gap: "10px" }}
        >
          <span>{createdNotice}</span>
          <Link to="/login" state={state} className="tg-btn tg-btn-primary tg-btn-sm">
            Go to Sign in
          </Link>
        </div>
      )}
      {errorMsg && (
        <div className="tg-callout tg-callout-err" role="alert">
          {errorMsg}
        </div>
      )}

      <form onSubmit={handleSubmit} noValidate>
        {/* Keep Step 1 mounted (hidden when inactive) so browser autofill never drifts across steps */}
        <div hidden={step !== 1}>
          <InputField
            id="reg-username"
            label="Username"
            hint="3–64 lowercase letters, digits, '_', '.', or '-' — not an email address."
            autoComplete="username"
            leadingIcon={<UserIcon />}
            required
            value={username}
            error={fieldErrors.username}
            onChange={(e) => setUsername(e.target.value)}
          />
          <InputField
            id="reg-password"
            label="Password"
            hint="8–128 non-blank characters"
            type="password"
            autoComplete="new-password"
            leadingIcon={<LockIcon />}
            passwordToggle
            required
            value={password}
            error={fieldErrors.password}
            onChange={(e) => setPassword(e.target.value)}
          />
          <div className="tg-step-actions">
            <Button type="submit" variant="primary" fullWidth>
              <span>Continue</span>
              <ArrowRightIcon />
            </Button>
          </div>
        </div>

        <div hidden={step !== 2}>
          <fieldset className="tg-diet-fieldset">
            <legend className="tg-label">Dietary preference</legend>
            <div className="tg-diet-grid">
              {DIET_CHOICES.map((option) => (
                <label key={option.value} className="tg-diet-card">
                  <input
                    type="radio"
                    name="diet"
                    value={option.value}
                    checked={diet === option.value}
                    onChange={() => setDiet(option.value)}
                  />
                  <span className="tg-diet-card-top">
                    <span className={`tg-diet-icon-badge ${option.badgeClass}`} aria-hidden="true">
                      {option.icon}
                    </span>
                    <span className="tg-diet-card-check" aria-hidden="true">
                      <CheckIcon width="12" height="12" />
                    </span>
                  </span>
                  <span className="tg-diet-card-body">
                    <span className="tg-diet-card-title">{option.label}</span>
                    <span className="tg-diet-card-desc">{option.description}</span>
                  </span>
                </label>
              ))}
            </div>
          </fieldset>

          <div className="tg-field">
            <label htmlFor="reg-city" className="tg-label">
              City
            </label>
            <span id="reg-city-hint" className="tg-hint">
              Your default city for discovering kitchens and travel times.
            </span>
            <div className="tg-city-select-wrap">
              <span className="tg-input-leading" aria-hidden="true">
                <PinIcon />
              </span>
              <select
                id="reg-city"
                className="tg-select"
                aria-describedby="reg-city-hint"
                value={city}
                onChange={(e) => setCity(e.target.value as DatasetCity)}
              >
                {SUPPORTED_CITIES.map((c) => (
                  <option key={c} value={c}>
                    {c}
                  </option>
                ))}
              </select>
            </div>
          </div>

          <div className="tg-step-actions">
            <Button type="button" onClick={handleBack}>
              Back
            </Button>
            <Button type="submit" variant="primary">
              <span>Continue</span>
              <ArrowRightIcon />
            </Button>
          </div>
        </div>

        <div hidden={step !== 3}>
          <fieldset style={{ border: 0, padding: 0, margin: "0 0 18px" }}>
            <legend className="tg-label">Allergens to avoid (optional)</legend>
            <span className="tg-hint" style={{ display: "block", marginTop: "2px" }}>
              Select any allergens you need excluded from menus.
            </span>
            <div className="tg-allergen-chip-grid">
              {SUPPORTED_ALLERGENS.map((item) => (
                <label key={item.value} className="tg-allergen-chip">
                  <input
                    id={`reg-allergen-${item.value}`}
                    type="checkbox"
                    checked={allergens.includes(item.value)}
                    onChange={() => toggleAllergen(item.value)}
                  />
                  {allergens.includes(item.value) && (
                    <CheckIcon width="13" height="13" aria-hidden="true" />
                  )}
                  <span>{item.label}</span>
                </label>
              ))}
            </div>
          </fieldset>

          <div className="tg-auth-step3-section">
            <InputField
              id="reg-budget"
              label="Preferred budget (optional)"
              hint="Flexible preference — lets you know if exceeded, never blocks ordering."
              type="text"
              inputMode="numeric"
              prefix="₹"
              placeholder="e.g. 300"
              value={budgetText}
              error={fieldErrors.budget}
              onChange={(e) => setBudgetText(e.target.value)}
            />
          </div>

          <div className="tg-auth-step3-section" style={{ marginBottom: "8px" }}>
            <button
              type="button"
              className="tg-opt-toggle"
              aria-expanded={addressOpen}
              aria-controls="reg-address-panel"
              onClick={() => setAddressOpen((prev) => !prev)}
            >
              <span>
                {addressLine.trim()
                  ? "Edit delivery address (optional)"
                  : "Add a delivery address (optional)"}
              </span>
              <ChevronDownIcon
                width="15"
                height="15"
                className={addressOpen ? "tg-chevron is-open" : "tg-chevron"}
              />
            </button>
            <div id="reg-address-panel" hidden={!addressOpen} style={{ marginTop: "6px" }}>
              <InputField
                id="reg-address"
                label="Delivery address (optional)"
                hint="Saved securely for delivery; not shown again on your profile."
                type="text"
                maxLength={255}
                value={addressLine}
                error={fieldErrors.address}
                onChange={(e) => setAddressLine(e.target.value)}
              />
            </div>
          </div>

          <section className="tg-summary-strip" aria-label="Your account summary">
            <strong>{username.trim().toLowerCase() || "Account"}</strong>
            <span aria-hidden="true">·</span>
            <span>{city}</span>
            <span aria-hidden="true">·</span>
            <span>{DIET_LABEL[diet]}</span>
            <span aria-hidden="true">·</span>
            <span>{allergensDisplay}</span>
            <span aria-hidden="true">·</span>
            <span className="num">{budgetDisplay}</span>
          </section>

          <p className="tg-auth-safety-note">
            Dietary and allergen restrictions are strictly enforced. Your budget is a flexible preference. Listed dish allergen information cannot guarantee zero cross-contamination — confirm severe allergies directly with the kitchen.
          </p>

          <div className="tg-step-actions">
            <Button type="button" onClick={handleBack} disabled={submitting}>
              Back
            </Button>
            <Button type="submit" variant="primary" loading={submitting}>
              Create my account
            </Button>
          </div>
        </div>
      </form>

      <p className="tg-auth-footer">
        Already have an account?{" "}
        <Link to="/login" state={state} className="tg-link">
          Sign in
        </Link>
      </p>
    </AuthLayout>
  );
}
