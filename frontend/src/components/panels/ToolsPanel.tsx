import { useEffect, useState, type FormEvent } from "react";
import { Play, Search, ShieldAlert, Wrench } from "lucide-react";
import { ApiError, jarvisApi } from "@/lib/api";
import { Badge, Button, EmptyState, Panel, PanelHeader } from "@/components/ui/Primitives";
import { useJarvisStore } from "@/store/useJarvisStore";
import type { ToolSummary } from "@/types/jarvis";

function permissionLabel(level: number): { text: string; variant: "emerald" | "cyan" | "amber" | "rose" } {
  switch (level) {
    case 1:
      return { text: "L1 READ-ONLY", variant: "emerald" };
    case 2:
      return { text: "L2 WORKSPACE", variant: "cyan" };
    case 3:
      return { text: "L3 APPROVAL", variant: "amber" };
    default:
      return { text: "L4 PROHIBITED", variant: "rose" };
  }
}

export function ToolsPanel() {
  const { setActiveModule, refreshApprovals } = useJarvisStore();
  const [tools, setTools] = useState<ToolSummary[]>([]);
  const [query, setQuery] = useState("");
  const [selected, setSelected] = useState<ToolSummary | null>(null);
  const [argsJson, setArgsJson] = useState("{}");
  const [result, setResult] = useState<Record<string, unknown> | null>(null);
  const [approvalRequired, setApprovalRequired] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);

  useEffect(() => {
    void (async () => {
      try {
        const list = await jarvisApi.listTools();
        setTools(list);
        if (list.length > 0) setSelected(list[0]);
      } catch (err) {
        setError(err instanceof ApiError ? err.detail : "Failed to load tool registry.");
      }
    })();
  }, []);

  const filtered = tools.filter(
    (t) =>
      t.name.toLowerCase().includes(query.toLowerCase()) ||
      t.category.toLowerCase().includes(query.toLowerCase()) ||
      t.description.toLowerCase().includes(query.toLowerCase())
  );

  const handleRun = async (e: FormEvent) => {
    e.preventDefault();
    if (!selected) return;
    setBusy(true);
    setError(null);
    setResult(null);
    setApprovalRequired(null);
    try {
      const parsed = JSON.parse(argsJson || "{}") as Record<string, unknown>;
      const res = await jarvisApi.executeTool(selected.name, parsed);
      if (res.httpStatus === 202 && res.data.status === "approval_required") {
        const apId = String((res.data.approval as { id?: string })?.id || "");
        setApprovalRequired(apId);
        await refreshApprovals();
      } else {
        setResult(res.data);
      }
    } catch (err) {
      setError(err instanceof ApiError ? err.detail : err instanceof Error ? err.message : "Failed to execute tool.");
    } finally {
      setBusy(false);
    }
  };

  return (
    <div className="grid grid-cols-1 gap-5 lg:grid-cols-12">
      <Panel className="lg:col-span-5">
        <PanelHeader
          title="Tool & Agent Registry"
          subtitle={`${tools.length} permission-governed capabilities`}
          icon={<Wrench className="h-4 w-4" />}
        />
        <div className="border-b border-slate-800/80 p-3">
          <div className="flex items-center gap-2 rounded-lg border border-slate-700 bg-[#070b12] px-3 py-1.5">
            <Search className="h-3.5 w-3.5 text-slate-500" />
            <input
              type="text"
              value={query}
              onChange={(e) => setQuery(e.target.value)}
              placeholder="Filter tools by name or category..."
              className="w-full bg-transparent text-xs text-slate-100 placeholder:text-slate-500 focus:outline-none"
            />
          </div>
        </div>
        <div className="max-h-[34rem] divide-y divide-slate-800/70 overflow-y-auto">
          {filtered.map((tool) => {
            const pBadge = permissionLabel(tool.permission_level);
            const active = selected?.name === tool.name;
            return (
              <button
                key={tool.name}
                type="button"
                onClick={() => {
                  setSelected(tool);
                  setArgsJson("{}");
                  setResult(null);
                  setError(null);
                  setApprovalRequired(null);
                }}
                className={`w-full px-4 py-3 text-left transition-colors cursor-pointer ${
                  active ? "bg-cyan-500/10" : "hover:bg-slate-800/40"
                }`}
              >
                <div className="flex items-center justify-between gap-2">
                  <span className="font-mono text-xs font-semibold text-cyan-300">{tool.name}</span>
                  <Badge variant={pBadge.variant}>{pBadge.text}</Badge>
                </div>
                <p className="mt-1 line-clamp-2 text-xs text-slate-400">{tool.description}</p>
              </button>
            );
          })}
        </div>
      </Panel>

      <Panel className="lg:col-span-7">
        <PanelHeader
          title={selected ? selected.name : "Select a Tool"}
          subtitle={selected?.description}
        />
        <div className="space-y-4 p-5">
          {!selected ? (
            <EmptyState title="No tool selected" description="Choose a tool to inspect policy & execute." />
          ) : (
            <>
              <div className="flex flex-wrap gap-2">
                <Badge variant={permissionLabel(selected.permission_level).variant}>
                  {permissionLabel(selected.permission_level).text}
                </Badge>
                <Badge variant="slate">Risk: {selected.risk_level}</Badge>
                <Badge variant="slate">Side Effect: {selected.side_effect}</Badge>
                <Badge variant="slate">Timeout: {selected.timeout_seconds}s</Badge>
              </div>

              <div>
                <div className="mb-1 text-xs font-medium text-slate-400">Input Schema</div>
                <pre className="max-h-40 overflow-auto rounded-lg border border-slate-800 bg-[#070b12] p-3 font-mono text-[11px] text-slate-300">
                  {JSON.stringify(selected.input_schema, null, 2)}
                </pre>
              </div>

              <form onSubmit={handleRun} className="space-y-3">
                <div>
                  <label className="mb-1 block text-xs font-medium text-slate-300">
                    Arguments JSON
                  </label>
                  <textarea
                    rows={3}
                    value={argsJson}
                    onChange={(e) => setArgsJson(e.target.value)}
                    className="w-full rounded-lg border border-slate-700 bg-[#070b12] p-3 font-mono text-xs text-slate-100 focus:border-cyan-400 focus:outline-none"
                  />
                </div>
                <Button type="submit" variant="primary" disabled={busy}>
                  <Play className="h-3.5 w-3.5" />
                  {busy ? "Executing..." : "Run Through Permission Engine"}
                </Button>
              </form>

              {approvalRequired && (
                <div className="flex flex-wrap items-center justify-between gap-2 rounded-lg border border-amber-500/40 bg-amber-950/35 px-4 py-3 text-xs text-amber-200">
                  <span className="flex items-center gap-2">
                    <ShieldAlert className="h-4 w-4 text-amber-400" />
                    Level-3 Approval Required (<code>{approvalRequired}</code>)
                  </span>
                  <Button size="sm" variant="secondary" onClick={() => setActiveModule("approvals")}>
                    Open Approval Centre
                  </Button>
                </div>
              )}

              {error && (
                <div className="rounded-lg border border-rose-500/40 bg-rose-950/35 px-3 py-2 text-xs text-rose-200">
                  {error}
                </div>
              )}

              {result && (
                <div>
                  <div className="mb-1 text-xs font-medium text-emerald-300">Execution Output</div>
                  <pre className="max-h-60 overflow-auto rounded-lg border border-emerald-500/25 bg-[#070b12] p-3 font-mono text-[11px] text-slate-200">
                    {JSON.stringify(result, null, 2)}
                  </pre>
                </div>
              )}
            </>
          )}
        </div>
      </Panel>
    </div>
  );
}
