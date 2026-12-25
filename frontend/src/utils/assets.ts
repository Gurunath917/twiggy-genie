import heroSpread from "../assets/photos/hero-spread.webp";
import southIndian from "../assets/photos/south-indian.webp";
import northIndian from "../assets/photos/north-indian.webp";
import biryani from "../assets/photos/biryani.webp";
import chinese from "../assets/photos/chinese.webp";
import streetFood from "../assets/photos/street-food.webp";
import healthy from "../assets/photos/healthy.webp";
import desserts from "../assets/photos/desserts.webp";
import seafood from "../assets/photos/seafood.webp";

export const HERO_FOOD_ASSET = {
  src: heroSpread,
  width: 1200,
  height: 800,
  alt: "Illustrative table spread of South Indian dosa, North Indian paneer curry, chutneys, and sambar",
} as const;

export interface CuisineAsset {
  key: string;
  src: string;
  width: number;
  height: number;
  alt: string;
}

export const CUISINE_ASSETS: readonly CuisineAsset[] = [
  { key: "South Indian", src: southIndian, width: 720, height: 608, alt: "Illustrative South Indian cuisine category" },
  { key: "North Indian", src: northIndian, width: 720, height: 540, alt: "Illustrative North Indian cuisine category" },
  { key: "Chinese", src: chinese, width: 720, height: 540, alt: "Illustrative Chinese cuisine category" },
  { key: "Biryani", src: biryani, width: 720, height: 540, alt: "Illustrative Biryani cuisine category" },
  { key: "Street Food", src: streetFood, width: 720, height: 540, alt: "Illustrative Street Food cuisine category" },
  { key: "Healthy", src: healthy, width: 720, height: 540, alt: "Illustrative Healthy meals category" },
  { key: "Desserts", src: desserts, width: 720, height: 540, alt: "Illustrative Desserts cuisine category" },
  { key: "Seafood", src: seafood, width: 720, height: 540, alt: "Illustrative Seafood cuisine category" },
];

const CUISINE_ASSET_BY_KEY = new Map<string, CuisineAsset>(
  CUISINE_ASSETS.map((asset) => [asset.key.toLowerCase(), asset]),
);

/**
 * Look up the approved illustrative WebP asset for a cuisine category.
 * Returns null when no exact category match exists (never fabricates dish photos).
 */
export function getCuisineAsset(cuisine: string | undefined | null): CuisineAsset | null {
  if (!cuisine) return null;
  return CUISINE_ASSET_BY_KEY.get(cuisine.trim().toLowerCase()) ?? null;
}
