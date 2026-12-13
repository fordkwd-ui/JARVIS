import { useEffect } from "react";
import { CommandShell } from "@/components/CommandShell";
import { LoginGate } from "@/components/LoginGate";
import { ApprovalsPanel } from "@/components/panels/ApprovalsPanel";
import { AuditPanel } from "@/components/panels/AuditPanel";
import { ConversationPanel } from "@/components/panels/ConversationPanel";
import { MemoryPanel } from "@/components/panels/MemoryPanel";
import { NetworkPanel } from "@/components/panels/NetworkPanel";
import { OverviewPanel } from "@/components/panels/OverviewPanel";
import { ProjectsPanel } from "@/components/panels/ProjectsPanel";
import { ProvidersPanel } from "@/components/panels/ProvidersPanel";
import { SchedulerPanel } from "@/components/panels/SchedulerPanel";
import { SettingsPanel } from "@/components/panels/SettingsPanel";
import { TasksPanel } from "@/components/panels/TasksPanel";
import { ToolsPanel } from "@/components/panels/ToolsPanel";
import { useJarvisStore } from "@/store/useJarvisStore";

export function App() {
  const {
    activeModule,
    session,
    authLoading,
    checkSession,
    refreshTelemetryOnly,
    disconnectRealtime,
  } = useJarvisStore();

  useEffect(() => {
    void checkSession();
    return () => disconnectRealtime();
  }, [checkSession, disconnectRealtime]);

  // Periodic low-frequency real telemetry sampling (respects backend rate limiting).
  useEffect(() => {
    if (!session || (session.auth_required && !session.authenticated)) return;
    const timer = window.setInterval(() => {
      void refreshTelemetryOnly();
    }, 10000);
    return () => window.clearInterval(timer);
  }, [session, refreshTelemetryOnly]);

  if (authLoading && !session) {
    return (
      <div className="flex min-h-screen items-center justify-center bg-[#070b12] font-mono text-xs tracking-widest text-cyan-300 uppercase">
        Initializing JARVIS Command Session...
      </div>
    );
  }

  if (session && session.auth_required && !session.authenticated) {
    return <LoginGate />;
  }

  return (
    <CommandShell>
      {activeModule === "overview" && <OverviewPanel />}
      {activeModule === "network" && <NetworkPanel />}
      {activeModule === "conversation" && <ConversationPanel />}
      {activeModule === "tasks" && <TasksPanel />}
      {activeModule === "providers" && <ProvidersPanel />}
      {activeModule === "tools" && <ToolsPanel />}
      {activeModule === "memory" && <MemoryPanel />}
      {activeModule === "projects" && <ProjectsPanel />}
      {activeModule === "scheduler" && <SchedulerPanel />}
      {activeModule === "approvals" && <ApprovalsPanel />}
      {activeModule === "audit" && <AuditPanel />}
      {activeModule === "settings" && <SettingsPanel />}
    </CommandShell>
  );
}

export default App;
