/** Sign in and create account (Bonus A). Each account sees only its own documents. */
import { useState } from "react";
import type { FormEvent } from "react";

import { ApiError } from "../api/client";
import { useAuth } from "../state/auth";
import { Button } from "./ui";

export function AuthScreen() {
  const { signIn, signUp, expired } = useAuth();
  const [mode, setMode] = useState<"login" | "signup">("login");
  const [email, setEmail] = useState("");
  const [password, setPassword] = useState("");
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);

  const submit = async (event: FormEvent) => {
    event.preventDefault();
    setError(null);
    setBusy(true);
    try {
      await (mode === "login" ? signIn(email.trim(), password) : signUp(email.trim(), password));
    } catch (err) {
      setError(err instanceof ApiError ? err.message : "Cannot reach the server.");
    } finally {
      setBusy(false);
    }
  };

  return (
    <main className="flex min-h-full items-center justify-center px-4 py-12">
      <div className="w-full max-w-sm">
        <p className="font-serif text-3xl font-semibold leading-tight">Source Desk</p>
        <p className="mt-2 text-muted">
          Ask questions about your documents. Every answer shows the passages it came from.
        </p>

        <form
          onSubmit={submit}
          className="mt-8 rounded-xl border border-rule bg-surface p-6"
          noValidate={false}
        >
          <h1 className="text-lg font-semibold">
            {mode === "login" ? "Sign in" : "Create an account"}
          </h1>
          {expired && mode === "login" && (
            <p className="mt-2 text-sm text-warn-ink">Your session ended. Sign in again.</p>
          )}
          <label className="mt-5 block text-sm font-medium" htmlFor="email">
            Email
          </label>
          <input
            id="email"
            type="email"
            autoComplete="email"
            required
            value={email}
            onChange={(e) => setEmail(e.target.value)}
            className="mt-1 block w-full rounded-md border border-rule bg-paper px-3 py-2 focus:border-accent focus:outline-none"
          />
          <label className="mt-4 block text-sm font-medium" htmlFor="password">
            Password
          </label>
          <input
            id="password"
            type="password"
            autoComplete={mode === "login" ? "current-password" : "new-password"}
            required
            minLength={8}
            maxLength={128}
            value={password}
            onChange={(e) => setPassword(e.target.value)}
            aria-describedby={mode === "signup" ? "password-hint" : undefined}
            className="mt-1 block w-full rounded-md border border-rule bg-paper px-3 py-2 focus:border-accent focus:outline-none"
          />
          {mode === "signup" && (
            <p id="password-hint" className="mt-1 text-xs text-muted">
              At least 8 characters.
            </p>
          )}
          {error && (
            <p role="alert" className="mt-4 rounded-md bg-danger-bg px-3 py-2 text-sm text-danger">
              {error}
            </p>
          )}
          <Button type="submit" variant="primary" className="mt-6 w-full" disabled={busy}>
            {mode === "login" ? "Sign in" : "Create account"}
          </Button>
        </form>

        <p className="mt-4 text-center text-sm text-muted">
          {mode === "login" ? "New here? " : "Already have an account? "}
          <button
            type="button"
            className="font-medium text-accent hover:underline"
            onClick={() => {
              setMode(mode === "login" ? "signup" : "login");
              setError(null);
            }}
          >
            {mode === "login" ? "Create an account" : "Sign in"}
          </button>
        </p>
      </div>
    </main>
  );
}
