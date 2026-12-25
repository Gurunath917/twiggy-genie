import {
  createContext,
  useCallback,
  useContext,
  useEffect,
  useMemo,
  useRef,
  useState,
  type ReactNode,
} from "react";
import { loginApi, registerApi } from "../api/auth";
import { registerUnauthorizedHandler } from "../api/client";
import { isAbortError } from "../api/errors";
import { getMeApi, patchMeApi } from "../api/profile";
import type {
  LoginRequest,
  ProfileUpdateRequest,
  RegisterRequest,
  UserOut,
} from "../api/types";
import {
  clearStoredSession,
  getStoredToken,
  setStoredSession,
} from "./tokenStorage";

export type AuthStatus = "initializing" | "authenticated" | "unauthenticated";

/**
 * Thrown when account registration succeeded (HTTP 201) but automatic sign-in failed.
 * Callers must NOT retry registration or claim the account wasn't created.
 */
export class AccountCreatedSignInFailedError extends Error {
  readonly causeError: unknown;

  constructor(causeError: unknown) {
    super("Your account was created, but we couldn't sign you in automatically. Please sign in to continue.");
    this.name = "AccountCreatedSignInFailedError";
    this.causeError = causeError;
  }
}

function makeStaleSessionError(): DOMException {
  return new DOMException("Authentication session changed.", "AbortError");
}

interface AuthContextValue {
  status: AuthStatus;
  user: UserOut | null;
  sessionNotice: string | null;
  clearSessionNotice: () => void;
  login: (payload: LoginRequest) => Promise<UserOut>;
  register: (payload: RegisterRequest) => Promise<UserOut>;
  logout: () => void;
  refreshProfile: (signal?: AbortSignal) => Promise<UserOut>;
  updateProfile: (payload: ProfileUpdateRequest) => Promise<UserOut>;
}

const AuthContext = createContext<AuthContextValue | null>(null);

export function AuthProvider({ children }: { children: ReactNode }) {
  const [status, setStatus] = useState<AuthStatus>(() =>
    getStoredToken() ? "initializing" : "unauthenticated",
  );
  const [user, setUser] = useState<UserOut | null>(null);
  const [sessionNotice, setSessionNotice] = useState<string | null>(null);

  // Monotonic session generation counter: invalidated on logout, new login, or valid 401.
  const authEpochRef = useRef(0);
  const activeControllersRef = useRef<Set<AbortController>>(new Set());

  const trackController = useCallback((controller: AbortController) => {
    activeControllersRef.current.add(controller);
    return () => {
      activeControllersRef.current.delete(controller);
    };
  }, []);

  const abortAllActive = useCallback(() => {
    for (const controller of activeControllersRef.current) {
      controller.abort();
    }
    activeControllersRef.current.clear();
  }, []);

  const handleUnauthorized = useCallback(
    (failedToken: string | null) => {
      const currentToken = getStoredToken();
      // Ignore stale 401 responses belonging to a previously replaced token.
      if (failedToken && currentToken && failedToken !== currentToken) {
        return;
      }
      authEpochRef.current += 1;
      abortAllActive();
      clearStoredSession();
      setUser(null);
      setStatus("unauthenticated");
      setSessionNotice("Your session expired. Please sign in again.");
    },
    [abortAllActive],
  );

  useEffect(() => {
    registerUnauthorizedHandler(handleUnauthorized);
    return () => {
      registerUnauthorizedHandler(null);
      abortAllActive();
    };
  }, [handleUnauthorized, abortAllActive]);

  useEffect(() => {
    const token = getStoredToken();
    if (!token) {
      setStatus("unauthenticated");
      return;
    }

    const epoch = ++authEpochRef.current;
    const controller = new AbortController();
    const release = trackController(controller);

    getMeApi(controller.signal, token)
      .then((loadedUser) => {
        if (epoch !== authEpochRef.current || controller.signal.aborted) return;
        setUser(loadedUser);
        setStatus("authenticated");
      })
      .catch((err) => {
        if (epoch !== authEpochRef.current || controller.signal.aborted || isAbortError(err)) {
          return;
        }
        clearStoredSession();
        setUser(null);
        setStatus("unauthenticated");
      })
      .finally(release);

    return () => {
      controller.abort();
      release();
    };
  }, [trackController]);

  const performLoginForEpoch = useCallback(
    async (payload: LoginRequest, epoch: number): Promise<UserOut> => {
      const controller = new AbortController();
      const release = trackController(controller);
      try {
        const authRes = await loginApi(payload, controller.signal);
        if (epoch !== authEpochRef.current || controller.signal.aborted) {
          throw makeStaleSessionError();
        }
        // Verify /api/me using the returned token BEFORE committing token to sessionStorage.
        const me = await getMeApi(controller.signal, authRes.token);
        if (epoch !== authEpochRef.current || controller.signal.aborted) {
          throw makeStaleSessionError();
        }
        setStoredSession(authRes.token, authRes.expires_in);
        setUser(me);
        setSessionNotice(null);
        setStatus("authenticated");
        return me;
      } catch (err) {
        if (epoch !== authEpochRef.current || isAbortError(err)) {
          throw makeStaleSessionError();
        }
        throw err;
      } finally {
        release();
      }
    },
    [trackController],
  );

  const login = useCallback(
    async (payload: LoginRequest): Promise<UserOut> => {
      abortAllActive();
      const epoch = ++authEpochRef.current;
      return performLoginForEpoch(payload, epoch);
    },
    [abortAllActive, performLoginForEpoch],
  );

  const register = useCallback(
    async (payload: RegisterRequest): Promise<UserOut> => {
      abortAllActive();
      const epoch = ++authEpochRef.current;
      const controller = new AbortController();
      const release = trackController(controller);
      try {
        await registerApi(payload, controller.signal);
      } catch (err) {
        if (epoch !== authEpochRef.current || isAbortError(err)) {
          throw makeStaleSessionError();
        }
        throw err;
      } finally {
        release();
      }

      if (epoch !== authEpochRef.current) {
        throw makeStaleSessionError();
      }

      try {
        return await performLoginForEpoch(
          { username: payload.username, password: payload.password },
          epoch,
        );
      } catch (err) {
        if (epoch !== authEpochRef.current || isAbortError(err)) {
          throw makeStaleSessionError();
        }
        throw new AccountCreatedSignInFailedError(err);
      }
    },
    [abortAllActive, performLoginForEpoch, trackController],
  );

  const logout = useCallback(() => {
    authEpochRef.current += 1;
    abortAllActive();
    clearStoredSession();
    setUser(null);
    setSessionNotice(null);
    setStatus("unauthenticated");
  }, [abortAllActive]);

  const refreshProfile = useCallback(
    async (externalSignal?: AbortSignal): Promise<UserOut> => {
      const epoch = authEpochRef.current;
      const token = getStoredToken();
      if (!token) {
        throw makeStaleSessionError();
      }
      const controller = new AbortController();
      const onExternalAbort = () => controller.abort();
      externalSignal?.addEventListener("abort", onExternalAbort, { once: true });
      const release = trackController(controller);
      try {
        const me = await getMeApi(controller.signal);
        if (epoch !== authEpochRef.current || controller.signal.aborted) {
          throw makeStaleSessionError();
        }
        setUser(me);
        setStatus("authenticated");
        return me;
      } catch (err) {
        if (epoch !== authEpochRef.current || isAbortError(err)) {
          throw makeStaleSessionError();
        }
        throw err;
      } finally {
        externalSignal?.removeEventListener("abort", onExternalAbort);
        release();
      }
    },
    [trackController],
  );

  const updateProfile = useCallback(
    async (payload: ProfileUpdateRequest): Promise<UserOut> => {
      const epoch = authEpochRef.current;
      const token = getStoredToken();
      if (!token) {
        throw makeStaleSessionError();
      }
      const controller = new AbortController();
      const release = trackController(controller);
      try {
        const updated = await patchMeApi(payload, controller.signal);
        if (epoch !== authEpochRef.current || controller.signal.aborted) {
          throw makeStaleSessionError();
        }
        setUser(updated);
        setStatus("authenticated");
        return updated;
      } catch (err) {
        if (epoch !== authEpochRef.current || isAbortError(err)) {
          throw makeStaleSessionError();
        }
        throw err;
      } finally {
        release();
      }
    },
    [trackController],
  );

  const clearSessionNotice = useCallback(() => setSessionNotice(null), []);

  const value = useMemo<AuthContextValue>(
    () => ({
      status,
      user,
      sessionNotice,
      clearSessionNotice,
      login,
      register,
      logout,
      refreshProfile,
      updateProfile,
    }),
    [
      status,
      user,
      sessionNotice,
      clearSessionNotice,
      login,
      register,
      logout,
      refreshProfile,
      updateProfile,
    ],
  );

  return <AuthContext.Provider value={value}>{children}</AuthContext.Provider>;
}

export function useAuth(): AuthContextValue {
  const ctx = useContext(AuthContext);
  if (!ctx) {
    throw new Error("useAuth must be used inside AuthProvider.");
  }
  return ctx;
}
