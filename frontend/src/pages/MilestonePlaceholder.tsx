import { Link } from "react-router-dom";
import { EmptyState } from "../components/ui/Feedback";
import { Container, PageHeading } from "../components/ui/Layout";

export interface MilestonePlaceholderProps {
  title: string;
  description: string;
}

/**
 * Honest consumer-facing placeholder for upcoming features.
 * Never simulates working commerce, chat, or order actions.
 */
export function MilestonePlaceholder({
  title,
  description,
}: MilestonePlaceholderProps) {
  return (
    <Container className="tg-page">
      <PageHeading title={title} description={description} />
      <EmptyState
        title="Coming soon."
        message="This feature is on the way and isn't available just yet."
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
