import type { ProfileOut } from "../../api/types";
import { DIET_LABEL } from "../../utils/constants";
import { formatRupees } from "../../utils/format";
import { CheckIcon } from "../ui/Icons";

export const GENIE_STARTER_PROMPTS: readonly { label: string; prompt: string }[] = [
  { label: "Spicy dinner.", prompt: "Spicy dinner." },
  { label: "Vegetarian meals under ₹300.", prompt: "Vegetarian meals under ₹300." },
  { label: "Jain-friendly lunch.", prompt: "Jain-friendly lunch." },
  { label: "Quick meals.", prompt: "Quick meals." },
  { label: "Something sweet.", prompt: "Something sweet." },
  { label: "Help me choose.", prompt: "Help me choose." },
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
      <div className="tg-hero-kicker" style={{ marginBottom: "10px" }}>
        <CheckIcon />
        <span>
          {DIET_LABEL[profile.diet]} · {profile.city} · {allergensText}
          {budgetText}
        </span>
      </div>
      <h1 id="genie-welcome-heading">What sounds delicious today?</h1>
      <p className="tg-genie-welcome-copy">
        Ask for a craving, budget, or cuisine and Genie checks live kitchens against your saved dietary and allergen rules. Orders always require your explicit confirmation in checkout.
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
            {item.label}
          </button>
        ))}
      </div>
    </section>
  );
}
