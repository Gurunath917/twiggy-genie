import { Link } from "react-router-dom";
import { useDocumentTitle } from "../hooks/useDocumentTitle";
import { EmptyState } from "../components/ui/Feedback";
import { Container } from "../components/ui/Layout";

export function NotFoundPage() {
  useDocumentTitle("Page not found | Twiggy Genie");
  return (
    <Container className="tg-page">
      <EmptyState
        title="Page not found"
        message="We couldn't find the page you requested. Head back to Home to continue exploring."
        action={
          <Link to="/" className="tg-btn tg-btn-primary">
            Go to Home
          </Link>
        }
      />
    </Container>
  );
}
