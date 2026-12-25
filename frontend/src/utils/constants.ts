import type { AllergenCode, CuisineType, DatasetCity, DietType, VegType } from "../api/types";

export const SUPPORTED_CITIES: readonly DatasetCity[] = [
  "Bengaluru",
  "Chennai",
  "Delhi",
  "Hyderabad",
  "Mumbai",
  "Pune",
];

export const SUPPORTED_CUISINES: readonly CuisineType[] = [
  "South Indian",
  "North Indian",
  "Chinese",
  "Biryani",
  "Street Food",
  "Healthy",
  "Desserts",
  "Seafood",
];

export const PRICE_BAND_OPTIONS: readonly { value: number; label: string; symbol: string }[] = [
  { value: 1, label: "Budget-friendly (₹)", symbol: "₹" },
  { value: 2, label: "Affordable (≤ ₹₹)", symbol: "₹₹" },
  { value: 3, label: "Upscale (≤ ₹₹₹)", symbol: "₹₹₹" },
  { value: 4, label: "All price tiers (≤ ₹₹₹₹)", symbol: "₹₹₹₹" },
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

export const ALLERGEN_LABEL: Record<string, string> = {
  dairy: "Dairy",
  egg: "Egg",
  gluten: "Gluten",
  peanut: "Peanut",
  shellfish: "Shellfish",
  soy: "Soy",
  tree_nut: "Tree nut",
};

export const DIET_LABEL: Record<DietType, string> = {
  veg: "Vegetarian",
  jain: "Jain",
  egg: "Egg",
  nonveg: "Non-veg",
};

export const VEG_TYPE_LABEL: Record<VegType, string> = {
  veg: "Vegetarian",
  egg: "Contains egg",
  nonveg: "Non-vegetarian",
};

export const PG_INT32_MAX = 2_147_483_647;
export const USERNAME_PATTERN = /^[a-z0-9_.-]{3,64}$/;
