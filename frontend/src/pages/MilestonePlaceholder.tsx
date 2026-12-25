import { Link } from "react-router-dom";
import { EmptyState } from "../components/ui/Feedback";
import { Container, PageHeading } from "../components/ui/Layout";

export interface MilestonePlaceholderProps {
  title: string;
  description: string;
  milestone: string;
}

/**
 * Honest temporary placeholder for routes implemented in M7.2–M7.4.
 * Never simulates working commerce, chat, or order actions.
 */
export function MilestonePlaceholder({
  title,
  description,
  milestone,
}: MilestonePlaceholderProps) {
  return (
    <Container className="tg-page">
      <PageHeading title={title} description={description} />
      <EmptyState
        title={`Scheduled for ${milestone}`}
        message="This screen's live backend connection is part of an upcoming milestone and is intentionally not simulated here."
        action={
          <div style={{ display: "flex", gap: "10px", justifyContent: "center", flexWrap: "wrap" }}>
            <Link to="/" className="tg-btn tg-btn-primary">
              Back to Home
            </Link>
            <Link to="/preferences" className="tg-btn">
              Manage preferences
            </Link>
          </div>
        }
      />
    </Container>
  );
}
