import { useEffect, useState, type FormEvent } from "react";
import { CheckCircle, FileDiff, FolderGit2, Plus, Search, ShieldOff } from "lucide-react";
import { ApiError, jarvisApi } from "@/lib/api";
import { Badge, Button, EmptyState, Panel, PanelHeader } from "@/components/ui/Primitives";
import type { ProjectRecord, RepoAnalysis } from "@/types/jarvis";

export function ProjectsPanel() {
  const [projects, setProjects] = useState<ProjectRecord[]>([]);
  const [selected, setSelected] = useState<ProjectRecord | null>(null);
  const [analysis, setAnalysis] = useState<RepoAnalysis | null>(null);
  const [diffText, setDiffText] = useState<string>("");
  const [verifyOut, setVerifyOut] = useState<Record<string, unknown> | null>(null);
  const [officeStatus, setOfficeStatus] = useState<Record<string, unknown> | null>(null);
  const [name, setName] = useState("");
  const [rootPath, setRootPath] = useState("");
  const [remoteBlocked, setRemoteBlocked] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);

  const loadProjects = async () => {
    setError(null);
    setRemoteBlocked(false);
    try {
      const [projs, office] = await Promise.all([
        jarvisApi.listProjects(),
        jarvisApi.getOfficeStatus().catch(() => null),
      ]);
      setProjects(projs);
      setOfficeStatus(office);
      if (projs.length > 0 && !selected) setSelected(projs[0]);
    } catch (err) {
      if (err instanceof ApiError && err.status === 403) {
        setRemoteBlocked(true);
      } else {
        setError(err instanceof ApiError ? err.detail : "Failed to load registered projects.");
      }
    }
  };

  useEffect(() => {
    void loadProjects();
  }, []);

  const handleRegister = async (e: FormEvent) => {
    e.preventDefault();
    if (!name.trim() || !rootPath.trim()) return;
    setBusy(true);
    setError(null);
    try {
      const proj = await jarvisApi.registerProject({ name: name.trim(), root_path: rootPath.trim() });
      setName("");
      setRootPath("");
      setSelected(proj);
      await loadProjects();
    } catch (err) {
      setError(err instanceof ApiError ? err.detail : "Project registration failed.");
    } finally {
      setBusy(false);
    }
  };

  const handleAnalyze = async (projectId: string) => {
    setBusy(true);
    setError(null);
    try {
      setAnalysis(await jarvisApi.analyzeProject(projectId));
    } catch (err) {
      setError(err instanceof ApiError ? err.detail : "Repo analysis failed.");
    } finally {
      setBusy(false);
    }
  };

  const handleDiff = async (projectId: string) => {
    setBusy(true);
    setError(null);
    try {
      const d = await jarvisApi.getProjectDiff(projectId);
      setDiffText(String(d.diff || d.output || JSON.stringify(d, null, 2)));
    } catch (err) {
      setError(err instanceof ApiError ? err.detail : "Git diff unavailable.");
    } finally {
      setBusy(false);
    }
  };

  const handleVerify = async (projectId: string) => {
    setBusy(true);
    setError(null);
    try {
      setVerifyOut(await jarvisApi.verifyProject(projectId));
    } catch (err) {
      setError(err instanceof ApiError ? err.detail : "Verification suite failed.");
    } finally {
      setBusy(false);
    }
  };

  if (remoteBlocked) {
    return (
      <Panel className="p-6">
        <div className="flex items-start gap-3">
          <ShieldOff className="h-6 w-6 shrink-0 text-amber-400" />
          <div>
            <h2 className="text-sm font-semibold text-slate-100">
              Software Dev & Workspace Controls Restricted to Localhost
            </h2>
            <p className="mt-1 text-xs leading-relaxed text-slate-400">
              For security hardening over Tailscale, <code>/api/v1/dev/*</code> endpoints are
              blocked from remote sessions (<code>403 Forbidden</code>). Use Telegram approvals or
              connect from <code>http://127.0.0.1:8000/dashboard</code> on the host PC to manage
              local code repositories.
            </p>
          </div>
        </div>
      </Panel>
    );
  }

  return (
    <div className="space-y-5">
      <Panel>
        <PanelHeader
          title="Software Development & Office Agent Projects"
          subtitle="Allowlisted workspace repositories with safe branch isolation & test verification"
          icon={<FolderGit2 className="h-4 w-4" />}
          action={
            officeStatus && (
              <Badge variant="cyan">Open Todos: {String(officeStatus.open_todos ?? 0)}</Badge>
            )
          }
        />
        <form onSubmit={handleRegister} className="grid grid-cols-1 gap-3 p-5 sm:grid-cols-12">
          <input
            type="text"
            value={name}
            onChange={(e) => setName(e.target.value)}
            placeholder="Project Name"
            className="rounded-lg border border-slate-700 bg-[#070b12] px-3 py-2 text-xs sm:col-span-3"
          />
          <input
            type="text"
            value={rootPath}
            onChange={(e) => setRootPath(e.target.value)}
            placeholder="Approved workspace path (e.g. C:\\JARVIS)"
            className="rounded-lg border border-slate-700 bg-[#070b12] px-3 py-2 font-mono text-xs sm:col-span-7"
          />
          <Button type="submit" variant="primary" disabled={busy} className="sm:col-span-2">
            <Plus className="h-3.5 w-3.5" />
            Register
          </Button>
        </form>
        {error && (
          <div className="mx-5 mb-4 rounded-lg border border-rose-500/40 bg-rose-950/35 px-3 py-2 text-xs text-rose-200">
            {error}
          </div>
        )}
      </Panel>

      <div className="grid grid-cols-1 gap-5 lg:grid-cols-12">
        <Panel className="lg:col-span-4">
          <PanelHeader title="Registered Repositories" subtitle={`${projects.length} project(s)`} />
          <div className="divide-y divide-slate-800/70">
            {projects.length === 0 ? (
              <div className="p-5">
                <EmptyState
                  title="No registered projects"
                  description="Register an allowlisted workspace folder above."
                />
              </div>
            ) : (
              projects.map((p) => (
                <button
                  key={p.id}
                  type="button"
                  onClick={() => {
                    setSelected(p);
                    setAnalysis(null);
                    setDiffText("");
                    setVerifyOut(null);
                  }}
                  className={`w-full px-4 py-3 text-left transition-colors cursor-pointer ${
                    selected?.id === p.id ? "bg-cyan-500/10" : "hover:bg-slate-800/40"
                  }`}
                >
                  <div className="text-xs font-semibold text-slate-100">{p.name}</div>
                  <div className="mt-1 truncate font-mono text-[11px] text-slate-400">{p.root_path}</div>
                </button>
              ))
            )}
          </div>
        </Panel>

        <Panel className="lg:col-span-8">
          <PanelHeader
            title={selected ? selected.name : "Repository Console"}
            subtitle={selected?.root_path}
            action={
              selected && (
                <div className="flex flex-wrap gap-2">
                  <Button size="sm" variant="secondary" disabled={busy} onClick={() => void handleAnalyze(selected.id)}>
                    <Search className="h-3.5 w-3.5" /> Analyze
                  </Button>
                  <Button size="sm" variant="secondary" disabled={busy} onClick={() => void handleDiff(selected.id)}>
                    <FileDiff className="h-3.5 w-3.5" /> Git Diff
                  </Button>
                  <Button size="sm" variant="primary" disabled={busy} onClick={() => void handleVerify(selected.id)}>
                    <CheckCircle className="h-3.5 w-3.5" /> Run Verify
                  </Button>
                </div>
              )
            }
          />
          <div className="space-y-4 p-5">
            {!selected ? (
              <EmptyState title="Select a project" description="Choose a project to analyze or verify." />
            ) : (
              <>
                {analysis && (
                  <pre className="max-h-56 overflow-auto rounded-lg border border-slate-800 bg-[#070b12] p-3 font-mono text-[11px] text-slate-200">
                    {JSON.stringify(analysis, null, 2)}
                  </pre>
                )}
                {diffText && (
                  <pre className="max-h-60 overflow-auto rounded-lg border border-cyan-500/20 bg-[#070b12] p-3 font-mono text-[11px] text-cyan-100">
                    {diffText}
                  </pre>
                )}
                {verifyOut && (
                  <pre className="max-h-56 overflow-auto rounded-lg border border-emerald-500/25 bg-[#070b12] p-3 font-mono text-[11px] text-emerald-100">
                    {JSON.stringify(verifyOut, null, 2)}
                  </pre>
                )}
                {!analysis && !diffText && !verifyOut && (
                  <p className="text-xs text-slate-400">
                    Use <strong>Analyze</strong>, <strong>Git Diff</strong>, or <strong>Run Verify</strong> to inspect this repository through allowlisted project commands.
                  </p>
                )}
              </>
            )}
          </div>
        </Panel>
      </div>
    </div>
  );
}
