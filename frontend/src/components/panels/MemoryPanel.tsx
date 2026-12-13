import { useEffect, useState, type FormEvent } from "react";
import { Archive, Database, Lock, Plus, Search, Trash2 } from "lucide-react";
import { ApiError, jarvisApi } from "@/lib/api";
import { Badge, Button, EmptyState, Panel, PanelHeader } from "@/components/ui/Primitives";
import type { BackupInfo, MemoryRecord, MemorySearchResult, UserPreference } from "@/types/jarvis";

export function MemoryPanel() {
  const [query, setQuery] = useState("");
  const [searchResults, setSearchResults] = useState<MemorySearchResult[]>([]);
  const [recent, setRecent] = useState<MemoryRecord[]>([]);
  const [preferences, setPreferences] = useState<UserPreference[]>([]);
  const [backups, setBackups] = useState<BackupInfo[]>([]);
  const [content, setContent] = useState("");
  const [namespace, setNamespace] = useState("default");
  const [restricted, setRestricted] = useState(false);
  const [prefKey, setPrefKey] = useState("");
  const [prefVal, setPrefVal] = useState("");
  const [statusMsg, setStatusMsg] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);

  const loadAll = async () => {
    try {
      const [rec, prefs, bks] = await Promise.all([
        jarvisApi.getRecentMemories(20),
        jarvisApi.listPreferences(),
        jarvisApi.listBackups(),
      ]);
      setRecent(rec);
      setPreferences(prefs);
      setBackups(bks);
    } catch (err) {
      setError(err instanceof ApiError ? err.detail : "Failed to load memory store.");
    }
  };

  useEffect(() => {
    void loadAll();
  }, []);

  const handleSearch = async (e: FormEvent) => {
    e.preventDefault();
    setError(null);
    try {
      const res = await jarvisApi.searchMemory(query.trim(), undefined, 25);
      setSearchResults(res);
    } catch (err) {
      setError(err instanceof ApiError ? err.detail : "Memory search failed.");
    }
  };

  const handleAddMemory = async (e: FormEvent) => {
    e.preventDefault();
    if (!content.trim()) return;
    setError(null);
    setStatusMsg(null);
    try {
      await jarvisApi.storeMemory({
        content: content.trim(),
        namespace,
        restricted,
        user_confirmed: true,
        importance: 0.7,
      });
      setContent("");
      setStatusMsg("Memory persisted to SQLite FTS5 store.");
      await loadAll();
    } catch (err) {
      setError(err instanceof ApiError ? err.detail : "Failed to save memory.");
    }
  };

  const handleSavePref = async (e: FormEvent) => {
    e.preventDefault();
    if (!prefKey.trim()) return;
    try {
      await jarvisApi.setPreference(prefKey.trim(), prefVal.trim());
      setPrefKey("");
      setPrefVal("");
      await loadAll();
    } catch (err) {
      setError(err instanceof ApiError ? err.detail : "Failed to update preference.");
    }
  };

  const handleBackup = async () => {
    setError(null);
    setStatusMsg(null);
    try {
      const bk = await jarvisApi.createBackup("dashboard_manual");
      setStatusMsg(`Verified hot backup created: ${bk.filename} (${bk.size_bytes} bytes)`);
      await loadAll();
    } catch (err) {
      setError(err instanceof ApiError ? err.detail : "Backup creation failed.");
    }
  };

  const displayedMemories = query.trim() && searchResults.length > 0
    ? searchResults.map((r) => r.memory)
    : recent;

  return (
    <div className="space-y-5">
      {error && (
        <div className="rounded-lg border border-rose-500/40 bg-rose-950/35 px-4 py-2 text-xs text-rose-200">
          {error}
        </div>
      )}
      {statusMsg && (
        <div className="rounded-lg border border-cyan-500/35 bg-cyan-950/30 px-4 py-2 text-xs text-cyan-200">
          {statusMsg}
        </div>
      )}

      <div className="grid grid-cols-1 gap-5 lg:grid-cols-12">
        {/* Search & Store Memories */}
        <Panel className="lg:col-span-7">
          <PanelHeader
            title="SQLite FTS5 Memory Core"
            subtitle="Searchable persistent recall with confidential / restricted cloud isolation"
            icon={<Database className="h-4 w-4" />}
          />
          <div className="space-y-4 p-5">
            <form onSubmit={handleSearch} className="flex gap-2">
              <div className="flex flex-1 items-center gap-2 rounded-lg border border-slate-700 bg-[#070b12] px-3">
                <Search className="h-3.5 w-3.5 text-slate-500" />
                <input
                  type="text"
                  value={query}
                  onChange={(e) => setQuery(e.target.value)}
                  placeholder="Query personal memories..."
                  className="w-full bg-transparent py-2 text-xs text-slate-100 focus:outline-none"
                />
              </div>
              <Button type="submit" variant="primary" size="sm">
                Search FTS5
              </Button>
            </form>

            <form onSubmit={handleAddMemory} className="space-y-2 rounded-lg border border-slate-800 bg-[#070b12]/70 p-3">
              <textarea
                rows={2}
                value={content}
                onChange={(e) => setContent(e.target.value)}
                placeholder="Store new persistent memory..."
                className="w-full rounded border border-slate-700 bg-[#0b111c] p-2 text-xs text-slate-100 focus:border-cyan-400 focus:outline-none"
              />
              <div className="flex flex-wrap items-center justify-between gap-2">
                <div className="flex items-center gap-3 text-xs">
                  <input
                    type="text"
                    value={namespace}
                    onChange={(e) => setNamespace(e.target.value)}
                    className="w-28 rounded border border-slate-700 bg-[#0b111c] px-2 py-1 font-mono text-xs"
                    aria-label="Namespace"
                  />
                  <label className="flex items-center gap-1.5 text-slate-300">
                    <input
                      type="checkbox"
                      checked={restricted}
                      onChange={(e) => setRestricted(e.target.checked)}
                      className="accent-amber-400"
                    />
                    <Lock className="h-3 w-3 text-amber-400" />
                    Restricted (Never send to Cloud AI)
                  </label>
                </div>
                <Button type="submit" size="sm" variant="secondary" disabled={!content.trim()}>
                  <Plus className="h-3.5 w-3.5" />
                  Store Memory
                </Button>
              </div>
            </form>

            <div className="max-h-96 space-y-2 overflow-y-auto">
              {displayedMemories.length === 0 ? (
                <EmptyState
                  title="No matching memories"
                  description="Store a new memory or search with different keywords."
                />
              ) : (
                displayedMemories.map((m) => (
                  <div
                    key={m.id}
                    className="rounded-lg border border-slate-800/80 bg-[#070b12]/80 p-3 text-xs"
                  >
                    <div className="flex flex-wrap items-center justify-between gap-2">
                      <div className="flex items-center gap-1.5">
                        <Badge variant="slate">{m.namespace}</Badge>
                        {m.restricted && <Badge variant="amber">LOCAL ONLY / RESTRICTED</Badge>}
                        <Badge variant="cyan">conf {m.confidence.toFixed(2)}</Badge>
                      </div>
                      <span className="font-mono text-[10px] text-slate-500">
                        {new Date(m.created_at).toLocaleString()}
                      </span>
                    </div>
                    <p className="mt-1.5 text-slate-200">{m.content}</p>
                  </div>
                ))
              )}
            </div>
          </div>
        </Panel>

        {/* Preferences & Backups */}
        <div className="space-y-5 lg:col-span-5">
          <Panel>
            <PanelHeader title="User Preferences" subtitle="Confirmed explicit settings" />
            <div className="space-y-3 p-5">
              <form onSubmit={handleSavePref} className="flex gap-2">
                <input
                  type="text"
                  value={prefKey}
                  onChange={(e) => setPrefKey(e.target.value)}
                  placeholder="Key"
                  className="w-1/3 rounded-lg border border-slate-700 bg-[#070b12] px-2.5 py-1.5 font-mono text-xs"
                />
                <input
                  type="text"
                  value={prefVal}
                  onChange={(e) => setPrefVal(e.target.value)}
                  placeholder="Value"
                  className="flex-1 rounded-lg border border-slate-700 bg-[#070b12] px-2.5 py-1.5 text-xs"
                />
                <Button type="submit" size="sm" variant="primary" disabled={!prefKey.trim()}>
                  Set
                </Button>
              </form>
              <div className="max-h-48 space-y-1.5 overflow-y-auto">
                {preferences.map((p) => (
                  <div
                    key={p.key}
                    className="flex items-center justify-between rounded border border-slate-800 bg-[#070b12]/70 px-3 py-1.5 text-xs"
                  >
                    <div>
                      <span className="font-mono text-cyan-300">{p.key}</span>:{" "}
                      <span className="text-slate-200">{JSON.stringify(p.value)}</span>
                    </div>
                    <button
                      type="button"
                      onClick={() => void jarvisApi.deletePreference(p.key).then(loadAll)}
                      className="text-slate-500 hover:text-rose-400 cursor-pointer"
                      aria-label={`Delete ${p.key}`}
                    >
                      <Trash2 className="h-3.5 w-3.5" />
                    </button>
                  </div>
                ))}
              </div>
            </div>
          </Panel>

          <Panel>
            <PanelHeader
              title="SQLite Online Backups"
              subtitle={`${backups.length} verified snapshot(s)`}
              icon={<Archive className="h-4 w-4" />}
              action={
                <Button size="sm" variant="primary" onClick={() => void handleBackup()}>
                  Create Backup
                </Button>
              }
            />
            <div className="max-h-48 space-y-1.5 overflow-y-auto p-5">
              {backups.length === 0 ? (
                <p className="text-xs text-slate-500">No backups created yet.</p>
              ) : (
                backups.map((b) => (
                  <div
                    key={b.filename}
                    className="flex items-center justify-between rounded border border-slate-800 bg-[#070b12]/80 px-3 py-2 font-mono text-[11px]"
                  >
                    <span className="truncate text-slate-200">{b.filename}</span>
                    <span className="text-slate-400">{Math.round(b.size_bytes / 1024)} KB</span>
                  </div>
                ))
              )}
            </div>
          </Panel>
        </div>
      </div>
    </div>
  );
}
