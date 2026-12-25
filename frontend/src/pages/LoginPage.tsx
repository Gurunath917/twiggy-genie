import { useState, type FormEvent } from "react";
import { Link, useLocation, useNavigate } from "react-router-dom";
import { isAbortError, toFriendlyError } from "../api/errors";
import { useAuth } from "../state/AuthContext";
import { useToast } from "../state/ToastContext";
import { getSafeRedirectPath } from "../utils/safePath";
import { Button } from "../components/ui/Button";
import { InputField } from "../components/ui/Fields";
import { Container } from "../components/ui/Layout";

interface LocationState {
  from?: string;
}

export function LoginPage() {
  const { login, sessionNotice, clearSessionNotice } = useAuth();
  const { notify } = useToast();
  const navigate = useNavigate();
  const location = useLocation();
  const state = (location.state ?? {}) as LocationState;
  const redirectTo = getSafeRedirectPath(state.from, "/");

  const [username, setUsername] = useState("");
  const [password, setPassword] = useState("");
  const [submitting, setSubmitting] = useState(false);
  const [errorMsg, setErrorMsg] = useState<string | null>(null);
  const [fieldErrors, setFieldErrors] = useState<{ username?: string; password?: string }>({});

  const handleSubmit = async (e: FormEvent) => {
    e.preventDefault();
    clearSessionNotice();
    setErrorMsg(null);
    const nextErrors: { username?: string; password?: string } = {};

    if (!username.trim()) {
      nextErrors.username = "Enter your username.";
    }
    if (!password.trim()) {
      nextErrors.password = "Enter your password.";
    }
    if (Object.keys(nextErrors).length > 0) {
      setFieldErrors(nextErrors);
      return;
    }

    setFieldErrors({});
    setSubmitting(true);
    try {
      await login({ username: username.trim().toLowerCase(), password });
      notify("Signed in.", "safe");
      navigate(redirectTo, { replace: true });
    } catch (err) {
      if (isAbortError(err)) return;
      setErrorMsg(toFriendlyError(err));
    } finally {
      setSubmitting(false);
    }
  };

  return (
    <Container className="tg-auth-wrap">
      <div className="tg-auth-card">
        <h1>Sign in</h1>
        <p className="tg-auth-sub">Access your saved dining preferences, basket, and order history.</p>

        {sessionNotice && (
          <div className="tg-callout tg-callout-warn" role="status">
            {sessionNotice}
          </div>
        )}
        {errorMsg && (
          <div className="tg-callout tg-callout-err" role="alert">
            {errorMsg}
          </div>
        )}

        <form onSubmit={handleSubmit} noValidate>
          <InputField
            id="login-username"
            label="Username"
            autoComplete="username"
            required
            value={username}
            error={fieldErrors.username}
            onChange={(e) => setUsername(e.target.value)}
          />
          <InputField
            id="login-password"
            label="Password"
            type="password"
            autoComplete="current-password"
            passwordToggle
            required
            value={password}
            error={fieldErrors.password}
            onChange={(e) => setPassword(e.target.value)}
          />
          <Button type="submit" variant="primary" fullWidth loading={submitting}>
            Sign in
          </Button>
        </form>

        <p style={{ margin: "18px 0 0", fontSize: "0.9rem", color: "var(--color-muted)", textAlign: "center" }}>
          New to Twiggy Genie?{" "}
          <Link to="/register" state={state} className="tg-link">
            Create an account
          </Link>
        </p>
      </div>
    </Container>
  );
}
