import { useState } from "react";
import { Check, ShieldAlert, X } from "lucide-react";
import { ApiError, jarvisApi } from "@/lib/api";
import { Badge, Button, EmptyState, Panel, PanelHeader } from "@/components/ui/Primitives";
import { useJarvisStore } from "@/store/useJarvisStore";
import type { ApprovalStatus } from "@/types/jarvis";

function approvalVariant(status: ApprovalStatus): "amber" | "emerald" | "rose" | "slate" {
  if (status === "pending") return "amber";
  if (status === "approved") return "emerald";
  if (status === "denied") return "rose";
  return "slate";
}

export function ApprovalsPanel() {
  const { approvals, refreshApprovals, refreshTasks } = useJarvisStore();
  const [filter, setFilter] = useState<"all" | ApprovalStatus>("pending");
  const [note, setNote] = useState("");
  const [busyId, setBusyId] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);

  const visible = filter === "all" ? approvals : approvals.filter((a) => a.status === filter);

  const decide = async (approvalId: string, approve: boolean) => {
    setBusyId(approvalId);
    setError(null);
    try {
      await jarvisApi.decideApproval(approvalId, approve, note.trim());
      setNote("");
      await Promise.all([refreshApprovals(), refreshTasks()]);
    } catch (err) {
      setError(err instanceof ApiError ? err.detail : "Approval decision failed.");
    } finally {
      setBusyId(null);
    }
  };

  return (
    <Panel>
      <PanelHeader
        title="Level-3 Approval Centre"
        subtitle="Explicit human confirmation bound to exact task, action hash, nonce & expiry"
        icon={<ShieldAlert className="h-4 w-4" />}
        action={
          <div className="flex flex-wrap items-center gap-1.5">
            {(["pending", "approved", "denied", "expired", "all"] as const).map((tab) => (
              <Button
                key={tab}
                size="sm"
                variant={filter === tab ? "primary" : "ghost"}
                onClick={() => setFilter(tab)}
              >
                {tab.toUpperCase()}
              </Button>
            ))}
          </div>
        }
      />

      <div className="space-y-4 p-5">
        {error && (
          <div className="rounded-lg border border-rose-500/40 bg-rose-950/35 px-3 py-2 text-xs text-rose-200">
            {error}
          </div>
        )}

        <div className="flex items-center gap-2">
          <input
            type="text"
            value={note}
            onChange={(e) => setNote(e.target.value)}
            placeholder="Optional audit decision note..."
            className="w-full max-w-md rounded-lg border border-slate-700 bg-[#070b12] px-3 py-1.5 text-xs text-slate-100 focus:border-cyan-400 focus:outline-none"
          />
          <Button size="sm" variant="ghost" onClick={() => void refreshApprovals()}>
            Refresh
          </Button>
        </div>

        {visible.length === 0 ? (
          <EmptyState
            title={`No ${filter === "all" ? "" : filter} approvals`}
            description="Sensitive Level-3 actions paused by the Permission Engine will appear here with exact arguments and cryptographic bindings."
            icon={<ShieldAlert className="h-7 w-7" />}
          />
        ) : (
          <div className="space-y-3">
            {visible.map((rec) => (
              <div
                key={rec.id}
                className="rounded-xl border border-slate-800/80 bg-[#070b12]/90 p-4"
              >
                <div className="flex flex-wrap items-start justify-between gap-3">
                  <div>
                    <div className="flex flex-wrap items-center gap-2">
                      <span className="font-mono text-xs font-semibold text-cyan-300">
                        {rec.tool_name}
                      </span>
                      <Badge variant={approvalVariant(rec.status)}>{rec.status.toUpperCase()}</Badge>
                      <Badge variant={rec.risk_level === "critical" || rec.risk_level === "high" ? "rose" : "amber"}>
                        RISK: {rec.risk_level.toUpperCase()}
                      </Badge>
                    </div>
                    <p className="mt-1 text-xs text-slate-200">{rec.reason}</p>
                  </div>

                  {rec.status === "pending" && (
                    <div className="flex items-center gap-2">
                      <Button
                        size="sm"
                        variant="success"
                        disabled={busyId === rec.id}
                        onClick={() => void decide(rec.id, true)}
                        data-testid={`approve-btn-${rec.id}`}
                      >
                        <Check className="h-3.5 w-3.5" />
                        Approve
                      </Button>
                      <Button
                        size="sm"
                        variant="danger"
                        disabled={busyId === rec.id}
                        onClick={() => void decide(rec.id, false)}
                        data-testid={`deny-btn-${rec.id}`}
                      >
                        <X className="h-3.5 w-3.5" />
                        Deny
                      </Button>
                    </div>
                  )}
                </div>

                <pre className="mt-2.5 max-h-32 overflow-auto rounded-lg border border-slate-800/80 bg-[#0a101b] p-2.5 font-mono text-[11px] text-slate-300">
                  {JSON.stringify(rec.arguments, null, 2)}
                </pre>

                <div className="mt-2 flex flex-wrap gap-3 font-mono text-[10px] text-slate-500">
                  <span>ID: {rec.id}</span>
                  <span>By: {rec.requested_by}</span>
                  {rec.task_id && <span>Task: {rec.task_id}</span>}
                  {rec.action_hash && <span>Hash: {rec.action_hash.slice(0, 14)}...</span>}
                  <span>Expires: {new Date(rec.expires_at).toLocaleString()}</span>
                </div>
              </div>
            ))}
          </div>
        )}
      </div>
    </Panel>
  );
}
