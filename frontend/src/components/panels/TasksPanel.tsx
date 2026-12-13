import { useState, type FormEvent } from "react";
import { CheckCircle2, Clock, ListChecks, Play, Plus, ShieldAlert, XCircle } from "lucide-react";
import { ApiError, jarvisApi } from "@/lib/api";
import { Badge, Button, EmptyState, Panel, PanelHeader } from "@/components/ui/Primitives";
import { useJarvisStore } from "@/store/useJarvisStore";
import type { StepStatus, TaskStatus } from "@/types/jarvis";

function taskBadgeVariant(status: TaskStatus): "cyan" | "emerald" | "amber" | "rose" | "slate" {
  if (status === "COMPLETED") return "emerald";
  if (status === "FAILED" || status === "INTERRUPTED") return "rose";
  if (status === "AWAITING_APPROVAL") return "amber";
  if (status === "CANCELLED") return "slate";
  return "cyan";
}

function stepBadgeVariant(status: StepStatus): "cyan" | "emerald" | "amber" | "rose" | "slate" {
  if (status === "COMPLETED") return "emerald";
  if (status === "FAILED" || status === "INTERRUPTED") return "rose";
  if (status === "AWAITING_APPROVAL") return "amber";
  if (status === "EXECUTING") return "cyan";
  return "slate";
}

export function TasksPanel() {
  const { tasks, refreshTasks, setActiveModule } = useJarvisStore();
  const [goal, setGoal] = useState("");
  const [selectedTaskId, setSelectedTaskId] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const selectedTask = tasks.find((t) => t.id === selectedTaskId) ?? tasks[0] ?? null;

  const handleCreateAndExecute = async (e: FormEvent) => {
    e.preventDefault();
    if (!goal.trim()) return;
    setBusy(true);
    setError(null);
    try {
      const created = await jarvisApi.createTask({ goal: goal.trim(), session_id: "dashboard", use_ai: true });
      setSelectedTaskId(created.id);
      setGoal("");
      await jarvisApi.executeTask(created.id);
      await refreshTasks();
    } catch (err) {
      setError(err instanceof ApiError ? err.detail : "Task creation failed.");
    } finally {
      setBusy(false);
    }
  };

  const handleExecute = async (taskId: string, allowExternalRetry = false) => {
    setBusy(true);
    setError(null);
    try {
      await jarvisApi.executeTask(taskId, { allow_external_retry: allowExternalRetry });
      await refreshTasks();
    } catch (err) {
      setError(err instanceof ApiError ? err.detail : "Task execution failed.");
    } finally {
      setBusy(false);
    }
  };

  const handleCancel = async (taskId: string) => {
    setBusy(true);
    setError(null);
    try {
      await jarvisApi.cancelTask(taskId);
      await refreshTasks();
    } catch (err) {
      setError(err instanceof ApiError ? err.detail : "Task cancellation failed.");
    } finally {
      setBusy(false);
    }
  };

  return (
    <div className="space-y-5">
      <Panel>
        <PanelHeader
          title="Dispatch New Multi-Step Task"
          subtitle="Persistent 9-state planner with verification gates & interruption safety"
          icon={<ListChecks className="h-4 w-4" />}
        />
        <form onSubmit={handleCreateAndExecute} className="flex flex-col gap-3 p-5 sm:flex-row">
          <input
            type="text"
            value={goal}
            onChange={(e) => setGoal(e.target.value)}
            placeholder="Describe goal (e.g. Inspect CPU telemetry & verify workspace tests)..."
            className="flex-1 rounded-lg border border-slate-700 bg-[#070b12] px-3.5 py-2 text-sm text-slate-100 placeholder:text-slate-500 focus:border-cyan-400 focus:outline-none"
          />
          <Button type="submit" variant="primary" disabled={busy || !goal.trim()}>
            <Plus className="h-4 w-4" />
            Plan & Execute
          </Button>
        </form>
        {error && (
          <div className="mx-5 mb-4 rounded-lg border border-rose-500/40 bg-rose-950/35 px-3 py-2 text-xs text-rose-200">
            {error}
          </div>
        )}
      </Panel>

      <div className="grid grid-cols-1 gap-5 lg:grid-cols-12">
        {/* Task List */}
        <Panel className="lg:col-span-5">
          <PanelHeader
            title="Execution Queue"
            subtitle={`${tasks.length} tracked task(s)`}
            action={
              <Button size="sm" variant="ghost" onClick={() => void refreshTasks()}>
                Refresh
              </Button>
            }
          />
          <div className="max-h-[34rem] divide-y divide-slate-800/70 overflow-y-auto">
            {tasks.length === 0 ? (
              <div className="p-5">
                <EmptyState
                  title="No tasks yet"
                  description="Create a task above or invoke JARVIS via chat or Telegram."
                />
              </div>
            ) : (
              tasks.map((t) => {
                const active = selectedTask?.id === t.id;
                return (
                  <button
                    key={t.id}
                    type="button"
                    onClick={() => setSelectedTaskId(t.id)}
                    className={`w-full px-4 py-3 text-left transition-colors cursor-pointer ${
                      active ? "bg-cyan-500/10" : "hover:bg-slate-800/40"
                    }`}
                  >
                    <div className="flex items-start justify-between gap-2">
                      <span className="line-clamp-2 text-xs font-medium text-slate-100">{t.goal}</span>
                      <Badge variant={taskBadgeVariant(t.status)}>{t.status}</Badge>
                    </div>
                    <div className="mt-1.5 flex items-center justify-between font-mono text-[10px] text-slate-500">
                      <span>{t.id}</span>
                      <span>
                        {t.steps.filter((s) => s.status === "COMPLETED").length}/{t.steps.length} steps
                      </span>
                    </div>
                  </button>
                );
              })
            )}
          </div>
        </Panel>

        {/* Task Step Timeline Detail */}
        <Panel className="lg:col-span-7">
          <PanelHeader
            title={selectedTask ? `Timeline: ${selectedTask.id}` : "Task Step Timeline"}
            subtitle={selectedTask?.goal || "Select a task to inspect execution stages"}
            action={
              selectedTask && (
                <div className="flex items-center gap-2">
                  {["QUEUED", "INTERRUPTED", "AWAITING_APPROVAL"].includes(selectedTask.status) && (
                    <Button
                      size="sm"
                      variant="primary"
                      disabled={busy}
                      onClick={() => void handleExecute(selectedTask.id, false)}
                    >
                      <Play className="h-3.5 w-3.5" />
                      {selectedTask.status === "INTERRUPTED" ? "Resume Safe" : "Execute"}
                    </Button>
                  )}
                  {!["COMPLETED", "FAILED", "CANCELLED"].includes(selectedTask.status) && (
                    <Button
                      size="sm"
                      variant="danger"
                      disabled={busy}
                      onClick={() => void handleCancel(selectedTask.id)}
                    >
                      <XCircle className="h-3.5 w-3.5" />
                      Cancel
                    </Button>
                  )}
                </div>
              )
            }
          />
          <div className="p-5">
            {!selectedTask ? (
              <EmptyState title="No task selected" description="Select a task from the execution queue." />
            ) : (
              <div className="space-y-4">
                {selectedTask.error && (
                  <div className="rounded-lg border border-rose-500/35 bg-rose-950/35 px-3 py-2 text-xs text-rose-200">
                    {selectedTask.error}
                  </div>
                )}
                {selectedTask.result_summary && (
                  <div className="rounded-lg border border-emerald-500/25 bg-emerald-950/20 px-3 py-2 text-xs text-emerald-200">
                    {selectedTask.result_summary}
                  </div>
                )}

                <ol className="relative space-y-3 border-l border-slate-800 pl-5">
                  {selectedTask.steps.map((step) => (
                    <li key={step.id} className="relative rounded-lg border border-slate-800/80 bg-[#070b12]/90 p-3.5">
                      <span className="absolute -left-[25px] top-4 flex h-3 w-3 items-center justify-center rounded-full border border-cyan-400/60 bg-[#070b12]" />
                      <div className="flex flex-wrap items-center justify-between gap-2">
                        <div className="text-xs font-semibold text-slate-100">
                          {step.step_index + 1}. {step.title}
                        </div>
                        <div className="flex items-center gap-1.5">
                          <Badge variant="slate">{step.side_effect}</Badge>
                          <Badge variant={stepBadgeVariant(step.status)}>{step.status}</Badge>
                        </div>
                      </div>
                      {step.tool_name && (
                        <div className="mt-1 font-mono text-[11px] text-cyan-300">{step.tool_name}</div>
                      )}
                      {step.verification && (
                        <div className="mt-2 flex items-center gap-1.5 text-[11px] text-emerald-300">
                          <CheckCircle2 className="h-3.5 w-3.5" />
                          Verified ({step.verification.method}): {step.verification.evidence}
                        </div>
                      )}
                      {step.approval_id && (
                        <div className="mt-2">
                          <Button
                            size="sm"
                            variant="secondary"
                            onClick={() => setActiveModule("approvals")}
                          >
                            <ShieldAlert className="h-3.5 w-3.5 text-amber-400" />
                            Approval Required: {step.approval_id}
                          </Button>
                        </div>
                      )}
                      {step.error && (
                        <div className="mt-2 font-mono text-[11px] text-rose-300">{step.error}</div>
                      )}
                      <div className="mt-2 flex items-center gap-3 font-mono text-[10px] text-slate-500">
                        <span className="flex items-center gap-1">
                          <Clock className="h-3 w-3" /> Attempts: {step.attempt_count}
                        </span>
                        {step.started_at && <span>Started: {new Date(step.started_at).toLocaleTimeString()}</span>}
                      </div>
                    </li>
                  ))}
                </ol>
              </div>
            )}
          </div>
        </Panel>
      </div>
    </div>
  );
}
