import { useState, type FormEvent } from "react";
import { KeyRound, Lock, ShieldCheck } from "lucide-react";
import { Button, ErrorBanner, Panel } from "@/components/ui/Primitives";
import { useJarvisStore } from "@/store/useJarvisStore";

export function LoginGate() {
  const [token, setToken] = useState("");
  const { session, authLoading, authError, login } = useJarvisStore();

  const onSubmit = async (e: FormEvent) => {
    e.preventDefault();
    if (!token.trim()) return;
    await login(token.trim());
  };

  return (
    <div className="grid-backdrop flex min-h-screen items-center justify-center bg-[#070b12] px-4 py-12">
      <Panel className="w-full max-w-md border-cyan-500/25 bg-[#0b1322] p-7">
        <div className="mb-6 flex items-center gap-3">
          <div className="flex h-11 w-11 items-center justify-center rounded-xl border border-cyan-500/40 bg-cyan-500/10 text-cyan-300">
            <ShieldCheck className="h-5 w-5" />
          </div>
          <div>
            <h1 className="text-base font-semibold tracking-wider text-slate-100 uppercase">
              JARVIS Command Centre
            </h1>
            <p className="text-xs text-slate-400">
              {session?.remote
                ? "Tailscale Private Session — Application Auth Required"
                : "Authenticated Local Control Session"}
            </p>
          </div>
        </div>

        {session?.tailscale_user && (
          <div className="mb-4 rounded-lg border border-slate-800 bg-slate-900/70 px-3.5 py-2 text-xs text-slate-300">
            Tailscale Identity: <span className="font-mono text-cyan-300">{session.tailscale_user}</span>
          </div>
        )}

        {!session?.token_configured && (
          <div className="mb-4 rounded-lg border border-amber-500/30 bg-amber-950/30 px-3.5 py-2.5 text-xs text-amber-200">
            <code>JARVIS_API_TOKEN</code> is not configured on the host. Remote dashboard login
            remains locked until configured via Windows Credential Manager or <code>.env</code>.
          </div>
        )}

        {authError && (
          <div className="mb-4">
            <ErrorBanner message={authError} />
          </div>
        )}

        <form onSubmit={onSubmit} className="space-y-4">
          <div>
            <label
              htmlFor="jarvis-token-input"
              className="mb-1.5 flex items-center gap-1.5 text-xs font-medium text-slate-300"
            >
              <KeyRound className="h-3.5 w-3.5 text-cyan-400" />
              Application API Token
            </label>
            <input
              id="jarvis-token-input"
              type="password"
              autoComplete="current-password"
              placeholder="Enter JARVIS_API_TOKEN..."
              value={token}
              onChange={(e) => setToken(e.target.value)}
              disabled={authLoading}
              className="w-full rounded-lg border border-slate-700 bg-[#070b12] px-3.5 py-2.5 font-mono text-sm text-slate-100 placeholder:text-slate-600 focus:border-cyan-400 focus:outline-none"
            />
          </div>

          <Button
            type="submit"
            variant="primary"
            className="w-full py-2.5"
            disabled={authLoading || !token.trim()}
          >
            <Lock className="h-4 w-4" />
            {authLoading ? "Verifying Session..." : "Authenticate Command Session"}
          </Button>
        </form>

        <p className="mt-5 text-[11px] leading-relaxed text-slate-500">
          Sessions issue an HTTP-only signed cookie (`jarvis_session`) with automatic lockout
          after repeated failures. Internal credentials are never returned to the browser.
        </p>
      </Panel>
    </div>
  );
}
