import type { ProfileOut } from "../api/types";
import { DIET_LABEL } from "./constants";

export function formatRupees(amount: number): string {
  return `₹${Math.trunc(amount).toLocaleString("en-IN")}`;
}

export function formatPreferenceSummary(profile: ProfileOut | null): string {
  if (!profile) return "Dining preferences";
  const diet = DIET_LABEL[profile.diet];
  const allergens =
    profile.allergens.length > 0
      ? `Avoiding ${profile.allergens.map((a) => a.replace("_", " ")).join(", ")}`
      : "No allergen filters";
  const budget = profile.budget !== null ? ` · ${formatRupees(profile.budget)}` : "";
  return `${diet} · ${allergens}${budget}`;
}
