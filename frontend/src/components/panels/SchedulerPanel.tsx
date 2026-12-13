import { useEffect, useState, type FormEvent } from "react";
import { CalendarClock, Pause, Play, Plus, Trash2 } from "lucide-react";
import { ApiError, jarvisApi } from "@/lib/api";
import { Badge, Button, EmptyState, Panel, PanelHeader } from "@/components/ui/Primitives";
import { useJarvisStore } from "@/store/useJarvisStore";
import type { JobExecutionRecord } from "@/types/jarvis";

export function SchedulerPanel() {
  const { jobs, refreshJobs } = useJarvisStore();
  const [executions, setExecutions] = useState<JobExecutionRecord[]>([]);
  const [nlCommand, setNlCommand] = useState("");
  const [busy, setBusy] = useState(false);
  const [feedback, setFeedback] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);

  const loadAll = async () => {
    try {
      await refreshJobs();
      setExecutions(await jarvisApi.listRecentJobExecutions(25));
    } catch (err) {
      setError(err instanceof ApiError ? err.detail : "Failed to load scheduler state.");
    }
  };

  useEffect(() => {
    void loadAll();
  }, []);

  const handleScheduleNl = async (e: FormEvent) => {
    e.preventDefault();
    if (!nlCommand.trim()) return;
    setBusy(true);
    setError(null);
    setFeedback(null);
    try {
      const res = await jarvisApi.interpretSchedule(nlCommand.trim(), true);
      setNlCommand("");
      setFeedback(`Scheduled: ${JSON.stringify(res.job || res.interpreted || "created")}`);
      await loadAll();
    } catch (err) {
      setError(err instanceof ApiError ? err.detail : "Failed to interpret schedule command.");
    } finally {
      setBusy(false);
    }
  };

  const runAction = async (fn: () => Promise<unknown>) => {
    setBusy(true);
    setError(null);
    try {
      await fn();
      await loadAll();
    } catch (err) {
      setError(err instanceof ApiError ? err.detail : "Scheduler action failed.");
    } finally {
      setBusy(false);
    }
  };

  return (
    <div className="space-y-5">
      <Panel>
        <PanelHeader
          title="Automation Scheduler (APScheduler + SQLite)"
          subtitle="Crash-safe persistence: external side-effect jobs skip unsafe misfire replays"
          icon={<CalendarClock className="h-4 w-4" />}
        />
        <form onSubmit={handleScheduleNl} className="flex flex-col gap-3 p-5 sm:flex-row">
          <input
            type="text"
            value={nlCommand}
            onChange={(e) => setNlCommand(e.target.value)}
            placeholder='Natural schedule (e.g. "Every day at 08:30 AM summarize open tasks")...'
            className="flex-1 rounded-lg border border-slate-700 bg-[#070b12] px-3.5 py-2 text-xs text-slate-100 focus:border-cyan-400 focus:outline-none"
          />
          <Button type="submit" variant="primary" disabled={busy || !nlCommand.trim()}>
            <Plus className="h-3.5 w-3.5" />
            Schedule Job
          </Button>
        </form>
        {feedback && (
          <div className="mx-5 mb-4 rounded-lg border border-cyan-500/30 bg-cyan-950/30 px-3 py-2 text-xs text-cyan-200">
            {feedback}
          </div>
        )}
        {error && (
          <div className="mx-5 mb-4 rounded-lg border border-rose-500/40 bg-rose-950/35 px-3 py-2 text-xs text-rose-200">
            {error}
          </div>
        )}
      </Panel>

      <div className="grid grid-cols-1 gap-5 lg:grid-cols-12">
        <Panel className="lg:col-span-7">
          <PanelHeader title="Configured Jobs" subtitle={`${jobs.length} persistent job(s)`} />
          <div className="divide-y divide-slate-800/70">
            {jobs.length === 0 ? (
              <div className="p-5">
                <EmptyState
                  title="No scheduled jobs"
                  description="Create a recurring cron or one-time job using natural language above."
                />
              </div>
            ) : (
              jobs.map((job) => (
                <div key={job.id} className="flex flex-wrap items-center justify-between gap-3 p-4">
                  <div className="min-w-0 flex-1">
                    <div className="flex items-center gap-2">
                      <span className="truncate text-xs font-semibold text-slate-100">{job.name}</span>
                      <Badge variant={job.enabled ? "emerald" : "slate"}>
                        {job.enabled ? "ENABLED" : "PAUSED"}
                      </Badge>
                      <Badge variant="slate">{job.misfire_policy}</Badge>
                    </div>
                    <div className="mt-1 font-mono text-[11px] text-slate-400">
                      {job.cron_expr || (job.interval_seconds ? `every ${job.interval_seconds}s` : job.run_at)} • Next:{" "}
                      {job.next_run_at ? new Date(job.next_run_at).toLocaleString() : "—"}
                    </div>
                  </div>

                  <div className="flex items-center gap-1.5">
                    <Button
                      size="sm"
                      variant="secondary"
                      disabled={busy}
                      onClick={() =>
                        void runAction(() =>
                          job.enabled ? jarvisApi.pauseJob(job.id) : jarvisApi.resumeJob(job.id)
                        )
                      }
                    >
                      {job.enabled ? <Pause className="h-3 w-3" /> : <Play className="h-3 w-3" />}
                    </Button>
                    <Button
                      size="sm"
                      variant="primary"
                      disabled={busy}
                      onClick={() => void runAction(() => jarvisApi.runJobNow(job.id))}
                    >
                      Run Now
                    </Button>
                    <Button
                      size="sm"
                      variant="ghost"
                      disabled={busy}
                      onClick={() => void runAction(() => jarvisApi.deleteJob(job.id))}
                    >
                      <Trash2 className="h-3.5 w-3.5 text-rose-400" />
                    </Button>
                  </div>
                </div>
              ))
            )}
          </div>
        </Panel>

        <Panel className="lg:col-span-5">
          <PanelHeader title="Recent Executions" subtitle="Including misfire safety skips" />
          <div className="max-h-96 divide-y divide-slate-800/70 overflow-y-auto">
            {executions.length === 0 ? (
              <div className="p-5">
                <EmptyState title="No execution history" description="Job runs appear here after execution." />
              </div>
            ) : (
              executions.map((ex) => (
                <div key={ex.id} className="p-3.5 text-xs">
                  <div className="flex items-center justify-between gap-2">
                    <span className="font-mono text-slate-300">{ex.job_id}</span>
                    <Badge
                      variant={
                        ex.status === "completed"
                          ? "emerald"
                          : ex.status === "missed_skipped"
                            ? "amber"
                            : "rose"
                      }
                    >
                      {ex.status}
                    </Badge>
                  </div>
                  <div className="mt-1 font-mono text-[10px] text-slate-500">
                    {ex.trigger_source} • {ex.duration_ms.toFixed(1)} ms
                  </div>
                  {ex.error && <div className="mt-1 text-rose-300">{ex.error}</div>}
                </div>
              ))
            )}
          </div>
        </Panel>
      </div>
    </div>
  );
}
