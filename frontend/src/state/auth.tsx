/**
 * Who is signed in. On start, a stored token is checked with GET /auth/me; any later
 * 401 from the API clears the session and returns the user to the login screen.
 */
import { useQueryClient } from "@tanstack/react-query";
import { createContext, useCallback, useContext, useEffect, useMemo, useState } from "react";
import type { ReactNode } from "react";

import { fetchMe, getToken, login, onUnauthorized, setToken, signup } from "../api/client";
import type { User } from "../api/types";
import { clearStoredChats } from "./useAsk";

type Status = "checking" | "signed-in" | "signed-out";

interface AuthState {
  status: Status;
  user: User | null;
  /** True when the session ended because the server rejected the token. */
  expired: boolean;
  signIn: (email: string, password: string) => Promise<void>;
  signUp: (email: string, password: string) => Promise<void>;
  signOut: () => void;
}

const AuthContext = createContext<AuthState | null>(null);

export function AuthProvider({ children }: { children: ReactNode }) {
  const queryClient = useQueryClient();
  const [user, setUser] = useState<User | null>(null);
  const [status, setStatus] = useState<Status>(getToken() ? "checking" : "signed-out");
  const [expired, setExpired] = useState(false);

  const endSession = useCallback(() => {
    setToken(null);
    setUser(null);
    setStatus("signed-out");
    queryClient.clear(); // never show one user's documents to the next
    clearStoredChats(); // ...or their conversation
  }, [queryClient]);

  useEffect(() => {
    onUnauthorized(() => {
      setExpired(true);
      endSession();
    });
    return () => onUnauthorized(null);
  }, [endSession]);

  useEffect(() => {
    if (!getToken()) return;
    let cancelled = false;
    fetchMe()
      .then((me) => {
        if (cancelled) return;
        setUser(me);
        setStatus("signed-in");
      })
      .catch(() => {
        if (!cancelled) endSession();
      });
    return () => {
      cancelled = true;
    };
  }, [endSession]);

  const value = useMemo<AuthState>(() => {
    const start = async (call: Promise<{ access_token: string; user: User }>) => {
      const result = await call;
      setToken(result.access_token);
      setUser(result.user);
      setExpired(false);
      setStatus("signed-in");
    };
    return {
      status,
      user,
      expired,
      signIn: (email, password) => start(login(email, password)),
      signUp: (email, password) => start(signup(email, password)),
      signOut: endSession,
    };
  }, [status, user, expired, endSession]);

  return <AuthContext.Provider value={value}>{children}</AuthContext.Provider>;
}

export function useAuth(): AuthState {
  const value = useContext(AuthContext);
  if (!value) throw new Error("useAuth must be used inside AuthProvider");
  return value;
}
