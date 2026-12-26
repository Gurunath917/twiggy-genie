import type { ReactNode } from "react";
import type { ProfileOut } from "../../api/types";
import { DIET_LABEL } from "../../utils/constants";
import { formatRupees } from "../../utils/format";
import {
  CheckIcon,
  ClockIcon,
  ClocheIcon,
  LeafIcon,
  SearchIcon,
  SproutIcon,
  StarIcon,
  UtensilsIcon,
} from "../ui/Icons";

export const GENIE_STARTER_PROMPTS: readonly {
  label: string;
  prompt: string;
  icon: ReactNode;
}[] = [
  { label: "Spicy dinner.", prompt: "Spicy dinner.", icon: <UtensilsIcon width="16" height="16" /> },
  {
    label: "Vegetarian meals under ₹300.",
    prompt: "Vegetarian meals under ₹300.",
    icon: <LeafIcon width="16" height="16" />,
  },
  {
    label: "Jain-friendly lunch.",
    prompt: "Jain-friendly lunch.",
    icon: <SproutIcon width="16" height="16" />,
  },
  { label: "Quick meals.", prompt: "Quick meals.", icon: <ClockIcon width="16" height="16" /> },
  { label: "Something sweet.", prompt: "Something sweet.", icon: <StarIcon width="16" height="16" /> },
  { label: "Help me choose.", prompt: "Help me choose.", icon: <SearchIcon width="16" height="16" /> },
];

export interface GenieWelcomeProps {
  profile: ProfileOut;
  disabled: boolean;
  onSelectPrompt: (prompt: string) => void;
}

export function GenieWelcome({
  profile,
  disabled,
  onSelectPrompt,
}: GenieWelcomeProps) {
  const allergensText =
    profile.allergens.length > 0
      ? `avoiding ${profile.allergens.map((a) => a.replace("_", " ")).join(", ")}`
      : "no saved allergen exclusions";
  const budgetText =
    profile.budget !== null ? ` · preferred budget ${formatRupees(profile.budget)}` : "";

  return (
    <section className="tg-genie-welcome" aria-labelledby="genie-welcome-heading">
      <div className="tg-genie-avatar-lg" aria-hidden="true">
        <ClocheIcon width="24" height="24" />
      </div>
      <div className="tg-hero-kicker" style={{ marginBottom: "8px" }}>
        <CheckIcon />
        <span>
          {DIET_LABEL[profile.diet]} · {profile.city} · {allergensText}
          {budgetText}
        </span>
      </div>
      <h1 id="genie-welcome-heading">What are you craving today?</h1>
      <p className="tg-genie-welcome-copy">
        Tell me your mood, budget or favourite cuisine. I&apos;ll use your saved dining preferences.
      </p>

      <div className="tg-starter-grid" role="group" aria-label="Starter meal prompts">
        {GENIE_STARTER_PROMPTS.map((item) => (
          <button
            key={item.label}
            type="button"
            className="tg-starter-btn"
            disabled={disabled}
            onClick={() => onSelectPrompt(item.prompt)}
          >
            <span className="tg-starter-icon" aria-hidden="true">
              {item.icon}
            </span>
            <span>{item.label}</span>
          </button>
        ))}
      </div>
    </section>
  );
}
