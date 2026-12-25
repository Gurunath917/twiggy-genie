import { useRef, useState, type FormEvent } from "react";
import { Link, useLocation, useNavigate } from "react-router-dom";
import { isAbortError, toFriendlyError } from "../api/errors";
import { useAuth } from "../state/AuthContext";
import { useToast } from "../state/ToastContext";
import { getCuisineAsset } from "../utils/assets";
import { getSafeRedirectPath } from "../utils/safePath";
import { AuthLayout } from "../components/auth/AuthLayout";
import { Button } from "../components/ui/Button";
import { InputField } from "../components/ui/Fields";
import { LockIcon, UserIcon } from "../components/ui/Icons";

interface LocationState {
  from?: string;
}

const LOGIN_ASIDE_POINTS = [
  "Instant access to your saved city & dietary filters",
  "Consistent allergen checks across every kitchen menu",
  "Whole-rupee prices and flexible budget guidance",
] as const;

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
  const submittingRef = useRef(false);
  const [errorMsg, setErrorMsg] = useState<string | null>(null);
  const [fieldErrors, setFieldErrors] = useState<{ username?: string; password?: string }>({});

  const asideAsset = getCuisineAsset("North Indian")!;

  const handleSubmit = async (e: FormEvent) => {
    e.preventDefault();
    if (submittingRef.current) return;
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
      const firstId = nextErrors.username ? "login-username" : "login-password";
      document.getElementById(firstId)?.focus();
      return;
    }

    setFieldErrors({});
    submittingRef.current = true;
    setSubmitting(true);
    try {
      await login({ username: username.trim().toLowerCase(), password });
      notify("Signed in.", "safe");
      navigate(redirectTo, { replace: true });
    } catch (err) {
      if (isAbortError(err)) return;
      setErrorMsg(toFriendlyError(err));
    } finally {
      submittingRef.current = false;
      setSubmitting(false);
    }
  };

  return (
    <AuthLayout
      imageSrc={asideAsset.src}
      imageAlt={asideAsset.alt}
      imageWidth={asideAsset.width}
      imageHeight={asideAsset.height}
      asideHeading="Your preferences, ready when you are."
      asideCopy="Pick up right where you left off with kitchens matched to your saved city, diet, and allergen rules."
      asidePoints={LOGIN_ASIDE_POINTS}
    >
      <h1>Welcome back to your table.</h1>
      <p className="tg-auth-sub">Sign in to discover kitchens matched to how you eat.</p>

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
          leadingIcon={<UserIcon />}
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
          leadingIcon={<LockIcon />}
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

      <p className="tg-auth-footer">
        New to Twiggy Genie?{" "}
        <Link to="/register" state={state} className="tg-link">
          Create an account
        </Link>
      </p>
    </AuthLayout>
  );
}
