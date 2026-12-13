import { useEffect, useState, type FormEvent } from "react";
import { Radio, ScrollText, Search } from "lucide-react";
import { Badge, Button, EmptyState, Panel, PanelHeader } from "@/components/ui/Primitives";
import { useJarvisStore } from "@/store/useJarvisStore";

function severityVariant(sev: string): "rose" | "amber" | "cyan" | "slate" {
  const s = sev.toLowerCase();
  if (s === "error" || s === "critical") return "rose";
  if (s === "warning") return "amber";
  if (s === "info") return "cyan";
  return "slate";
}

export function AuditPanel() {
  const { auditLogs, liveEvents, wsState, refreshAudit } = useJarvisStore();
  const [subsystem, setSubsystem] = useState("");
  const [severity, setSeverity] = useState("");
  const [eventType, setEventType] = useState("");

  useEffect(() => {
    void refreshAudit();
  }, [refreshAudit]);

  const handleFilter = (e: FormEvent) => {
    e.preventDefault();
    void refreshAudit({
      subsystem: subsystem.trim() || undefined,
      severity: severity || undefined,
      event_type: eventType.trim() || undefined,
    });
  };

  return (
    <div className="grid grid-cols-1 gap-5 xl:grid-cols-12">
      {/* Persistent SQLite Audit Log */}
      <Panel className="xl:col-span-7">
        <PanelHeader
          title="Persistent Audit Logs"
          subtitle="Structured security, permission, task & AI audit trail"
          icon={<ScrollText className="h-4 w-4" />}
        />
        <div className="space-y-4 p-5">
          <form onSubmit={handleFilter} className="grid grid-cols-1 gap-2 sm:grid-cols-4">
            <input
              type="text"
              value={subsystem}
              onChange={(e) => setSubsystem(e.target.value)}
              placeholder="Subsystem (e.g. planner)"
              className="rounded-lg border border-slate-700 bg-[#070b12] px-2.5 py-1.5 text-xs"
            />
            <select
              value={severity}
              onChange={(e) => setSeverity(e.target.value)}
              className="rounded-lg border border-slate-700 bg-[#070b12] px-2.5 py-1.5 text-xs"
            >
              <option value="">All Severities</option>
              <option value="info">Info</option>
              <option value="warning">Warning</option>
              <option value="error">Error</option>
            </select>
            <input
              type="text"
              value={eventType}
              onChange={(e) => setEventType(e.target.value)}
              placeholder="Event type..."
              className="rounded-lg border border-slate-700 bg-[#070b12] px-2.5 py-1.5 text-xs"
            />
            <Button type="submit" size="sm" variant="primary">
              <Search className="h-3.5 w-3.5" />
              Filter
            </Button>
          </form>

          <div className="max-h-[34rem] space-y-2 overflow-y-auto">
            {auditLogs.length === 0 ? (
              <EmptyState title="No audit logs found" description="Try relaxing your filters." />
            ) : (
              auditLogs.map((log) => (
                <div
                  key={log.id}
                  className="rounded-lg border border-slate-800/80 bg-[#070b12]/90 p-3 text-xs"
                >
                  <div className="flex flex-wrap items-center justify-between gap-2">
                    <div className="flex items-center gap-1.5">
                      <Badge variant={severityVariant(log.severity)}>{log.severity}</Badge>
                      <Badge variant="slate">{log.subsystem}</Badge>
                      <span className="font-mono text-cyan-300">{log.event_type}</span>
                    </div>
                    <span className="font-mono text-[10px] text-slate-500">
                      {new Date(log.created_at).toLocaleString()}
                    </span>
                  </div>
                  <div className="mt-1 text-slate-200">{log.summary}</div>
                </div>
              ))
            )}
          </div>
        </div>
      </Panel>

      {/* Live WebSocket EventBus Stream */}
      <Panel className="xl:col-span-5">
        <PanelHeader
          title="Live WebSocket EventBus"
          subtitle={`${liveEvents.length} recent wire events`}
          icon={<Radio className="h-4 w-4" />}
          action={
            <Badge variant={wsState === "connected" ? "emerald" : "amber"}>
              {wsState.toUpperCase()}
            </Badge>
          }
        />
        <div className="max-h-[38rem] space-y-2 overflow-y-auto p-5">
          {liveEvents.length === 0 ? (
            <EmptyState
              title="Listening for WebSocket events"
              description="Real-time voice, task, approval, tool, and audit frames stream here live."
            />
          ) : (
            liveEvents.map((ev, idx) => (
              <div
                key={`${ev.timestamp}-${idx}`}
                className="rounded-lg border border-slate-800/80 bg-[#070b12]/80 p-2.5 font-mono text-[11px]"
              >
                <div className="flex items-center justify-between text-cyan-300">
                  <span>{ev.topic}</span>
                  <span className="text-[10px] text-slate-500">{ev.source}</span>
                </div>
                <div className="mt-1 truncate text-slate-400">
                  {JSON.stringify(ev.payload)}
                </div>
              </div>
            ))
          )}
        </div>
      </Panel>
    </div>
  );
}
