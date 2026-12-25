import { useState, type FormEvent } from "react";
import { Link, useLocation, useNavigate } from "react-router-dom";
import type { AllergenCode, DatasetCity, DietType } from "../api/types";
import { isAbortError, toFriendlyError } from "../api/errors";
import { AccountCreatedSignInFailedError, useAuth } from "../state/AuthContext";
import { useToast } from "../state/ToastContext";
import {
  PG_INT32_MAX,
  SUPPORTED_ALLERGENS,
  SUPPORTED_CITIES,
  SUPPORTED_DIETS,
  USERNAME_PATTERN,
} from "../utils/constants";
import { getSafeRedirectPath } from "../utils/safePath";
import { Button } from "../components/ui/Button";
import { CheckboxPill, InputField, SelectField } from "../components/ui/Fields";
import { Container } from "../components/ui/Layout";

interface LocationState {
  from?: string;
}

export function RegisterPage() {
  const { register } = useAuth();
  const { notify } = useToast();
  const navigate = useNavigate();
  const location = useLocation();
  const state = (location.state ?? {}) as LocationState;
  const redirectTo = getSafeRedirectPath(state.from, "/preferences");

  const [username, setUsername] = useState("");
  const [password, setPassword] = useState("");
  const [diet, setDiet] = useState<DietType>("veg");
  const [city, setCity] = useState<DatasetCity>("Bengaluru");
  const [allergens, setAllergens] = useState<AllergenCode[]>([]);
  const [budgetText, setBudgetText] = useState("");
  const [addressLine, setAddressLine] = useState("");

  const [submitting, setSubmitting] = useState(false);
  const [errorMsg, setErrorMsg] = useState<string | null>(null);
  const [createdNotice, setCreatedNotice] = useState<string | null>(null);
  const [fieldErrors, setFieldErrors] = useState<Record<string, string>>({});

  const toggleAllergen = (code: AllergenCode) => {
    setAllergens((prev) =>
      prev.includes(code) ? prev.filter((item) => item !== code) : [...prev, code],
    );
  };

  const handleSubmit = async (e: FormEvent) => {
    e.preventDefault();
    setErrorMsg(null);
    const nextErrors: Record<string, string> = {};
    const normalizedUser = username.trim().toLowerCase();

    if (!USERNAME_PATTERN.test(normalizedUser)) {
      nextErrors.username = "Use 3–64 lowercase letters, digits, '_', '.', or '-'.";
    }
    if (password.length < 8 || password.length > 128 || !password.trim()) {
      nextErrors.password = "Password must be 8–128 non-blank characters.";
    }

    let parsedBudget: number | null = null;
    const trimmedBudget = budgetText.trim();
    if (trimmedBudget !== "") {
      if (!/^\d+$/.test(trimmedBudget)) {
        nextErrors.budget = "Enter a whole-rupee amount with no decimals.";
      } else {
        const num = Number(trimmedBudget);
        if (!Number.isSafeInteger(num) || num < 1 || num > PG_INT32_MAX) {
          nextErrors.budget = "Enter a budget between ₹1 and ₹2,147,483,647.";
        } else {
          parsedBudget = num;
        }
      }
    }

    if (addressLine.length > 255) {
      nextErrors.address = "Address must be 255 characters or fewer.";
    }

    if (Object.keys(nextErrors).length > 0) {
      setFieldErrors(nextErrors);
      return;
    }

    setFieldErrors({});
    setCreatedNotice(null);
    setSubmitting(true);
    try {
      await register({
        username: normalizedUser,
        password,
        diet,
        city,
        allergens,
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
      setSubmitting(false);
    }
  };

  return (
    <Container className="tg-auth-wrap">
      <div className="tg-auth-card">
        <h1>Create your account</h1>
        <p className="tg-auth-sub">Save your dining preferences once so every suggestion fits your plate.</p>

        {createdNotice && (
          <div className="tg-callout tg-callout-safe" role="status" style={{ flexDirection: "column", gap: "10px" }}>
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
          <InputField
            id="reg-username"
            label="Username"
            hint="3–64 lowercase letters, digits, '_', '.', or '-'"
            autoComplete="username"
            required
            value={username}
            error={fieldErrors.username}
            onChange={(e) => setUsername(e.target.value)}
          />
          <InputField
            id="reg-password"
            label="Password"
            hint="8–128 characters"
            type="password"
            autoComplete="new-password"
            passwordToggle
            required
            value={password}
            error={fieldErrors.password}
            onChange={(e) => setPassword(e.target.value)}
          />

          <div className="tg-form-grid">
            <SelectField
              id="reg-diet"
              label="Dietary preference"
              value={diet}
              onChange={(e) => setDiet(e.target.value as DietType)}
            >
              {SUPPORTED_DIETS.map((d) => (
                <option key={d.value} value={d.value}>
                  {d.label}
                </option>
              ))}
            </SelectField>
            <SelectField
              id="reg-city"
              label="City"
              value={city}
              onChange={(e) => setCity(e.target.value as DatasetCity)}
            >
              {SUPPORTED_CITIES.map((c) => (
                <option key={c} value={c}>
                  {c}
                </option>
              ))}
            </SelectField>
          </div>

          <InputField
            id="reg-budget"
            label="Preferred budget (₹)"
            hint="Optional flexible preference — never blocks ordering."
            type="text"
            inputMode="numeric"
            placeholder="e.g. 300"
            value={budgetText}
            error={fieldErrors.budget}
            onChange={(e) => setBudgetText(e.target.value)}
          />

          <InputField
            id="reg-address"
            label="Delivery address (optional)"
            hint="Saved securely on the server; not shown back on profile reads."
            type="text"
            maxLength={255}
            value={addressLine}
            error={fieldErrors.address}
            onChange={(e) => setAddressLine(e.target.value)}
          />

          <fieldset style={{ border: 0, padding: 0, margin: "4px 0 20px" }}>
            <legend className="tg-label">Allergens to avoid (optional)</legend>
            <div className="tg-check-grid">
              {SUPPORTED_ALLERGENS.map((item) => (
                <CheckboxPill
                  key={item.value}
                  id={`reg-allergen-${item.value}`}
                  label={item.label}
                  checked={allergens.includes(item.value)}
                  onChange={() => toggleAllergen(item.value)}
                />
              ))}
            </div>
          </fieldset>

          <Button type="submit" variant="primary" fullWidth loading={submitting}>
            Create account
          </Button>
        </form>

        <p style={{ margin: "18px 0 0", fontSize: "0.9rem", color: "var(--color-muted)", textAlign: "center" }}>
          Already have an account?{" "}
          <Link to="/login" state={state} className="tg-link">
            Sign in
          </Link>
        </p>
      </div>
    </Container>
  );
}
