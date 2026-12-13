import { useEffect, useState, type FormEvent } from "react";
import { Activity, Cpu, KeyRound, RefreshCw, ShieldCheck, Trash2 } from "lucide-react";
import { ApiError, jarvisApi } from "@/lib/api";
import { Badge, Button, Panel, PanelHeader } from "@/components/ui/Primitives";
import { useJarvisStore } from "@/store/useJarvisStore";
import type { CredentialsStatusResponse, HermesStatus } from "@/types/jarvis";

export function ProvidersPanel() {
  const { providers, providerUsage, refreshProviders } = useJarvisStore();
  const [modelsCatalog, setModelsCatalog] = useState<Record<string, string[]>>({});
  const [credsStatus, setCredsStatus] = useState<CredentialsStatusResponse | null>(null);
  const [hermes, setHermes] = useState<HermesStatus | null>(null);
  const [probing, setProbing] = useState(false);
  const [target, setTarget] = useState("gemini");
  const [secretInput, setSecretInput] = useState("");
  const [feedback, setFeedback] = useState<string | null>(null);

  const loadExtras = async () => {
    try {
      const [models, creds, hermesSt] = await Promise.all([
        jarvisApi.getProviderModels(),
        jarvisApi.getCredentialsStatus(),
        jarvisApi.getHermesStatus(),
      ]);
      setModelsCatalog(models);
      setCredsStatus(creds);
      setHermes(hermesSt);
    } catch {
      // Errors surfaced gracefully via feedback if explicit action.
    }
  };

  useEffect(() => {
    void loadExtras();
  }, []);

  const handleProbe = async () => {
    setProbing(true);
    setFeedback(null);
    try {
      await jarvisApi.probeProviders();
      await Promise.all([refreshProviders(), loadExtras()]);
      setFeedback("Live provider health probe finished.");
    } catch (err) {
      setFeedback(err instanceof ApiError ? err.detail : "Probe failed.");
    } finally {
      setProbing(false);
    }
  };

  const handleSaveCredential = async (e: FormEvent) => {
    e.preventDefault();
    if (!secretInput.trim()) return;
    setFeedback(null);
    try {
      const res = await jarvisApi.storeCredential(target, secretInput.trim());
      setSecretInput("");
      await Promise.all([loadExtras(), refreshProviders()]);
      setFeedback(`Stored credential for '${res.target}' in ${res.backend}.`);
    } catch (err) {
      setFeedback(err instanceof ApiError ? err.detail : "Failed to store credential.");
    }
  };

  const handleDeleteCredential = async (credTarget: string) => {
    setFeedback(null);
    try {
      await jarvisApi.deleteCredential(credTarget);
      await Promise.all([loadExtras(), refreshProviders()]);
      setFeedback(`Removed stored credential for '${credTarget}'.`);
    } catch (err) {
      setFeedback(err instanceof ApiError ? err.detail : "Failed to delete credential.");
    }
  };

  return (
    <div className="space-y-5">
      <Panel>
        <PanelHeader
          title="Cloud AI Providers & Failover Circuit Breakers"
          subtitle="Approved free-tier cloud providers with exponential backoff & failover"
          icon={<Cpu className="h-4 w-4" />}
          action={
            <Button size="sm" variant="primary" onClick={() => void handleProbe()} disabled={probing}>
              <RefreshCw className={`h-3.5 w-3.5 ${probing ? "animate-spin" : ""}`} />
              Probe All Providers
            </Button>
          }
        />
        <div className="grid grid-cols-1 gap-4 p-5 md:grid-cols-2 xl:grid-cols-3">
          {providers.map((p) => {
            const approved = modelsCatalog[p.name] ?? [];
            return (
              <div
                key={p.name}
                className="rounded-xl border border-slate-800/80 bg-[#070b12]/90 p-4"
              >
                <div className="flex items-center justify-between gap-2">
                  <span className="font-mono text-sm font-semibold text-slate-100 uppercase">
                    {p.name}
                  </span>
                  <Badge variant={p.configured ? (p.healthy ? "emerald" : "rose") : "slate"}>
                    {!p.configured ? "UNCONFIGURED" : p.healthy ? "HEALTHY" : "DEGRADED"}
                  </Badge>
                </div>

                <div className="mt-3 space-y-1 text-xs text-slate-400">
                  <div>
                    Default Model: <code className="text-cyan-300">{p.default_model}</code>
                  </div>
                  <div>
                    Credential Source: <span className="text-slate-200">{p.credential_source}</span>
                  </div>
                  <div>
                    Failures: <span className="font-mono text-slate-200">{p.consecutive_failures}</span>
                    {" • "}
                    Paid Models: {p.allow_paid_models ? "Enabled" : "Blocked"}
                  </div>
                </div>

                {p.last_error && (
                  <div className="mt-2 rounded border border-rose-500/30 bg-rose-950/30 px-2.5 py-1.5 font-mono text-[11px] text-rose-200">
                    {p.last_error}
                  </div>
                )}

                {approved.length > 0 && (
                  <div className="mt-3 flex flex-wrap gap-1">
                    {approved.slice(0, 4).map((m) => (
                      <Badge key={m} variant="slate">
                        {m}
                      </Badge>
                    ))}
                  </div>
                )}
              </div>
            );
          })}
        </div>
      </Panel>

      <div className="grid grid-cols-1 gap-5 lg:grid-cols-12">
        {/* Usage Table */}
        <Panel className="lg:col-span-7">
          <PanelHeader
            title="Provider & Model Usage Metrics"
            subtitle={`Cumulative tokens: ${providerUsage?.total_tokens.toLocaleString() ?? 0}`}
            icon={<Activity className="h-4 w-4" />}
          />
          <div className="overflow-x-auto p-5">
            <table className="w-full text-left text-xs">
              <thead>
                <tr className="border-b border-slate-800 text-slate-400">
                  <th className="pb-2">Provider / Model</th>
                  <th className="pb-2 text-right">Requests</th>
                  <th className="pb-2 text-right">Failed</th>
                  <th className="pb-2 text-right">429</th>
                  <th className="pb-2 text-right">Tokens</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-slate-800/60 font-mono">
                {(providerUsage?.breakdown ?? []).map((row) => (
                  <tr key={`${row.provider}-${row.model}`}>
                    <td className="py-2 text-slate-200">
                      {row.provider} / <span className="text-cyan-300">{row.model}</span>
                    </td>
                    <td className="py-2 text-right tabular-nums">{row.total_requests}</td>
                    <td className="py-2 text-right text-rose-300 tabular-nums">{row.failed_requests}</td>
                    <td className="py-2 text-right text-amber-300 tabular-nums">
                      {row.rate_limited_requests}
                    </td>
                    <td className="py-2 text-right text-slate-100 tabular-nums">
                      {row.total_tokens.toLocaleString()}
                    </td>
                  </tr>
                ))}
                {(!providerUsage || providerUsage.breakdown.length === 0) && (
                  <tr>
                    <td colSpan={5} className="py-6 text-center text-slate-500">
                      No AI invocation usage logged yet.
                    </td>
                  </tr>
                )}
              </tbody>
            </table>
          </div>
        </Panel>

        {/* Credential Presence & Hermes */}
        <Panel className="lg:col-span-5">
          <PanelHeader
            title="Secure Credential Vault & Hermes"
            subtitle={
              credsStatus
                ? `Backend: ${credsStatus.backend} (write-only; secrets never exposed)`
                : "Write-only credential configuration"
            }
            icon={<KeyRound className="h-4 w-4" />}
          />
          <div className="space-y-4 p-5">
            {feedback && (
              <div className="rounded-lg border border-cyan-500/30 bg-cyan-950/30 px-3 py-2 text-xs text-cyan-200">
                {feedback}
              </div>
            )}

            <div className="space-y-1.5">
              {Object.entries(credsStatus?.credentials ?? {}).map(([key, info]) => (
                <div
                  key={key}
                  className="flex items-center justify-between rounded-lg border border-slate-800 bg-[#070b12]/80 px-3 py-2 text-xs"
                >
                  <div>
                    <span className="font-mono text-slate-200">{key}</span>{" "}
                    <span className="text-slate-500">({info.source})</span>
                  </div>
                  <div className="flex items-center gap-2">
                    <Badge variant={info.configured ? "emerald" : "slate"}>
                      {info.configured ? "CONFIGURED" : "UNSET"}
                    </Badge>
                    {info.configured && (
                      <button
                        type="button"
                        onClick={() => void handleDeleteCredential(key)}
                        className="text-slate-500 hover:text-rose-400 cursor-pointer"
                        title={`Delete stored ${key}`}
                      >
                        <Trash2 className="h-3.5 w-3.5" />
                      </button>
                    )}
                  </div>
                </div>
              ))}
            </div>

            <form onSubmit={handleSaveCredential} className="space-y-2 border-t border-slate-800 pt-3">
              <div className="text-xs font-medium text-slate-300">Update Key (Write-Only)</div>
              <div className="flex gap-2">
                <select
                  value={target}
                  onChange={(e) => setTarget(e.target.value)}
                  className="rounded-lg border border-slate-700 bg-[#070b12] px-2.5 py-2 text-xs text-slate-200"
                >
                  {Object.keys(credsStatus?.credentials ?? { gemini: 1, groq: 1, openrouter: 1 }).map(
                    (k) => (
                      <option key={k} value={k}>
                        {k}
                      </option>
                    )
                  )}
                </select>
                <input
                  type="password"
                  value={secretInput}
                  onChange={(e) => setSecretInput(e.target.value)}
                  placeholder="Paste API key to store..."
                  className="flex-1 rounded-lg border border-slate-700 bg-[#070b12] px-3 py-2 font-mono text-xs text-slate-100"
                />
                <Button type="submit" size="sm" variant="primary" disabled={!secretInput.trim()}>
                  Save
                </Button>
              </div>
            </form>

            {hermes && (
              <div className="rounded-lg border border-slate-800 bg-[#070b12] p-3 text-xs">
                <div className="flex items-center justify-between">
                  <span className="flex items-center gap-1.5 font-medium text-slate-200">
                    <ShieldCheck className="h-3.5 w-3.5 text-cyan-400" />
                    Hermes Execution Adapter
                  </span>
                  <Badge variant={hermes.available ? "emerald" : "slate"}>{hermes.mode}</Badge>
                </div>
                {hermes.detail && <div className="mt-1 text-slate-400">{String(hermes.detail)}</div>}
              </div>
            )}
          </div>
        </Panel>
      </div>
    </div>
  );
}
