import { useId, useState } from "react";
import type { GenieToolActivityItem } from "../../state/GenieContext";
import { Badge, type BadgeTone } from "../ui/Badge";
import { ChevronDownIcon } from "../ui/Icons";

const TOOL_LABELS: Record<string, string> = {
  search_restaurants: "Finding kitchens",
  get_menu: "Checking available dishes",
  add_to_cart: "Updating your basket",
  view_cart: "Checking your basket",
  preview_order: "Reviewing your order",
  place_order: "Submitting your order",
  track_order: "Checking order status",
  cancel_order: "Requesting cancellation",
};

function getActivityLabel(tool: string): string {
  return TOOL_LABELS[tool] ?? "Checking kitchen details";
}

function getStatusMeta(status: GenieToolActivityItem["status"]): {
  label: string;
  tone: BadgeTone;
} {
  switch (status) {
    case "ok":
      return { label: "Completed", tone: "safe" };
    case "rejected":
      return { label: "Not completed", tone: "warn" };
    case "unknown":
      return { label: "Unconfirmed", tone: "err" };
    default:
      return { label: "Checking…", tone: "neutral" };
  }
}

/**
 * Compact customer-facing activity bar driven strictly by real SSE tool events.
 * Never exposes raw tool arguments, internal prompts, tokens, or provider debug payloads.
 */
export function GenieToolActivity({
  activities,
}: {
  activities: GenieToolActivityItem[];
}) {
  const [expanded, setExpanded] = useState(false);
  const panelId = useId();

  if (activities.length === 0) return null;

  const hasUnknown = activities.some((a) => a.status === "unknown");
  const hasRejected = activities.some((a) => a.status === "rejected");
  const anyRunning = activities.some((a) => a.status === "running");

  const summaryText = anyRunning
    ? getActivityLabel(activities[activities.length - 1].tool)
    : hasUnknown
      ? "Some activity could not be confirmed"
      : hasRejected
        ? "Completed with steps that need attention"
        : activities.length === 1
          ? getActivityLabel(activities[0].tool)
          : `${activities.length} checks completed`;

  return (
    <div className="tg-activity">
      <button
        type="button"
        className="tg-activity-toggle"
        aria-expanded={expanded}
        aria-controls={panelId}
        onClick={() => setExpanded((prev) => !prev)}
      >
        <span className="tg-activity-left">
          <span
            className={[
              "tg-activity-dot",
              anyRunning ? "is-running" : "",
              hasUnknown ? "is-unknown" : hasRejected ? "is-warn" : "",
            ]
              .filter(Boolean)
              .join(" ")}
            aria-hidden="true"
          />
          <span>{summaryText}</span>
        </span>
        <ChevronDownIcon
          className={`tg-chevron ${expanded ? "is-open" : ""}`.trim()}
        />
      </button>

      {expanded && (
        <ul id={panelId} className="tg-activity-list">
          {activities.map((item) => {
            const meta = getStatusMeta(item.status);
            return (
              <li key={item.id} className="tg-activity-row">
                <span>{getActivityLabel(item.tool)}</span>
                <Badge tone={meta.tone}>{meta.label}</Badge>
              </li>
            );
          })}
        </ul>
      )}
    </div>
  );
}
