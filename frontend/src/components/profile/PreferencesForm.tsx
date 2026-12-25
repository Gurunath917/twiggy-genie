import { useState, type FormEvent } from "react";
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
  SUPPORTED_DIETS,
} from "../../utils/constants";
import { Button } from "../ui/Button";
import { CheckboxPill, InputField, SelectField } from "../ui/Fields";
import { ChevronDownIcon } from "../ui/Icons";

export interface PreferencesFormProps {
  profile: ProfileOut;
  onSave: (payload: ProfileUpdateRequest) => Promise<void>;
}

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

      <div className="tg-form-grid">
        <SelectField
          id="pref-diet"
          label="Dietary preference"
          hint="Strictly enforced on dishes you add to your basket."
          value={diet}
          onChange={(e) => setDiet(e.target.value as DietType)}
        >
          {SUPPORTED_DIETS.map((option) => (
            <option key={option.value} value={option.value}>
              {option.label} — {option.description}
            </option>
          ))}
        </SelectField>

        <SelectField
          id="pref-city"
          label="City"
          hint="Default city for discovering open kitchens."
          value={city}
          onChange={(e) => setCity(e.target.value as DatasetCity)}
        >
          {SUPPORTED_CITIES.map((c) => (
            <option key={c} value={c}>
              {c}
            </option>
          ))}
        </SelectField>

        <InputField
          id="pref-budget"
          label="Preferred budget (₹)"
          hint="Flexible preference only — alerts you if exceeded, never blocks ordering."
          type="text"
          inputMode="numeric"
          placeholder="Optional whole rupees (e.g. 300)"
          value={budgetText}
          error={fieldErrors.budget}
          onChange={(e) => setBudgetText(e.target.value)}
        />

        <div className="tg-field">
          <InputField
            id="pref-address"
            label="Delivery address"
            hint="Not displayed after saving. Enter a new address to update it."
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

      <fieldset style={{ border: 0, padding: 0, margin: "4px 0 20px" }}>
        <legend className="tg-label">Allergens to avoid</legend>
        <p className="tg-hint" style={{ margin: "2px 0 8px" }}>
          Hard safety filter. Selecting Egg also blocks all egg-category dishes.
        </p>
        <div className="tg-check-grid">
          {SUPPORTED_ALLERGENS.map((item) => (
            <CheckboxPill
              key={item.value}
              id={`pref-allergen-${item.value}`}
              label={item.label}
              checked={allergens.includes(item.value)}
              onChange={() => toggleAllergen(item.value)}
            />
          ))}
        </div>
      </fieldset>

      <div className="tg-advanced-section">
        <button
          type="button"
          className="tg-advanced-toggle"
          aria-expanded={advancedOpen}
          aria-controls="pref-advanced-location"
          onClick={() => setAdvancedOpen((prev) => !prev)}
        >
          <span>
            <strong>Advanced location settings</strong>
            <span className="tg-hint" style={{ display: "block", fontWeight: 400 }}>
              {profile.lat !== null && profile.lng !== null
                ? "Saved coordinates active — expand to view or edit."
                : "Optional map coordinates for delivery-time estimates."}
            </span>
          </span>
          <ChevronDownIcon className={advancedOpen ? "tg-chevron is-open" : "tg-chevron"} />
        </button>

        <div id="pref-advanced-location" hidden={!advancedOpen} className="tg-advanced-body">
          <p className="tg-hint" style={{ margin: "0 0 12px" }}>
            Provide both values for precise delivery-time estimates; otherwise your city center is used.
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

      <Button type="submit" variant="primary" loading={saving}>
        Save preferences
      </Button>
    </form>
  );
}
