import { useState, type ReactNode } from "react";
import {
  Activity,
  Bell,
  Bot,
  CalendarClock,
  Cpu,
  Database,
  FolderGit2,
  ListChecks,
  LogOut,
  Menu,
  MessageSquare,
  Network,
  OctagonAlert,
  RefreshCw,
  ScrollText,
  Settings,
  ShieldAlert,
  Wrench,
  X,
} from "lucide-react";
import { Badge, Button, ErrorBanner, cn } from "@/components/ui/Primitives";
import { useJarvisStore } from "@/store/useJarvisStore";
import type { ModuleId } from "@/types/jarvis";

interface NavItem {
  id: ModuleId;
  label: string;
  icon: ReactNode;
}

const NAV_ITEMS: NavItem[] = [
  { id: "overview", label: "Overview & Voice", icon: <Activity className="h-4 w-4" /> },
  { id: "network", label: "Network & Devices", icon: <Network className="h-4 w-4" /> },
  { id: "conversation", label: "Conversation", icon: <MessageSquare className="h-4 w-4" /> },
  { id: "tasks", label: "Task Timeline", icon: <ListChecks className="h-4 w-4" /> },
  { id: "providers", label: "Cloud AI Providers", icon: <Cpu className="h-4 w-4" /> },
  { id: "tools", label: "Tools & Agents", icon: <Wrench className="h-4 w-4" /> },
  { id: "memory", label: "Memory", icon: <Database className="h-4 w-4" /> },
  { id: "projects", label: "Projects", icon: <FolderGit2 className="h-4 w-4" /> },
  { id: "scheduler", label: "Scheduler", icon: <CalendarClock className="h-4 w-4" /> },
  { id: "approvals", label: "Approval Centre", icon: <ShieldAlert className="h-4 w-4" /> },
  { id: "audit", label: "Audit & Logs", icon: <ScrollText className="h-4 w-4" /> },
  { id: "settings", label: "Settings & Audio", icon: <Settings className="h-4 w-4" /> },
];

export function CommandShell({ children }: { children: ReactNode }) {
  const {
    activeModule,
    setActiveModule,
    wsState,
    apiHealthy,
    session,
    voiceStatus,
    approvals,
    tasks,
    remoteOverview,
    notifications,
    globalError,
    emergencyStopNotice,
    clearGlobalError,
    refreshCore,
    triggerEmergencyStop,
    logout,
  } = useJarvisStore();

  const [mobileMenuOpen, setMobileMenuOpen] = useState(false);
  const [confirmEmergency, setConfirmEmergency] = useState(false);
  const [refreshing, setRefreshing] = useState(false);

  const pendingApprovals = approvals.filter((a) => a.status === "pending").length;
  const unreadAlerts = notifications.filter((n) => n.acknowledged === 0).length;
  const activeTaskCount = tasks.filter((t) =>
    ["QUEUED", "PLANNING", "EXECUTING", "VERIFYING", "AWAITING_APPROVAL"].includes(t.status)
  ).length;

  const handleRefresh = async () => {
    setRefreshing(true);
    await refreshCore();
    setRefreshing(false);
  };

  const handleEmergencyClick = async () => {
    if (!confirmEmergency) {
      setConfirmEmergency(true);
      window.setTimeout(() => setConfirmEmergency(false), 4500);
      return;
    }
    setConfirmEmergency(false);
    await triggerEmergencyStop();
  };

  const renderNavButton = (item: NavItem, onSelect?: () => void) => {
    const active = activeModule === item.id;
    return (
      <button
        key={item.id}
        type="button"
        onClick={() => {
          setActiveModule(item.id);
          onSelect?.();
        }}
        className={cn(
          "flex w-full items-center justify-between rounded-lg border px-3 py-2 text-left text-xs font-medium transition-colors cursor-pointer",
          active
            ? "border-cyan-500/40 bg-cyan-500/10 text-cyan-200"
            : "border-transparent text-slate-400 hover:bg-slate-800/60 hover:text-slate-200"
        )}
      >
        <span className="flex items-center gap-2.5">
          <span className={active ? "text-cyan-400" : "text-slate-500"}>{item.icon}</span>
          <span>{item.label}</span>
        </span>
        {item.id === "approvals" && pendingApprovals > 0 && (
          <Badge variant="amber">{pendingApprovals}</Badge>
        )}
        {item.id === "tasks" && activeTaskCount > 0 && (
          <Badge variant="cyan">{activeTaskCount}</Badge>
        )}
      </button>
    );
  };

  return (
    <div className="grid-backdrop flex min-h-screen flex-col bg-[#070b12] text-slate-100 lg:flex-row">
      {/* Desktop Sidebar */}
      <aside className="hidden w-64 shrink-0 flex-col border-r border-slate-800/80 bg-[#0a101b]/95 lg:flex">
        <div className="flex items-center gap-2.5 border-b border-slate-800/80 px-5 py-4">
          <div className="flex h-8 w-8 items-center justify-center rounded-lg border border-cyan-500/40 bg-cyan-500/10 text-cyan-300">
            <Bot className="h-4 w-4" />
          </div>
          <div>
            <div className="text-xs font-bold tracking-[0.2em] text-slate-100">J.A.R.V.I.S.</div>
            <div className="text-[10px] tracking-wider text-cyan-400/80 uppercase">
              Command Centre
            </div>
          </div>
        </div>

        <nav className="flex-1 space-y-1 overflow-y-auto px-3 py-4" aria-label="Primary modules">
          {NAV_ITEMS.map((item) => renderNavButton(item))}
        </nav>

        <div className="border-t border-slate-800/80 p-4 text-[11px] text-slate-400">
          <div className="flex items-center justify-between">
            <span>Host Binding</span>
            <span className="font-mono text-emerald-300">127.0.0.1</span>
          </div>
          <div className="mt-1 flex items-center justify-between">
            <span>Auth Mode</span>
            <span className="font-mono text-slate-200">
              {remoteOverview?.netbird?.connected
                ? "NetBird + App"
                : session?.remote
                  ? "Remote + App"
                  : session?.auth_required
                    ? "Token Session"
                    : "Local"}
            </span>
          </div>
        </div>
      </aside>

      {/* Mobile Drawer */}
      {mobileMenuOpen && (
        <div className="fixed inset-0 z-50 flex lg:hidden">
          <div
            className="fixed inset-0 bg-black/70 backdrop-blur-xs"
            onClick={() => setMobileMenuOpen(false)}
          />
          <aside className="relative z-10 flex w-72 max-w-[85vw] flex-col border-r border-slate-800 bg-[#0a101b] p-4">
            <div className="mb-4 flex items-center justify-between border-b border-slate-800 pb-3">
              <span className="text-xs font-bold tracking-[0.2em] text-cyan-300">J.A.R.V.I.S.</span>
              <button
                type="button"
                onClick={() => setMobileMenuOpen(false)}
                className="rounded p-1 text-slate-400 hover:bg-slate-800"
                aria-label="Close navigation"
              >
                <X className="h-4 w-4" />
              </button>
            </div>
            <nav className="flex-1 space-y-1 overflow-y-auto" aria-label="Mobile modules">
              {NAV_ITEMS.map((item) => renderNavButton(item, () => setMobileMenuOpen(false)))}
            </nav>
          </aside>
        </div>
      )}

      {/* Main Content Area */}
      <div className="flex min-w-0 flex-1 flex-col">
        {/* Persistent Top Command Header */}
        <header className="sticky top-0 z-30 flex flex-wrap items-center justify-between gap-3 border-b border-slate-800/80 bg-[#090f1a]/90 px-4 py-3 backdrop-blur-md sm:px-6">
          <div className="flex items-center gap-2.5">
            <button
              type="button"
              onClick={() => setMobileMenuOpen(true)}
              className="rounded-lg border border-slate-800 bg-slate-900 p-2 text-slate-300 hover:border-cyan-500/40 lg:hidden"
              aria-label="Open navigation menu"
            >
              <Menu className="h-4 w-4" />
            </button>

            <div className="flex flex-wrap items-center gap-2">
              <Badge variant={apiHealthy ? "emerald" : "rose"}>
                <span
                  className={cn(
                    "h-1.5 w-1.5 rounded-full",
                    apiHealthy ? "bg-emerald-400" : "bg-rose-400"
                  )}
                />
                API {apiHealthy ? "READY" : "OFFLINE"}
              </Badge>

              <Badge
                variant={
                  wsState === "connected"
                    ? "cyan"
                    : wsState === "reconnecting" || wsState === "connecting"
                      ? "amber"
                      : "rose"
                }
              >
                WS {wsState.toUpperCase()}
              </Badge>

              <Badge variant="slate">VOICE {voiceStatus?.state || "STANDBY"}</Badge>

              {remoteOverview?.netbird?.enabled && (
                <Badge
                  variant={remoteOverview.netbird.connected ? "emerald" : "amber"}
                  className="hidden sm:inline-flex"
                >
                  NETBIRD {remoteOverview.netbird.private_ip || (remoteOverview.netbird.connected ? "UP" : "DOWN")}
                </Badge>
              )}

              {unreadAlerts > 0 && (
                <button
                  type="button"
                  onClick={() => setActiveModule("network")}
                  className="inline-flex items-center gap-1 rounded-full border border-amber-500/35 bg-amber-500/10 px-2.5 py-0.5 text-[11px] font-medium text-amber-200 hover:bg-amber-500/20 cursor-pointer"
                >
                  <Bell className="h-3 w-3" />
                  {unreadAlerts}
                </button>
              )}

              {session?.tailscale_user && (
                <Badge variant="cyan" className="hidden sm:inline-flex">
                  REMOTE {session.tailscale_user}
                </Badge>
              )}
            </div>
          </div>

          <div className="flex items-center gap-2">
            <Button size="sm" variant="ghost" onClick={() => void handleRefresh()} disabled={refreshing}>
              <RefreshCw className={cn("h-3.5 w-3.5", refreshing && "animate-spin")} />
              <span className="hidden sm:inline">Sync</span>
            </Button>

            {session?.auth_required && (
              <Button size="sm" variant="ghost" onClick={() => void logout()} title="Sign out">
                <LogOut className="h-3.5 w-3.5" />
                <span className="hidden sm:inline">Logout</span>
              </Button>
            )}

            <Button
              size="sm"
              variant="danger"
              data-testid="emergency-stop-btn"
              onClick={() => void handleEmergencyClick()}
              className={cn(confirmEmergency && "ring-2 ring-rose-400/70")}
            >
              <OctagonAlert className="h-3.5 w-3.5" />
              {confirmEmergency ? "CONFIRM E-STOP" : "Emergency Stop"}
            </Button>
          </div>
        </header>

        <main className="flex-1 space-y-4 px-4 py-5 sm:px-6">
          {emergencyStopNotice && (
            <div className="rounded-lg border border-amber-500/40 bg-amber-950/35 px-4 py-2.5 text-xs text-amber-200">
              {emergencyStopNotice}
            </div>
          )}

          {globalError && <ErrorBanner message={globalError} onDismiss={clearGlobalError} />}

          {children}
        </main>
      </div>
    </div>
  );
}
