import { Navigate, useLocation } from "react-router-dom";
import type { ReactNode } from "react";
import { useAuth } from "../../state/AuthContext";
import { Spinner } from "../ui/Feedback";
import { Container } from "../ui/Layout";

export function ProtectedRoute({ children }: { children: ReactNode }) {
  const { status } = useAuth();
  const location = useLocation();

  if (status === "initializing") {
    return (
      <Container className="tg-page">
        <Spinner label="Checking your session..." />
      </Container>
    );
  }

  if (status !== "authenticated") {
    const from = `${location.pathname}${location.search}${location.hash}`;
    return <Navigate to="/login" replace state={{ from }} />;
  }

  return <>{children}</>;
}
