import { useEffect, useState } from "react";
import { AlertCircle, Eye, EyeOff, Lock, Sparkles, Terminal } from "lucide-react";
import { ApiError, api, formatCountdown } from "../api/client";
import type { AuthResponse } from "../api/types";

export function LoginPage({
  onAuthenticated,
}: {
  onAuthenticated: (auth: AuthResponse) => void;
}) {
  const [password, setPassword] = useState("");
  const [showPassword, setShowPassword] = useState(false);
  const [submitting, setSubmitting] = useState(false);
  const [errorMsg, setErrorMsg] = useState<string | null>(null);
  const [lockoutSec, setLockoutSec] = useState(0);
  const [needsSetup, setNeedsSetup] = useState(false);

  useEffect(() => {
    if (lockoutSec <= 0) return;
    const timer = window.setInterval(() => {
      setLockoutSec((prev) => (prev > 1 ? prev - 1 : 0));
    }, 1000);
    return () => window.clearInterval(timer);
  }, [lockoutSec]);

  const handleSubmit = async (evt: React.FormEvent) => {
    evt.preventDefault();
    if (!password || lockoutSec > 0) return;
    setSubmitting(true);
    setErrorMsg(null);
    setNeedsSetup(false);
    try {
      const auth = await api.login(password);
      setPassword("");
      onAuthenticated(auth);
    } catch (err) {
      if (err instanceof ApiError) {
        if (err.status === 429) {
          setLockoutSec(err.retryAfterSec ?? 900);
          setErrorMsg(err.detail);
        } else if (err.status === 503) {
          setNeedsSetup(true);
          setErrorMsg(err.detail);
        } else {
          setErrorMsg(err.detail || "Invalid password.");
        }
      } else {
        setErrorMsg("Unable to reach server. Check your connection.");
      }
    } finally {
      setSubmitting(false);
    }
  };

  return (
    <div className="flex min-h-screen items-center justify-center bg-[#0B0D10] px-4 py-10">
      <div className="w-full max-w-sm rounded-2xl border border-[#242A36] bg-[#13161C] p-6 shadow-2xl">
        <div className="flex flex-col items-center text-center">
          <div className="flex h-11 w-11 items-center justify-center rounded-2xl bg-indigo-600/20 text-indigo-400 ring-1 ring-indigo-500/35">
            <Sparkles className="h-5 w-5" />
          </div>
          <h1 className="mt-4 text-lg font-semibold tracking-tight text-zinc-100">
            FlowRelay Studio
          </h1>
          <p className="mt-1 text-xs text-zinc-400">
            Enter your Studio password or PIN to continue
          </p>
        </div>

        <form onSubmit={handleSubmit} className="mt-6 space-y-4">
          <label className="block">
            <span className="sr-only">Password</span>
            <div className="relative">
              <Lock className="pointer-events-none absolute top-1/2 left-3.5 h-4 w-4 -translate-y-1/2 text-zinc-500" />
              <input
                type={showPassword ? "text" : "password"}
                autoFocus
                autoComplete="current-password"
                placeholder="Password / PIN"
                value={password}
                onChange={(e) => setPassword(e.target.value)}
                disabled={submitting || lockoutSec > 0}
                className="min-h-[44px] w-full rounded-xl border border-[#242A36] bg-[#0F1217] pr-11 pl-10 text-sm text-zinc-100 placeholder:text-zinc-500 focus:border-indigo-500 focus:outline-none disabled:opacity-50"
              />
              <button
                type="button"
                aria-label={showPassword ? "Hide password" : "Show password"}
                onClick={() => setShowPassword((v) => !v)}
                className="absolute top-1/2 right-2.5 -translate-y-1/2 rounded-lg p-1.5 text-zinc-500 transition hover:text-zinc-200"
              >
                {showPassword ? (
                  <EyeOff className="h-4 w-4" />
                ) : (
                  <Eye className="h-4 w-4" />
                )}
              </button>
            </div>
          </label>

          {lockoutSec > 0 && (
            <div
              role="alert"
              className="flex items-start gap-2 rounded-xl border border-amber-500/30 bg-amber-500/10 px-3 py-2.5 text-xs text-amber-200"
            >
              <AlertCircle className="mt-0.5 h-4 w-4 shrink-0" />
              <span className="tabular-nums">
                Too many attempts. Try again in {formatCountdown(lockoutSec)}.
              </span>
            </div>
          )}

          {errorMsg && lockoutSec === 0 && !needsSetup && (
            <div
              role="alert"
              className="flex items-start gap-2 rounded-xl border border-rose-500/30 bg-rose-500/10 px-3 py-2.5 text-xs text-rose-200"
            >
              <AlertCircle className="mt-0.5 h-4 w-4 shrink-0" />
              <span>{errorMsg}</span>
            </div>
          )}

          {needsSetup && (
            <div
              role="alert"
              className="space-y-2 rounded-xl border border-amber-500/30 bg-amber-500/10 p-3 text-xs text-amber-200"
            >
              <div className="flex items-center gap-1.5 font-semibold">
                <Terminal className="h-3.5 w-3.5" />
                Studio password not configured
              </div>
              <p className="text-amber-100/80">
                Run this command in your repo root and paste the generated hash
                into <code>.env</code>:
              </p>
              <code className="block overflow-x-auto rounded-lg bg-black/40 px-2.5 py-2 font-mono text-[11px] text-amber-100">
                flowrelay/venv/Scripts/python.exe -m flowrelay.scripts.set_ui_password
              </code>
            </div>
          )}

          <button
            type="submit"
            disabled={submitting || !password || lockoutSec > 0}
            className="min-h-[44px] w-full rounded-xl bg-indigo-600 text-sm font-semibold text-white transition hover:bg-indigo-500 disabled:opacity-50"
          >
            {submitting ? "Signing in..." : "Sign In"}
          </button>
        </form>
      </div>
    </div>
  );
}
