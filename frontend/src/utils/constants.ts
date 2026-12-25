import type { AllergenCode, DatasetCity, DietType } from "../api/types";

export const SUPPORTED_CITIES: readonly DatasetCity[] = [
  "Bengaluru",
  "Chennai",
  "Delhi",
  "Hyderabad",
  "Mumbai",
  "Pune",
];

export const SUPPORTED_DIETS: readonly { value: DietType; label: string; description: string }[] = [
  { value: "veg", label: "Vegetarian", description: "Vegetarian dishes only" },
  { value: "jain", label: "Jain", description: "Strictly vegetarian & Jain-friendly dishes" },
  { value: "egg", label: "Egg", description: "Vegetarian and egg dishes" },
  { value: "nonveg", label: "Non-vegetarian", description: "All dish categories permitted" },
];

export const SUPPORTED_ALLERGENS: readonly { value: AllergenCode; label: string }[] = [
  { value: "dairy", label: "Dairy" },
  { value: "egg", label: "Egg" },
  { value: "gluten", label: "Gluten" },
  { value: "peanut", label: "Peanut" },
  { value: "shellfish", label: "Shellfish" },
  { value: "soy", label: "Soy" },
  { value: "tree_nut", label: "Tree nut" },
];

export const DIET_LABEL: Record<DietType, string> = {
  veg: "Vegetarian",
  jain: "Jain",
  egg: "Egg",
  nonveg: "Non-veg",
};

export const PG_INT32_MAX = 2_147_483_647;
export const USERNAME_PATTERN = /^[a-z0-9_.-]{3,64}$/;
