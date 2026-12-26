import { useState, type FormEvent, type ReactNode } from "react";
import type {
  AllergenCode,
  DatasetCity,
  DietType,
  ProfileOut,
  ProfileUpdateRequest,
} from "../../api/types";
import { isAbortError, toFriendlyError } from "../../api/errors";
import {
  PG_INT32_MAX,
  SUPPORTED_ALLERGENS,
  SUPPORTED_CITIES,
} from "../../utils/constants";
import { Button } from "../ui/Button";
import { CheckboxPill, InputField, SelectField } from "../ui/Fields";
import {
  CheckIcon,
  ChevronDownIcon,
  EggIcon,
  LeafIcon,
  SproutIcon,
  UtensilsIcon,
} from "../ui/Icons";

export interface PreferencesFormProps {
  profile: ProfileOut;
  onSave: (payload: ProfileUpdateRequest) => Promise<void>;
}

const PREF_DIET_CHOICES: readonly {
  value: DietType;
  label: string;
  description: string;
  badgeClass: string;
  icon: ReactNode;
}[] = [
  {
    value: "veg",
    label: "Vegetarian",
    description: "Vegetarian dishes only.",
    badgeClass: "is-veg",
    icon: <LeafIcon />,
  },
  {
    value: "jain",
    label: "Jain",
    description: "Strictly vegetarian & Jain-friendly.",
    badgeClass: "is-jain",
    icon: <SproutIcon />,
  },
  {
    value: "egg",
    label: "Egg",
    description: "Vegetarian and egg dishes.",
    badgeClass: "is-egg",
    icon: <EggIcon />,
  },
  {
    value: "nonveg",
    label: "Non-vegetarian",
    description: "All dish categories permitted.",
    badgeClass: "is-nonveg",
    icon: <UtensilsIcon />,
  },
];

export function PreferencesForm({ profile, onSave }: PreferencesFormProps) {
  const [diet, setDiet] = useState<DietType>(profile.diet);
  const [city, setCity] = useState<DatasetCity>(profile.city);
  const [allergens, setAllergens] = useState<AllergenCode[]>(profile.allergens);
  const [budgetText, setBudgetText] = useState<string>(
    profile.budget !== null ? String(profile.budget) : "",
  );
  const [addressLine, setAddressLine] = useState<string>("");
  const [clearAddress, setClearAddress] = useState(false);
  const [latText, setLatText] = useState<string>(
    profile.lat !== null ? String(profile.lat) : "",
  );
  const [lngText, setLngText] = useState<string>(
    profile.lng !== null ? String(profile.lng) : "",
  );

  const [saving, setSaving] = useState(false);
  const [advancedOpen, setAdvancedOpen] = useState(false);
  const [errorMsg, setErrorMsg] = useState<string | null>(null);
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
    const payload: ProfileUpdateRequest = {
      diet,
      city,
      allergens: Array.from(new Set(allergens)),
    };

    const trimmedBudget = budgetText.trim();
    if (trimmedBudget === "") {
      payload.budget = null;
    } else if (!/^\d+$/.test(trimmedBudget)) {
      nextErrors.budget = "Enter a whole-rupee amount with no decimals.";
    } else {
      const parsed = Number(trimmedBudget);
      if (!Number.isSafeInteger(parsed) || parsed < 1 || parsed > PG_INT32_MAX) {
        nextErrors.budget = "Enter a budget between ₹1 and ₹2,147,483,647.";
      } else {
        payload.budget = parsed;
      }
    }

    if (clearAddress) {
      payload.address_line = null;
    } else if (addressLine.trim() !== "") {
      if (addressLine.length > 255) {
        nextErrors.address = "Address must be 255 characters or fewer.";
      } else {
        payload.address_line = addressLine.trim();
      }
    }

    const trimmedLat = latText.trim();
    const trimmedLng = lngText.trim();
    if ((trimmedLat === "") !== (trimmedLng === "")) {
      nextErrors.coords = "Provide both latitude and longitude, or leave both empty.";
    } else if (trimmedLat !== "" && trimmedLng !== "") {
      const lat = Number(trimmedLat);
      const lng = Number(trimmedLng);
      if (!Number.isFinite(lat) || lat < -90 || lat > 90) {
        nextErrors.lat = "Latitude must be between -90 and 90.";
      }
      if (!Number.isFinite(lng) || lng < -180 || lng > 180) {
        nextErrors.lng = "Longitude must be between -180 and 180.";
      }
      if (!nextErrors.lat && !nextErrors.lng) {
        payload.lat = lat;
        payload.lng = lng;
      }
    } else if (profile.lat !== null || profile.lng !== null) {
      payload.lat = null;
      payload.lng = null;
    }

    if (Object.keys(nextErrors).length > 0) {
      if (nextErrors.coords || nextErrors.lat || nextErrors.lng) {
        setAdvancedOpen(true);
      }
      setFieldErrors(nextErrors);
      return;
    }

    setFieldErrors({});
    setSaving(true);
    try {
      await onSave(payload);
      setAddressLine("");
      setClearAddress(false);
    } catch (err) {
      if (isAbortError(err)) return;
      setErrorMsg(toFriendlyError(err));
    } finally {
      setSaving(false);
    }
  };

  return (
    <form onSubmit={handleSubmit} noValidate>
      {errorMsg && (
        <div className="tg-callout tg-callout-err" role="alert">
          {errorMsg}
        </div>
      )}

      <section id="delivery-location" className="tg-pref-section" aria-labelledby="pref-location-heading">
        <h2 id="pref-location-heading" className="tg-pref-section-title">Delivery location</h2>
        <div className="tg-form-grid">
          <SelectField
            id="pref-city"
            label="Delivery city"
            hint="Default city for discovering open restaurants."
            value={city}
            onChange={(e) => setCity(e.target.value as DatasetCity)}
          >
            {SUPPORTED_CITIES.map((c) => (
              <option key={c} value={c}>
                {c}
              </option>
            ))}
          </SelectField>

          <div className="tg-field" style={{ marginBottom: 0 }}>
            <InputField
              id="pref-address"
              label="Delivery address"
              hint="Enter an address to save or update it. For privacy, saved addresses are not displayed here."
              type="text"
              maxLength={255}
              disabled={clearAddress}
              placeholder="Street, area, landmark (optional)"
              value={addressLine}
              error={fieldErrors.address}
              onChange={(e) => setAddressLine(e.target.value)}
            />
            <CheckboxPill
              id="pref-clear-address"
              label="Remove saved address"
              checked={clearAddress}
              onChange={(e) => {
                setClearAddress(e.target.checked);
                if (e.target.checked) setAddressLine("");
              }}
            />
          </div>
        </div>

        <div className="tg-advanced-section" style={{ marginBottom: 0 }}>
          <button
            type="button"
            className="tg-advanced-toggle"
            aria-expanded={advancedOpen}
            aria-controls="pref-advanced-location"
            onClick={() => setAdvancedOpen((prev) => !prev)}
          >
            <span>
              <strong>Precise location (optional)</strong>
              <span className="tg-hint" style={{ display: "block", fontWeight: 400 }}>
                {profile.lat !== null && profile.lng !== null
                  ? "Saved coordinates active — expand to view or edit."
                  : "Estimated from your city centre unless you add coordinates."}
              </span>
            </span>
            <ChevronDownIcon className={advancedOpen ? "tg-chevron is-open" : "tg-chevron"} />
          </button>

          <div id="pref-advanced-location" hidden={!advancedOpen} className="tg-advanced-body">
            <p className="tg-hint" style={{ margin: "0 0 12px" }}>
              Provide both values for precise delivery-time estimates; otherwise your city centre is used.
            </p>
            {fieldErrors.coords && (
              <div className="tg-field-error" role="alert" style={{ marginBottom: "10px" }}>
                {fieldErrors.coords}
              </div>
            )}
            <div className="tg-form-grid">
              <InputField
                id="pref-lat"
                label="Latitude"
                type="text"
                inputMode="decimal"
                placeholder="e.g. 12.9716"
                value={latText}
                error={fieldErrors.lat}
                onChange={(e) => setLatText(e.target.value)}
              />
              <InputField
                id="pref-lng"
                label="Longitude"
                type="text"
                inputMode="decimal"
                placeholder="e.g. 77.5946"
                value={lngText}
                error={fieldErrors.lng}
                onChange={(e) => setLngText(e.target.value)}
              />
            </div>
          </div>
        </div>
      </section>

      <section className="tg-pref-section" aria-labelledby="pref-food-heading">
        <h2 id="pref-food-heading" className="tg-pref-section-title">Food preferences</h2>
        <fieldset className="tg-diet-fieldset" style={{ marginBottom: 0 }}>
          <legend className="visually-hidden">Food preference</legend>
          <div className="tg-diet-grid">
            {PREF_DIET_CHOICES.map((option) => (
              <label key={option.value} className="tg-diet-card">
                <input
                  type="radio"
                  name="pref-diet"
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
      </section>

      <section className="tg-pref-section" aria-labelledby="pref-allergens-heading">
        <fieldset style={{ border: 0, padding: 0, margin: 0 }}>
          <legend id="pref-allergens-heading" className="tg-pref-section-title">
            Allergies to avoid
          </legend>
          <p className="tg-hint" style={{ margin: "2px 0 10px" }}>
            Dishes with these allergens are excluded automatically. Selecting Egg also blocks all egg-category dishes. Listed information cannot guarantee zero cross-contamination.
          </p>
          <div className="tg-allergen-chip-grid">
            {SUPPORTED_ALLERGENS.map((item) => (
              <label key={item.value} className="tg-allergen-chip">
                <input
                  id={`pref-allergen-${item.value}`}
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
      </section>

      <section className="tg-pref-section" aria-labelledby="pref-budget-heading">
        <h2 id="pref-budget-heading" className="tg-pref-section-title">Preferred budget</h2>
        <div style={{ maxWidth: "360px" }}>
          <InputField
            id="pref-budget"
            label="Preferred budget (₹)"
            hint="Flexible preference — warns you when exceeded without blocking orders."
            type="text"
            inputMode="numeric"
            placeholder="Optional whole rupees (e.g. 300)"
            value={budgetText}
            error={fieldErrors.budget}
            onChange={(e) => setBudgetText(e.target.value)}
          />
        </div>
      </section>

      <div className="tg-pref-save-row">
        <Button type="submit" variant="primary" loading={saving}>
          Save changes
        </Button>
      </div>
    </form>
  );
}
