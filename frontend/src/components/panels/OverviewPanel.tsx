import {
  Area,
  AreaChart,
  Bar,
  BarChart,
  CartesianGrid,
  ResponsiveContainer,
  Tooltip,
  XAxis,
  YAxis,
} from "recharts";
import {
  Activity,
  Cpu,
  Database,
  HardDrive,
  ListChecks,
  MemoryStick,
  ShieldCheck,
} from "lucide-react";
import { VoiceOrb } from "@/components/VoiceOrb";
import { Badge, Button, EmptyState, MetricTile, Panel, PanelHeader } from "@/components/ui/Primitives";
import { useJarvisStore } from "@/store/useJarvisStore";

function formatUptime(sec: number): string {
  const h = Math.floor(sec / 3600);
  const m = Math.floor((sec % 3600) / 60);
  return h > 0 ? `${h}h ${m}m` : `${m}m ${Math.floor(sec % 60)}s`;
}

export function OverviewPanel() {
  const {
    detailedHealth,
    telemetry,
    telemetryHistory,
    providers,
    providerUsage,
    tasks,
    approvals,
    setActiveModule,
  } = useJarvisStore();

  const healthyProviders = providers.filter((p) => p.configured && p.healthy).length;
  const configuredProviders = providers.filter((p) => p.configured).length;
  const activeTasks = tasks.filter((t) =>
    ["QUEUED", "PLANNING", "EXECUTING", "VERIFYING", "AWAITING_APPROVAL"].includes(t.status)
  );
  const pendingApprovals = approvals.filter((a) => a.status === "pending");

  const taskStatusCounts = [
    { name: "Active", count: activeTasks.length },
    { name: "Completed", count: tasks.filter((t) => t.status === "COMPLETED").length },
    { name: "Failed", count: tasks.filter((t) => t.status === "FAILED").length },
    { name: "Interrupted", count: tasks.filter((t) => t.status === "INTERRUPTED").length },
  ];

  const usageRows = (providerUsage?.breakdown ?? []).slice(0, 6).map((row) => ({
    label: `${row.provider}/${row.model.split("/").pop()?.slice(0, 14) ?? row.model}`,
    tokens: row.total_tokens,
    requests: row.total_requests,
  }));

  return (
    <div className="space-y-5">
      {/* Top KPI Grid — Strictly live backend telemetry */}
      <div className="grid grid-cols-1 gap-4 sm:grid-cols-2 xl:grid-cols-4">
        <MetricTile
          label="CPU Utilization"
          value={telemetry ? `${telemetry.cpu_percent.toFixed(1)}%` : "—"}
          hint={
            telemetry
              ? `${telemetry.cpu_count_logical} logical cores • ${telemetry.platform}`
              : "Awaiting telemetry"
          }
          accent="cyan"
          icon={<Cpu className="h-4 w-4" />}
        />
        <MetricTile
          label="System Memory"
          value={telemetry ? `${telemetry.memory_percent.toFixed(1)}%` : "—"}
          hint={
            telemetry
              ? `${Math.round(telemetry.memory_available_mb)} MB free • RSS ${telemetry.process_rss_mb.toFixed(1)} MB`
              : "Awaiting telemetry"
          }
          accent={telemetry && telemetry.memory_percent > 85 ? "amber" : "emerald"}
          icon={<MemoryStick className="h-4 w-4" />}
        />
        <MetricTile
          label="Storage Capacity"
          value={telemetry ? `${telemetry.disk_percent.toFixed(1)}%` : "—"}
          hint={
            telemetry
              ? `${telemetry.disk_free_gb.toFixed(1)} GB free / ${telemetry.disk_total_gb.toFixed(1)} GB`
              : "Awaiting telemetry"
          }
          accent={telemetry && telemetry.disk_percent > 90 ? "rose" : "cyan"}
          icon={<HardDrive className="h-4 w-4" />}
        />
        <MetricTile
          label="Cloud AI & Uptime"
          value={telemetry ? formatUptime(telemetry.process_uptime_seconds) : "—"}
          hint={`${healthyProviders}/${configuredProviders} providers healthy • ${providerUsage?.total_requests ?? 0} calls`}
          accent={configuredProviders > 0 && healthyProviders === 0 ? "amber" : "emerald"}
          icon={<Activity className="h-4 w-4" />}
        />
      </div>

      {/* Hero Row: Central Voice Orb + Live Resource Telemetry Chart */}
      <div className="grid grid-cols-1 gap-5 xl:grid-cols-12">
        <div className="xl:col-span-5">
          <VoiceOrb />
        </div>

        <Panel className="flex flex-col justify-between xl:col-span-7">
          <PanelHeader
            title="Live System Telemetry"
            subtitle={
              telemetry
                ? `Host ${telemetry.hostname} • PID ${telemetry.process_pid} • Python ${telemetry.python_version}`
                : "Streaming real host CPU & memory utilization"
            }
            icon={<Activity className="h-4 w-4" />}
            action={
              <Badge variant={detailedHealth?.checks.database.healthy ? "emerald" : "rose"}>
                <Database className="h-3 w-3" />
                SQLite {detailedHealth?.checks.database.healthy ? "HEALTHY" : "CHECK"}
              </Badge>
            }
          />
          <div className="p-5">
            {telemetryHistory.length > 0 ? (
              <div className="h-56 w-full">
                <ResponsiveContainer width="100%" height="100%">
                  <AreaChart data={telemetryHistory} margin={{ top: 8, right: 8, left: -20, bottom: 0 }}>
                    <CartesianGrid strokeDasharray="3 3" stroke="rgba(148,163,184,0.12)" />
                    <XAxis
                      dataKey="time"
                      tick={{ fill: "#64748b", fontSize: 10 }}
                      axisLine={false}
                      tickLine={false}
                    />
                    <YAxis
                      domain={[0, 100]}
                      tick={{ fill: "#64748b", fontSize: 10 }}
                      axisLine={false}
                      tickLine={false}
                    />
                    <Tooltip
                      contentStyle={{
                        backgroundColor: "#0a111e",
                        borderColor: "rgba(34,211,238,0.3)",
                        borderRadius: "8px",
                        fontSize: "12px",
                      }}
                    />
                    <Area
                      type="monotone"
                      dataKey="cpu_percent"
                      name="CPU %"
                      stroke="#22d3ee"
                      fill="rgba(34,211,238,0.16)"
                      strokeWidth={2}
                      isAnimationActive={false}
                    />
                    <Area
                      type="monotone"
                      dataKey="memory_percent"
                      name="RAM %"
                      stroke="#10b981"
                      fill="rgba(16,185,129,0.12)"
                      strokeWidth={2}
                      isAnimationActive={false}
                    />
                  </AreaChart>
                </ResponsiveContainer>
              </div>
            ) : (
              <EmptyState
                title="Collecting telemetry samples"
                description="Live CPU and memory points appear as soon as the backend responds."
              />
            )}

            <div className="mt-4 grid grid-cols-2 gap-3 border-t border-slate-800/80 pt-3 sm:grid-cols-4">
              {taskStatusCounts.map((s) => (
                <div key={s.name} className="rounded-lg bg-[#070b12]/80 px-3 py-2">
                  <div className="text-[10px] tracking-wider text-slate-500 uppercase">{s.name} Tasks</div>
                  <div className="mt-0.5 font-mono text-base font-semibold text-slate-200 tabular-nums">
                    {s.count}
                  </div>
                </div>
              ))}
            </div>
          </div>
        </Panel>
      </div>

      {/* Bottom Row: Provider Usage Chart + Security & Action Queues */}
      <div className="grid grid-cols-1 gap-5 lg:grid-cols-12">
        <Panel className="lg:col-span-6">
          <PanelHeader
            title="Cloud AI Token Usage"
            subtitle={`Total ${providerUsage?.total_tokens.toLocaleString() ?? 0} tokens across ${providerUsage?.total_requests ?? 0} requests`}
            icon={<Cpu className="h-4 w-4" />}
            action={
              <Button size="sm" variant="ghost" onClick={() => setActiveModule("providers")}>
                Manage
              </Button>
            }
          />
          <div className="p-5">
            {usageRows.length > 0 ? (
              <div className="h-52 w-full">
                <ResponsiveContainer width="100%" height="100%">
                  <BarChart data={usageRows} margin={{ top: 8, right: 8, left: -10, bottom: 0 }}>
                    <CartesianGrid strokeDasharray="3 3" stroke="rgba(148,163,184,0.12)" />
                    <XAxis dataKey="label" tick={{ fill: "#64748b", fontSize: 10 }} axisLine={false} />
                    <YAxis tick={{ fill: "#64748b", fontSize: 10 }} axisLine={false} />
                    <Tooltip
                      contentStyle={{
                        backgroundColor: "#0a111e",
                        borderColor: "rgba(34,211,238,0.3)",
                        borderRadius: "8px",
                        fontSize: "12px",
                      }}
                    />
                    <Bar dataKey="tokens" name="Total Tokens" fill="#22d3ee" radius={[4, 4, 0, 0]} />
                  </BarChart>
                </ResponsiveContainer>
              </div>
            ) : (
              <EmptyState
                title="No cloud AI usage recorded yet"
                description="Send a message in Conversation or run a planned task to populate real token counts."
              />
            )}
          </div>
        </Panel>

        <Panel className="lg:col-span-6">
          <PanelHeader
            title="Command Readiness & Security"
            subtitle="Central permission engine & pending owner decisions"
            icon={<ShieldCheck className="h-4 w-4" />}
            action={
              <Button size="sm" variant="ghost" onClick={() => setActiveModule("approvals")}>
                Approvals ({pendingApprovals.length})
              </Button>
            }
          />
          <div className="space-y-4 p-5">
            <div className="flex flex-wrap gap-2">
              <Badge variant={detailedHealth?.policy.standard_user_execution ? "emerald" : "rose"}>
                Standard User: {detailedHealth?.policy.standard_user_execution ? "Yes" : "Elevated!"}
              </Badge>
              <Badge variant="cyan">
                Cloud Only (Ollama Blocked): {detailedHealth?.policy.cloud_only_reasoning ? "Enforced" : "No"}
              </Badge>
              <Badge variant={detailedHealth?.policy.sensitive_egress_blocked ? "emerald" : "amber"}>
                Egress Guard: {detailedHealth?.policy.sensitive_egress_blocked ? "Active" : "Relaxed"}
              </Badge>
              <Badge variant="slate">
                Tools: {detailedHealth?.checks.tools_registered ?? 0}
              </Badge>
            </div>

            <div>
              <div className="mb-2 flex items-center justify-between text-xs font-medium text-slate-300">
                <span className="flex items-center gap-1.5">
                  <ListChecks className="h-3.5 w-3.5 text-cyan-400" />
                  Recent Active / Interrupted Tasks
                </span>
                <button
                  type="button"
                  onClick={() => setActiveModule("tasks")}
                  className="text-cyan-400 hover:underline cursor-pointer"
                >
                  Open Timeline
                </button>
              </div>
              {tasks.slice(0, 4).length > 0 ? (
                <div className="space-y-2">
                  {tasks.slice(0, 4).map((t) => (
                    <div
                      key={t.id}
                      className="flex items-center justify-between gap-2 rounded-lg border border-slate-800/80 bg-[#070b12]/80 px-3 py-2 text-xs"
                    >
                      <span className="truncate text-slate-200">{t.goal}</span>
                      <Badge
                        variant={
                          t.status === "COMPLETED"
                            ? "emerald"
                            : t.status === "FAILED" || t.status === "INTERRUPTED"
                              ? "rose"
                              : t.status === "AWAITING_APPROVAL"
                                ? "amber"
                                : "cyan"
                        }
                      >
                        {t.status}
                      </Badge>
                    </div>
                  ))}
                </div>
              ) : (
                <p className="text-xs text-slate-500">No tasks recorded yet.</p>
              )}
            </div>
          </div>
        </Panel>
      </div>
    </div>
  );
}
