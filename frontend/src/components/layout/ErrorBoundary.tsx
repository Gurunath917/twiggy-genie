import { Component, type ErrorInfo, type ReactNode } from "react";
import { Button } from "../ui/Button";
import { Container } from "../ui/Layout";

interface Props {
  children: ReactNode;
}

interface State {
  hasError: boolean;
}

export class ErrorBoundary extends Component<Props, State> {
  state: State = { hasError: false };

  static getDerivedStateFromError(): State {
    return { hasError: true };
  }

  componentDidCatch(_error: Error, _info: ErrorInfo): void {
    // Intentionally avoid logging component trees or user state.
  }

  render() {
    if (this.state.hasError) {
      return (
        <Container className="tg-page">
          <div className="tg-error-box" role="alert">
            <h2>Something unexpected happened</h2>
            <p>
              We couldn&apos;t display this page right now. You can return home or reload to try again.
            </p>
            <div style={{ display: "flex", gap: "10px", justifyContent: "center", flexWrap: "wrap" }}>
              <Button variant="primary" onClick={() => this.setState({ hasError: false })}>
                Try again
              </Button>
              <a className="tg-btn" href="/">
                Go to Home
              </a>
            </div>
          </div>
        </Container>
      );
    }
    return this.props.children;
  }
}
